from __future__ import annotations

from dataclasses import dataclass
import errno
import logging
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time
from typing import Callable, Iterable

from app.config import RECONCILIATION_INTERVAL_SECONDS
from app.core.index_manager import FileIdentity, FileLockedError, IndexedDocument, IndexManager
from app.monitoring.events import EventType, MonitorEvent
from app.monitoring.folder_store import (
    FolderStore,
    RECOVERY_ACTIVE,
    RECOVERY_CLEANING_OBSOLETE,
    RECOVERY_CROSS_VOLUME,
    RECOVERY_REQUIRED,
    RECOVERY_SAME_VOLUME,
    RECOVERY_TEMP_UNAVAILABLE,
    RECOVERY_UNCONFIGURED,
)
from app.monitoring.path_validator import (
    PathValidator,
    normalize_file_id,
    normalize_volume_id,
    stat_volume_id,
)
from app.monitoring.reconcile_queue import ReconciliationQueue

logger = logging.getLogger(__name__)

_MTIME_EPSILON = 1e-6
_LAST_RECONCILED_KEY = "last_reconciled_at"
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


@dataclass(frozen=True)
class ReconcileReport:
    """Summary metrics produced by a startup, subtree, or periodic reconciliation."""

    scope: str
    scanned_files: int = 0
    unchanged: int = 0
    backfilled_file_ids: int = 0
    created: int = 0
    modified: int = 0
    renamed: int = 0
    deleted: int = 0
    skipped_errors: int = 0
    repaired_orphans: int = 0
    repaired_incomplete: int = 0
    selection_changed: bool = False
    cancelled: bool = False
    deferred: bool = False
    root_unavailable: bool = False
    recovery_required: bool = False
    clean_scan: bool = True
    protected_prefixes: tuple[str, ...] = ()
    protected_paths: tuple[str, ...] = ()
    duration_seconds: float = 0.0


class Reconciler:
    """Synchronizes ``search.db`` and LanceDB with the selected filesystem roots.

    Uses a snapshot of effective monitored folders taken at the start of each
    reconciliation, records inaccessible paths in ``failed_files``, and dispatches
    discovered work into a dedicated ``ReconciliationQueue`` (isolated from the
    Watchdog queue).
    """

    def __init__(
        self,
        folder_store: FolderStore,
        index_manager: IndexManager,
        validator: PathValidator | None = None,
        reconcile_queue: ReconciliationQueue | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.folder_store = folder_store
        self.index_manager = index_manager
        self.validator = (
            validator if validator is not None else folder_store.validator
        )
        self.reconcile_queue = reconcile_queue
        self._clock = clock
        self._report_lock = threading.Lock()
        self._last_report: ReconcileReport | None = None
        if self.reconcile_queue is not None:
            self.folder_store.register_selection_listener(
                self.reconcile_queue.cancel_for_selection_change
            )

    @staticmethod
    def _is_access_denied(exc: BaseException) -> bool:
        winerror = getattr(exc, "winerror", None)
        if winerror in (32, 33):  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION
            return False
        if type(exc).__name__ == "FileLockedError":
            return False
        if isinstance(exc, PermissionError) or winerror == 5:
            return True
        return getattr(exc, "errno", None) in (errno.EACCES, errno.EPERM)

    def _is_cancelled(
        self,
        cycle_id: int | None,
        snapshot_version: int | None,
    ) -> bool:
        if (
            self.reconcile_queue is not None
            and cycle_id is not None
            and self.reconcile_queue.is_cycle_cancelled(cycle_id)
        ):
            return True
        if (
            snapshot_version is not None
            and self.folder_store.get_selection_version() != snapshot_version
        ):
            return True
        return False

    # ------------------------------------------------------------------
    # Safe iterative directory scanner
    # ------------------------------------------------------------------

    def _scan_root(
        self,
        scan_dir: Path,
        selected_root: Path | None,
        scanned: dict[str, tuple[Path, FileIdentity]],
        inaccessible_prefixes: list[Path],
        inaccessible_files: dict[str, Path],
        transient_error_files: dict[str, Path],
        visited_dirs: set[str],
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> int:
        """Iteratively scan ``scan_dir`` without following symlinks or junctions."""
        errors = 0
        if is_cancelled is not None and is_cancelled():
            return 0
        norm = self.validator.normalize_path(scan_dir)
        if norm is None:
            return 0

        safe, reason = self.validator.inspect_chain(norm, check_leaf=True)
        if not safe:
            if reason == "inaccessible":
                logger.warning("Inaccessible folder skipped during scan: %s", norm)
                inaccessible_prefixes.append(norm)
                self.folder_store.add_failed_file(norm)
                return 1
            return 0

        if not self.validator.is_path_monitored(
            norm, selected_root, is_directory=True, must_exist=True
        ):
            return 0

        stack: list[Path] = [self.validator.canonicalize_existing_case(norm)]

        while stack:
            if is_cancelled is not None and is_cancelled():
                return errors
            current = stack.pop()
            dir_key = os.path.normcase(str(current))
            if dir_key in visited_dirs:
                continue

            if self.validator.is_reparse_point(current):
                continue

            try:
                entries = list(os.scandir(current))
            except FileNotFoundError:
                continue
            except PermissionError:
                logger.warning("Inaccessible folder skipped during scan: %s", current)
                inaccessible_prefixes.append(current)
                self.folder_store.add_failed_file(current)
                errors += 1
                continue
            except OSError as exc:
                logger.warning("Failed scanning %s: %s", current, exc)
                inaccessible_prefixes.append(current)
                self.folder_store.add_failed_file(current)
                errors += 1
                continue

            visited_dirs.add(dir_key)
            self.folder_store.remove_failed_file(current)

            for entry in entries:
                if is_cancelled is not None and is_cancelled():
                    return errors
                entry_path = current / entry.name
                entry_key = os.path.normcase(str(entry_path))
                try:
                    if self.validator.is_reparse_point(entry_path):
                        continue

                    if entry.is_dir(follow_symlinks=False):
                        if not self.validator.is_excluded_path(
                            entry_path, base_root=selected_root, check_leaf_dir=True
                        ):
                            stack.append(entry_path)
                        continue

                    if not entry.is_file(follow_symlinks=False):
                        continue

                    if not self.validator.is_supported_file(entry_path):
                        continue

                    try:
                        st = os.lstat(entry_path)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        if self._is_access_denied(exc):
                            inaccessible_files[entry_key] = entry_path
                        else:
                            transient_error_files[entry_key] = entry_path
                            self.folder_store.add_failed_file(entry_path)
                        errors += 1
                        continue

                    if stat.S_ISLNK(st.st_mode):
                        continue
                    if (
                        getattr(st, "st_file_attributes", 0)
                        & _FILE_ATTRIBUTE_REPARSE_POINT
                    ):
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    raw_ino = getattr(st, "st_ino", 0) or 0
                    raw_dev = getattr(st, "st_dev", 0) or 0
                    file_id = (
                        normalize_file_id(int(raw_ino)) if int(raw_ino) > 0 else None
                    )
                    volume_id = (
                        normalize_volume_id(int(raw_dev))
                        if int(raw_dev) > 0
                        else stat_volume_id(entry_path)
                    )
                    identity = FileIdentity(
                        file_id=file_id,
                        size=int(st.st_size),
                        modified_time=float(st.st_mtime),
                        volume_id=volume_id,
                    )

                    scanned[entry_key] = (entry_path, identity)
                except OSError as exc:
                    if self._is_access_denied(exc) and self.validator.is_supported_file(
                        entry_path
                    ):
                        inaccessible_files[entry_key] = entry_path
                    elif self.validator.is_supported_file(entry_path):
                        transient_error_files[entry_key] = entry_path
                        self.folder_store.add_failed_file(entry_path)
                    errors += 1

        return errors

    # ------------------------------------------------------------------
    # Diffing & failed-file cleanup
    # ------------------------------------------------------------------

    @staticmethod
    def _metadata_matches(doc: IndexedDocument, identity: FileIdentity) -> bool:
        return (
            doc.size == identity.size
            and abs(doc.modified_time - identity.modified_time) <= _MTIME_EPSILON
        )

    def _is_under_any(self, path: str | Path, prefixes: list[Path]) -> bool:
        return any(
            self.validator.is_within_directory(path, prefix)
            for prefix in prefixes
        )

    def _cleanup_resolved_failed_files(
        self,
        *,
        selected_root: Path | None,
        scope_prefixes: list[Path],
        inaccessible_prefixes: list[Path],
        access_denied_keys: set[str],
        visited_dirs: set[str],
        selection_changed: bool,
    ) -> None:
        """Remove ``failed_files`` entries that no longer exist, left selection, or resolved."""
        for failed_path in self.folder_store.list_failed_files():
            if scope_prefixes and not self._is_under_any(failed_path, scope_prefixes):
                continue

            failed_key = os.path.normcase(os.path.normpath(os.path.abspath(failed_path)))
            if failed_key in access_denied_keys:
                self.folder_store.remove_failed_file(failed_path)
                continue

            # Check selection membership even before/without relying on os.lstat().
            norm = self.validator.normalize_path(failed_path)
            in_selected = (
                norm is not None
                and selected_root is not None
                and self.validator.is_within_directory(norm, selected_root)
            )
            if not selection_changed and not in_selected:
                self.folder_store.remove_failed_file(failed_path)
                continue

            if self._is_under_any(failed_path, inaccessible_prefixes):
                continue

            try:
                st = os.lstat(failed_path)
            except FileNotFoundError:
                self.folder_store.remove_failed_file(failed_path)
                continue
            except OSError:
                if not selection_changed and norm is not None:
                    is_excluded = self.validator.is_excluded_path(
                        norm,
                        base_root=selected_root,
                        check_leaf_dir=not self.validator.is_supported_file(failed_path),
                    )
                    if is_excluded:
                        self.folder_store.remove_failed_file(failed_path)
                continue

            is_dir = stat.S_ISDIR(st.st_mode)
            if not selection_changed and not self.validator.is_path_monitored(
                failed_path, selected_root, is_directory=is_dir, must_exist=False
            ):
                self.folder_store.remove_failed_file(failed_path)
                continue

            if is_dir:
                if os.path.normcase(os.path.normpath(failed_path)) in visited_dirs:
                    self.folder_store.remove_failed_file(failed_path)
            elif not self.validator.is_supported_file(failed_path):
                self.folder_store.remove_failed_file(failed_path)

    def _match_offline_renames(
        self,
        missing_docs: dict[str, IndexedDocument],
        new_files: dict[str, tuple[Path, FileIdentity]],
        *,
        selected_root: Path | None = None,
        allow_outside_existing: bool = False,
    ) -> list[tuple[IndexedDocument, Path, FileIdentity]]:
        """Pair vanished indexed docs with new files sharing ``(volume_id, file_id)``."""
        new_by_identity: dict[tuple[str, str], list[tuple[str, Path, FileIdentity]]] = {}
        for new_key, (new_path, identity) in new_files.items():
            if identity.volume_id is not None and identity.file_id is not None:
                new_by_identity.setdefault(
                    (identity.volume_id, identity.file_id), []
                ).append((new_key, new_path, identity))

        matched: list[tuple[IndexedDocument, Path, FileIdentity]] = []
        consumed_identities: set[tuple[str, str]] = set()
        sorted_miss_keys = sorted(
            missing_docs.keys(),
            key=lambda mk: (missing_docs[mk].root_generation, missing_docs[mk].id),
            reverse=True,
        )
        for miss_key in sorted_miss_keys:
            doc = missing_docs[miss_key]
            if doc.volume_id is None or doc.file_id is None:
                continue
            ident_key = (doc.volume_id, doc.file_id)
            if ident_key in consumed_identities:
                continue
            candidates = new_by_identity.get(ident_key, [])
            if len(candidates) != 1:
                continue
            new_key, new_path, identity = candidates[0]
            if new_key not in new_files:
                continue
            if (doc.extension or "").lower() != new_path.suffix.lower():
                continue
            if not allow_outside_existing or (
                selected_root is not None
                and self.validator.is_within_directory(doc.path, selected_root)
            ):
                if not self.index_manager._is_definitely_missing(doc.path):
                    continue
            if not self._metadata_matches(doc, identity):
                continue

            matched.append((doc, new_path, identity))
            consumed_identities.add(ident_key)
            del missing_docs[miss_key]
            del new_files[new_key]

        return matched

    def _dispatch(
        self,
        *,
        apply_directly: bool,
        cycle_id: int | None,
        is_cancelled: Callable[[], bool] | None,
        created_paths: list[Path],
        modified_paths: list[Path],
        renamed_pairs: list[tuple[IndexedDocument, Path]],
        deleted_docs: list[IndexedDocument],
        access_denied_keys: set[str] | None = None,
        root_generation: int | None = None,
        move_reason: str | None = None,
        write_generation: int | None = None,
        baseline_seq: int | None = None,
        protected_paths_out: list[str] | None = None,
        fatal_errors_out: list[int] | None = None,
    ) -> tuple[int, bool]:
        errors = 0
        denied_keys = access_denied_keys or set()

        if not apply_directly and self.reconcile_queue is not None:
            if is_cancelled is not None and is_cancelled():
                return 0, True
            events: list[MonitorEvent] = []
            seen_deleted: set[int] = set()
            for doc in deleted_docs:
                if doc.id in seen_deleted:
                    continue
                seen_deleted.add(doc.id)
                doc_key = os.path.normcase(os.path.normpath(os.path.abspath(doc.path)))
                events.append(
                    MonitorEvent(
                        event_type=EventType.FILE_DELETED,
                        path=doc.path,
                        is_directory=False,
                        source="reconciler",
                        reason="access_denied" if doc_key in denied_keys else None,
                        root_generation=root_generation,
                        src_doc_id=doc.id,
                        src_volume_id=doc.volume_id,
                        src_file_id=doc.file_id,
                        baseline_seq=baseline_seq,
                    )
                )
            for doc, new_path in renamed_pairs:
                events.append(
                    MonitorEvent(
                        event_type=EventType.FILE_MOVED,
                        path=doc.path,
                        dest_path=str(new_path),
                        is_directory=False,
                        source="reconciler",
                        reason=move_reason,
                        root_generation=root_generation,
                        src_doc_id=doc.id,
                        src_volume_id=doc.volume_id,
                        src_file_id=doc.file_id,
                        baseline_seq=baseline_seq,
                    )
                )
            for path in created_paths:
                events.append(
                    MonitorEvent(
                        event_type=EventType.FILE_CREATED,
                        path=str(path),
                        is_directory=False,
                        source="reconciler",
                        root_generation=root_generation,
                        baseline_seq=baseline_seq,
                    )
                )
            for path in modified_paths:
                events.append(
                    MonitorEvent(
                        event_type=EventType.FILE_MODIFIED,
                        path=str(path),
                        is_directory=False,
                        source="reconciler",
                        root_generation=root_generation,
                        baseline_seq=baseline_seq,
                    )
                )
            if is_cancelled is not None and is_cancelled():
                return 0, True
            self.reconcile_queue.enqueue_batch(events, cycle_id=cycle_id)
            return 0, bool(is_cancelled is not None and is_cancelled())

        seen_direct_deleted: set[int] = set()
        for doc in deleted_docs:
            if doc.id in seen_direct_deleted:
                continue
            seen_direct_deleted.add(doc.id)
            if is_cancelled is not None and is_cancelled():
                return errors, True
            doc_key = os.path.normcase(os.path.normpath(os.path.abspath(doc.path)))
            is_denied = doc_key in denied_keys
            try:
                self.index_manager.delete_file(doc.path, root_generation=write_generation)
                self.folder_store.remove_failed_file(doc.path)
            except Exception as exc:
                errors += 1
                if is_denied:
                    self.folder_store.remove_failed_file(doc.path)
                else:
                    self.folder_store.add_failed_file(doc.path)
                logger.warning("Reconcile delete failed for %s: %s", doc.path, exc)

        for doc, new_path in renamed_pairs:
            if is_cancelled is not None and is_cancelled():
                return errors, True
            try:
                source_gen = None if move_reason == "recovery_same_volume" else write_generation
                self.index_manager.rename_or_move(
                    doc.path,
                    new_path,
                    is_dest_monitored=True,
                    source_root_generation=source_gen,
                    target_root_generation=write_generation,
                )
                self.folder_store.remove_failed_file(doc.path)
                self.folder_store.remove_failed_file(new_path)
            except FileNotFoundError:
                self.folder_store.remove_failed_file(new_path)
            except (FileLockedError, PermissionError, OSError) as exc:
                errors += 1
                self.folder_store.add_failed_file(new_path)
                if protected_paths_out is not None:
                    protected_paths_out.append(str(new_path))
                logger.warning(
                    "Reconcile rename inaccessible (%s -> %s): %s",
                    doc.path,
                    new_path,
                    exc,
                )
            except Exception as exc:
                errors += 1
                if isinstance(exc, sqlite3.Error) and fatal_errors_out is not None:
                    fatal_errors_out[0] += 1
                elif protected_paths_out is not None:
                    protected_paths_out.append(str(new_path))
                self.folder_store.add_failed_file(new_path)
                logger.warning(
                    "Reconcile rename failed (%s -> %s): %s",
                    doc.path,
                    new_path,
                    exc,
                )

        for path in created_paths:
            if is_cancelled is not None and is_cancelled():
                return errors, True
            try:
                self.index_manager.index_file(path, root_generation=write_generation)
                self.folder_store.remove_failed_file(path)
            except FileNotFoundError:
                self.folder_store.remove_failed_file(path)
            except (FileLockedError, PermissionError, OSError) as exc:
                errors += 1
                self.folder_store.add_failed_file(path)
                if protected_paths_out is not None:
                    protected_paths_out.append(str(path))
                logger.warning("Reconcile index inaccessible for %s: %s", path, exc)
            except Exception as exc:
                errors += 1
                if isinstance(exc, sqlite3.Error) and fatal_errors_out is not None:
                    fatal_errors_out[0] += 1
                elif protected_paths_out is not None:
                    protected_paths_out.append(str(path))
                self.folder_store.add_failed_file(path)
                logger.warning("Reconcile index failed for %s: %s", path, exc)

        for path in modified_paths:
            if is_cancelled is not None and is_cancelled():
                return errors, True
            try:
                self.index_manager.index_file(path, root_generation=write_generation)
                self.folder_store.remove_failed_file(path)
            except FileNotFoundError:
                self.folder_store.remove_failed_file(path)
            except (FileLockedError, PermissionError, OSError) as exc:
                errors += 1
                self.folder_store.add_failed_file(path)
                if protected_paths_out is not None:
                    protected_paths_out.append(str(path))
                logger.warning("Reconcile update inaccessible for %s: %s", path, exc)
            except Exception as exc:
                errors += 1
                if isinstance(exc, sqlite3.Error) and fatal_errors_out is not None:
                    fatal_errors_out[0] += 1
                elif protected_paths_out is not None:
                    protected_paths_out.append(str(path))
                self.folder_store.add_failed_file(path)
                logger.warning("Reconcile update failed for %s: %s", path, exc)

        return errors, bool(is_cancelled is not None and is_cancelled())

    def _reconcile_scope(
        self,
        *,
        scope: str,
        scan_dirs: list[Path],
        selected_root: Path | None,
        snapshot_version: int | None,
        cycle_id: int | None,
        doc_filter: Callable[[IndexedDocument], bool],
        apply_directly: bool,
        run_repair: bool,
        scope_prefixes: list[Path],
        recovery_mode: str,
        root_generation: int,
        baseline_seq: int | None = None,
        extra_rename_matcher: Callable[
            [dict[str, IndexedDocument], dict[str, tuple[Path, FileIdentity]]],
            list[tuple[IndexedDocument, Path, FileIdentity]],
        ]
        | None = None,
    ) -> ReconcileReport:
        start = time.perf_counter()

        def is_cancelled() -> bool:
            return self._is_cancelled(cycle_id, snapshot_version)

        if is_cancelled():
            return ReconcileReport(
                scope=scope,
                selection_changed=True,
                cancelled=True,
                duration_seconds=time.perf_counter() - start,
            )

        repaired = (
            self.index_manager.repair_consistency()
            if run_repair
            else {"orphan_lancedb_docs_removed": 0, "incomplete_docs_removed": 0}
        )

        scanned: dict[str, tuple[Path, FileIdentity]] = {}
        inaccessible_prefixes: list[Path] = []
        inaccessible_files: dict[str, Path] = {}
        transient_error_files: dict[str, Path] = {}
        visited_dirs: set[str] = set()
        scan_errors = 0

        for scan_dir in scan_dirs:
            if is_cancelled():
                return ReconcileReport(
                    scope=scope,
                    scanned_files=len(scanned),
                    skipped_errors=scan_errors,
                    repaired_orphans=repaired["orphan_lancedb_docs_removed"],
                    repaired_incomplete=repaired["incomplete_docs_removed"],
                    selection_changed=True,
                    cancelled=True,
                    duration_seconds=time.perf_counter() - start,
                )
            scan_errors += self._scan_root(
                scan_dir,
                selected_root,
                scanned,
                inaccessible_prefixes,
                inaccessible_files,
                transient_error_files,
                visited_dirs,
                is_cancelled=is_cancelled,
            )

        if is_cancelled():
            return ReconcileReport(
                scope=scope,
                scanned_files=len(scanned),
                skipped_errors=scan_errors,
                repaired_orphans=repaired["orphan_lancedb_docs_removed"],
                repaired_incomplete=repaired["incomplete_docs_removed"],
                selection_changed=True,
                cancelled=True,
                duration_seconds=time.perf_counter() - start,
            )

        all_scoped_docs = [
            doc for doc in self.index_manager.get_all_documents() if doc_filter(doc)
        ]

        selection_changed = (
            snapshot_version is not None
            and self.folder_store.get_selection_version() != snapshot_version
        )

        unchanged = 0
        backfilled = 0
        modified_paths: list[Path] = []
        missing_docs: dict[str, IndexedDocument] = {}
        access_denied_docs: dict[str, IndexedDocument] = {}
        new_files: dict[str, tuple[Path, FileIdentity]] = {}
        renamed_pairs: list[tuple[IndexedDocument, Path]] = []
        deleted_docs: list[IndexedDocument] = []
        created_paths: list[Path] = []
        access_denied_keys: set[str] = set()
        # Scope-aware protection handles inaccessible files/directories without blocking valid cleanup globally.
        clean_scan = True

        is_recovery_mode = recovery_mode in (
            RECOVERY_SAME_VOLUME,
            RECOVERY_CROSS_VOLUME,
        )

        if is_recovery_mode:
            active_by_key = {
                os.path.normcase(os.path.normpath(os.path.abspath(doc.path))): doc
                for doc in all_scoped_docs
                if doc.root_generation == root_generation
            }
            old_by_key: dict[str, IndexedDocument] = {}
            for doc in all_scoped_docs:
                if doc.root_generation < root_generation:
                    dkey = os.path.normcase(os.path.normpath(os.path.abspath(doc.path)))
                    prev_doc = old_by_key.get(dkey)
                    if prev_doc is None or (doc.root_generation, doc.id) > (
                        prev_doc.root_generation,
                        prev_doc.id,
                    ):
                        old_by_key[dkey] = doc
            matched_old_keys: set[str] = set()

            for key, (disk_path, identity) in scanned.items():
                if is_cancelled():
                    return ReconcileReport(
                        scope=scope,
                        scanned_files=len(scanned),
                        skipped_errors=scan_errors,
                        repaired_orphans=repaired["orphan_lancedb_docs_removed"],
                        repaired_incomplete=repaired["incomplete_docs_removed"],
                        selection_changed=True,
                        cancelled=True,
                        clean_scan=False,
                        duration_seconds=time.perf_counter() - start,
                    )
                active_doc = active_by_key.get(key)
                if active_doc is not None:
                    if self._metadata_matches(active_doc, identity):
                        unchanged += 1
                        self.folder_store.remove_failed_file(disk_path)
                        if (
                            (active_doc.volume_id is None and identity.volume_id is not None)
                            or (active_doc.file_id is None and identity.file_id is not None)
                        ):
                            if self.index_manager.backfill_identity(
                                active_doc.id, identity.volume_id, identity.file_id
                            ):
                                backfilled += 1
                    else:
                        modified_paths.append(disk_path)
                    continue

                if recovery_mode == RECOVERY_SAME_VOLUME:
                    old_doc = old_by_key.get(key)
                    if (
                        old_doc is not None
                        and (old_doc.extension or "").lower() == disk_path.suffix.lower()
                        and old_doc.volume_id is not None
                        and old_doc.file_id is not None
                        and identity.volume_id == old_doc.volume_id
                        and identity.file_id == old_doc.file_id
                        and self._metadata_matches(old_doc, identity)
                    ):
                        unchanged += 1
                        matched_old_keys.add(key)
                        self.index_manager.mark_document_generation(
                            old_doc.id, root_generation, identity=identity
                        )
                        self.folder_store.remove_failed_file(disk_path)
                        continue
                new_files[key] = (disk_path, identity)

            if recovery_mode == RECOVERY_SAME_VOLUME:
                old_candidates = {
                    k: doc for k, doc in old_by_key.items() if k not in matched_old_keys
                }
                matched_renames = self._match_offline_renames(
                    old_candidates,
                    new_files,
                    selected_root=selected_root,
                    allow_outside_existing=True,
                )
                renamed_pairs = [(doc, new_path) for doc, new_path, _ in matched_renames]

            created_paths = [pair[0] for pair in new_files.values()]

            for key, path in inaccessible_files.items():
                self.folder_store.add_failed_file(path)
        elif recovery_mode != RECOVERY_ACTIVE:
            return ReconcileReport(
                scope=scope,
                scanned_files=len(scanned),
                skipped_errors=scan_errors + 1,
                repaired_orphans=repaired["orphan_lancedb_docs_removed"],
                repaired_incomplete=repaired["incomplete_docs_removed"],
                recovery_required=(recovery_mode == RECOVERY_REQUIRED),
                root_unavailable=(recovery_mode == RECOVERY_TEMP_UNAVAILABLE),
                clean_scan=False,
                duration_seconds=time.perf_counter() - start,
            )
        else:
            docs_by_key = {
                os.path.normcase(os.path.normpath(os.path.abspath(doc.path))): doc
                for doc in all_scoped_docs
            }

            for key, doc in docs_by_key.items():
                if is_cancelled():
                    return ReconcileReport(
                        scope=scope,
                        scanned_files=len(scanned),
                        skipped_errors=scan_errors,
                        repaired_orphans=repaired["orphan_lancedb_docs_removed"],
                        repaired_incomplete=repaired["incomplete_docs_removed"],
                        selection_changed=True,
                        cancelled=True,
                        clean_scan=False,
                        duration_seconds=time.perf_counter() - start,
                    )
                disk_entry = scanned.get(key)
                if disk_entry is None:
                    if self._is_under_any(doc.path, inaccessible_prefixes):
                        continue
                    if key in transient_error_files:
                        continue
                    if key in inaccessible_files:
                        access_denied_docs[key] = doc
                        self.folder_store.remove_failed_file(doc.path)
                        continue
                    if selection_changed:
                        # Do not prune out-of-snapshot docs when user modified selections mid-scan.
                        if self._is_under_any(doc.path, scan_dirs) and self.index_manager._is_definitely_missing(
                            doc.path
                        ):
                            missing_docs[key] = doc
                        continue
                    missing_docs[key] = doc
                    continue

                disk_path, identity = disk_entry
                if self._metadata_matches(doc, identity):
                    unchanged += 1
                    self.folder_store.remove_failed_file(disk_path)
                    if (
                        (doc.volume_id is None and identity.volume_id is not None)
                        or (doc.file_id is None and identity.file_id is not None)
                    ):
                        if self.index_manager.backfill_identity(
                            doc.id, identity.volume_id, identity.file_id
                        ):
                            backfilled += 1
                else:
                    modified_paths.append(disk_path)

            for key, pair in scanned.items():
                if key not in docs_by_key:
                    new_files[key] = pair

            # Record never-indexed individual inaccessible files for diagnostics/failed-name search.
            for key, path in inaccessible_files.items():
                if key not in access_denied_docs:
                    self.folder_store.add_failed_file(path)

            matched_renames = self._match_offline_renames(missing_docs, new_files)
            if extra_rename_matcher is not None:
                matched_renames.extend(extra_rename_matcher(missing_docs, new_files))

            renamed_pairs = [(doc, new_path) for doc, new_path, _ in matched_renames]
            access_denied_keys = set(access_denied_docs.keys())
            access_denied_ids = {doc.id for doc in access_denied_docs.values()}
            deleted_docs = list(access_denied_docs.values()) + [
                doc for doc in missing_docs.values() if doc.id not in access_denied_ids
            ]
            created_paths = [pair[0] for pair in new_files.values()]

        if is_cancelled():
            return ReconcileReport(
                scope=scope,
                scanned_files=len(scanned),
                unchanged=unchanged,
                backfilled_file_ids=backfilled,
                skipped_errors=scan_errors,
                repaired_orphans=repaired["orphan_lancedb_docs_removed"],
                repaired_incomplete=repaired["incomplete_docs_removed"],
                selection_changed=True,
                cancelled=True,
                clean_scan=False,
                duration_seconds=time.perf_counter() - start,
            )

        move_reason = "recovery_same_volume" if recovery_mode == RECOVERY_SAME_VOLUME else None
        event_gen = int(root_generation)
        write_gen = int(root_generation)
        dispatch_protected_paths: list[str] = []
        fatal_dispatch_errors = [0]

        protected_prefixes_list = [str(p) for p in inaccessible_prefixes]
        scan_protected_paths = [str(p) for p in inaccessible_files.values()] + [
            str(p) for p in transient_error_files.values()
        ]
        if cycle_id is not None and self.reconcile_queue is not None:
            self.reconcile_queue.add_protected_scopes(
                protected_prefixes_list, scan_protected_paths, cycle_id=cycle_id
            )

        dispatch_errors, dispatch_cancelled = self._dispatch(
            apply_directly=apply_directly,
            cycle_id=cycle_id,
            is_cancelled=is_cancelled,
            created_paths=created_paths,
            modified_paths=modified_paths,
            renamed_pairs=renamed_pairs,
            deleted_docs=deleted_docs,
            access_denied_keys=access_denied_keys,
            root_generation=event_gen,
            move_reason=move_reason,
            write_generation=write_gen,
            baseline_seq=baseline_seq,
            protected_paths_out=dispatch_protected_paths,
            fatal_errors_out=fatal_dispatch_errors,
        )

        if dispatch_cancelled or is_cancelled():
            return ReconcileReport(
                scope=scope,
                scanned_files=len(scanned),
                unchanged=unchanged,
                backfilled_file_ids=backfilled,
                skipped_errors=scan_errors + dispatch_errors,
                repaired_orphans=repaired["orphan_lancedb_docs_removed"],
                repaired_incomplete=repaired["incomplete_docs_removed"],
                selection_changed=True,
                cancelled=True,
                clean_scan=False,
                duration_seconds=time.perf_counter() - start,
            )

        self._cleanup_resolved_failed_files(
            selected_root=selected_root,
            scope_prefixes=scope_prefixes,
            inaccessible_prefixes=inaccessible_prefixes,
            access_denied_keys=access_denied_keys,
            visited_dirs=visited_dirs,
            selection_changed=selection_changed,
        )

        all_protected_paths = tuple(dict.fromkeys(scan_protected_paths + dispatch_protected_paths))
        duration = time.perf_counter() - start
        return ReconcileReport(
            scope=scope,
            scanned_files=len(scanned),
            unchanged=unchanged,
            backfilled_file_ids=backfilled,
            created=len(created_paths),
            modified=len(modified_paths),
            renamed=len(renamed_pairs),
            deleted=len(deleted_docs),
            skipped_errors=scan_errors + dispatch_errors,
            repaired_orphans=repaired["orphan_lancedb_docs_removed"],
            repaired_incomplete=repaired["incomplete_docs_removed"],
            selection_changed=selection_changed or is_cancelled(),
            cancelled=is_cancelled(),
            clean_scan=clean_scan and (fatal_dispatch_errors[0] == 0),
            protected_prefixes=tuple(protected_prefixes_list),
            protected_paths=all_protected_paths,
            duration_seconds=duration,
        )

    # ------------------------------------------------------------------
    # Recovery delayed cleanup helpers
    # ------------------------------------------------------------------

    def drain_pending_cleanup(self, batch_size: int = 200) -> bool:
        """Idempotently remove persisted obsolete document IDs from SQLite and LanceDB."""
        pending = self.folder_store.get_pending_cleanup_doc_ids()
        for start_idx in range(0, len(pending), max(1, batch_size)):
            batch = pending[start_idx : start_idx + max(1, batch_size)]
            try:
                self.index_manager.delete_documents_by_ids(batch)
                self.folder_store.mark_cleanup_docs_removed(batch)
            except Exception as exc:
                logger.warning(
                    "Obsolete recovery cleanup failed for batch (%d docs); retaining for retry: %s",
                    len(batch),
                    exc,
                )
                return False

        try:
            self.index_manager.repair_consistency()
            info = self.folder_store.get_recovery_info()
            prev_root = info.get("previous_root")
            cur_root = self.folder_store.get_root()
            if prev_root and (
                cur_root is None
                or not self.validator.is_within_directory(str(prev_root), cur_root)
            ):
                self.folder_store.remove_failed_files_prefix(str(prev_root))
            self.folder_store.complete_root_recovery()
        except Exception as exc:
            logger.warning(
                "Finalizing obsolete recovery cleanup failed; retaining CLEANING_OBSOLETE for retry: %s",
                exc,
            )
            return False
        return True

    def finalize_recovery_cleanup(
        self,
        *,
        clean_scan: bool = True,
        protected_prefixes: Iterable[str] = (),
        protected_paths: Iterable[str] = (),
    ) -> bool:
        """Delete obsolete old-root records while preserving inaccessible subtrees/files."""
        rec_state = self.folder_store.get_recovery_state()
        if rec_state == RECOVERY_CLEANING_OBSOLETE:
            return self.drain_pending_cleanup()
        if rec_state not in (RECOVERY_SAME_VOLUME, RECOVERY_CROSS_VOLUME):
            return True
        if not clean_scan:
            logger.warning(
                "New-root recovery scan/indexing did not complete cleanly; "
                "preserving existing old-root index."
            )
            return False

        cur_gen = self.folder_store.get_root_generation()
        cur_root = self.folder_store.get_root()
        old_docs = [
            doc
            for doc in self.index_manager.get_all_documents()
            if doc.root_generation < cur_gen
        ]
        prefix_list = [
            Path(os.path.normpath(os.path.abspath(str(p))))
            for p in protected_prefixes
        ]
        protected_path_keys = {
            os.path.normcase(os.path.normpath(os.path.abspath(str(p))))
            for p in protected_paths
        }

        if cur_root is not None:
            for failed in self.folder_store.list_failed_files():
                if self.validator.is_within_directory(failed, cur_root):
                    fpath = Path(os.path.normpath(os.path.abspath(failed)))
                    if fpath.is_dir():
                        prefix_list.append(fpath)
                    elif not self.validator.is_supported_file(fpath):
                        prefix_list.append(fpath)
                    else:
                        protected_path_keys.add(os.path.normcase(str(fpath)))

        protected_doc_ids: list[int] = []
        obsolete_doc_ids: list[int] = []
        for doc in old_docs:
            doc_key = os.path.normcase(os.path.normpath(os.path.abspath(doc.path)))
            in_cur_root = (
                cur_root is not None
                and self.validator.is_within_directory(doc.path, cur_root)
            )
            is_protected = (
                (prefix_list and self._is_under_any(doc.path, prefix_list))
                or (in_cur_root and doc_key in protected_path_keys)
            )
            if is_protected:
                protected_doc_ids.append(doc.id)
            else:
                obsolete_doc_ids.append(doc.id)

        self.folder_store.begin_obsolete_cleanup(
            obsolete_doc_ids,
            protected_doc_ids=protected_doc_ids,
        )
        return self.drain_pending_cleanup()

    # ------------------------------------------------------------------
    # Public reconciliation entry points
    # ------------------------------------------------------------------

    def reconcile_all(
        self,
        *,
        apply_directly: bool | None = None,
        prune_when_empty: bool | None = None,
        baseline_seq: int | None = None,
    ) -> ReconcileReport:
        """Perform startup or periodic reconciliation with root-health and recovery guards."""
        if apply_directly is None:
            apply_directly = self.reconcile_queue is None
        if prune_when_empty is None:
            prune_when_empty = self.folder_store.has_configured_root()

        cur_state = self.folder_store.get_recovery_state()
        if cur_state == RECOVERY_CLEANING_OBSOLETE:
            if not self.drain_pending_cleanup():
                return ReconcileReport(scope="full", skipped_errors=1, clean_scan=False)
            cur_state = self.folder_store.get_recovery_state()

        if cur_state == RECOVERY_REQUIRED:
            return ReconcileReport(
                scope="full",
                recovery_required=True,
                skipped_errors=1,
                clean_scan=False,
            )

        cycle_id: int | None = None
        if not apply_directly and self.reconcile_queue is not None:
            cycle_id = self.reconcile_queue.begin_cycle(
                selection_version=self.folder_store.get_selection_version(),
                is_full=True,
                root_generation=self.folder_store.get_root_generation(),
                baseline_seq=baseline_seq,
            )
            if cycle_id is None:
                return ReconcileReport(scope="full", deferred=True)

        snapshot_version: int | None = None
        scan_ok = True
        try:
            snapshot_version, selected_root = (
                self.folder_store.snapshot_effective_selection()
            )
            cur_state = self.folder_store.get_recovery_state()
            cur_gen = self.folder_store.get_root_generation()
            scan_dirs = [selected_root] if selected_root is not None else []
            if cycle_id is not None and self.reconcile_queue is not None:
                self.reconcile_queue.set_cycle_selection_version(
                    cycle_id, snapshot_version
                )

            if self._is_cancelled(cycle_id, snapshot_version):
                report = ReconcileReport(
                    scope="full",
                    selection_changed=True,
                    cancelled=True,
                    clean_scan=False,
                )
            elif cur_state in (RECOVERY_REQUIRED, RECOVERY_CLEANING_OBSOLETE):
                scan_ok = False
                report = ReconcileReport(
                    scope="full",
                    recovery_required=(cur_state == RECOVERY_REQUIRED),
                    skipped_errors=1,
                    clean_scan=False,
                )
            elif selected_root is None and not prune_when_empty:
                repaired = self.index_manager.repair_consistency()
                cancelled_now = self._is_cancelled(cycle_id, snapshot_version)
                report = ReconcileReport(
                    scope="full",
                    repaired_orphans=repaired["orphan_lancedb_docs_removed"],
                    repaired_incomplete=repaired["incomplete_docs_removed"],
                    selection_changed=(
                        self.folder_store.get_selection_version() != snapshot_version
                    ),
                    cancelled=cancelled_now,
                )
            elif selected_root is not None:
                expected_vol = self.folder_store.get_root_volume_id()
                health = self.validator.classify_root_health(
                    selected_root, expected_volume_id=expected_vol
                )
                if health.status == "temporarily_unavailable":
                    if cur_state not in (RECOVERY_SAME_VOLUME, RECOVERY_CROSS_VOLUME):
                        self.folder_store.mark_temporarily_unavailable(
                            health.reason or "temporarily_unavailable"
                        )
                    scan_ok = False
                    report = ReconcileReport(
                        scope="full",
                        root_unavailable=True,
                        skipped_errors=1,
                        clean_scan=False,
                    )
                elif health.status == "recovery_required":
                    if cur_state in (RECOVERY_SAME_VOLUME, RECOVERY_CROSS_VOLUME):
                        self.folder_store.abort_recovery_to_required(
                            health.reason or "recovery_target_invalid"
                        )
                    else:
                        self.folder_store.enter_recovery_required(
                            health.reason or "root_missing_or_invalid"
                        )
                    scan_ok = False
                    report = ReconcileReport(
                        scope="full",
                        recovery_required=True,
                        skipped_errors=1,
                        clean_scan=False,
                    )
                else:
                    if cur_state == RECOVERY_TEMP_UNAVAILABLE:
                        self.folder_store.restore_available(
                            health.resolved_path, health.volume_id
                        )
                        cur_state = RECOVERY_ACTIVE
                    else:
                        self.folder_store.ensure_root_volume_id(health.volume_id)
                    report = self._reconcile_scope(
                        scope="full",
                        scan_dirs=scan_dirs,
                        selected_root=selected_root,
                        snapshot_version=snapshot_version,
                        cycle_id=cycle_id,
                        doc_filter=lambda _doc: True,
                        apply_directly=apply_directly,
                        run_repair=True,
                        scope_prefixes=[],
                        recovery_mode=cur_state,
                        root_generation=cur_gen,
                        baseline_seq=baseline_seq,
                    )
            else:
                report = self._reconcile_scope(
                    scope="full",
                    scan_dirs=scan_dirs,
                    selected_root=selected_root,
                    snapshot_version=snapshot_version,
                    cycle_id=cycle_id,
                    doc_filter=lambda _doc: True,
                    apply_directly=apply_directly,
                    run_repair=True,
                    scope_prefixes=[],
                    recovery_mode=cur_state,
                    root_generation=cur_gen,
                    baseline_seq=baseline_seq,
                )
        except Exception:
            if cycle_id is not None and self.reconcile_queue is not None:
                self.reconcile_queue.abort_cycle(cycle_id)
            raise

        was_cancelled = report.cancelled or self._is_cancelled(
            cycle_id, snapshot_version
        )
        if cycle_id is not None and self.reconcile_queue is not None:
            self.reconcile_queue.finish_enqueueing(
                cycle_id,
                scan_succeeded=scan_ok and not was_cancelled,
                cancelled=was_cancelled,
                clean_scan=report.clean_scan and not was_cancelled,
            )
        elif not was_cancelled and not report.selection_changed and scan_ok:
            if cur_state in (
                RECOVERY_SAME_VOLUME,
                RECOVERY_CROSS_VOLUME,
                RECOVERY_CLEANING_OBSOLETE,
            ):
                if self.finalize_recovery_cleanup(
                    clean_scan=report.clean_scan,
                    protected_prefixes=report.protected_prefixes,
                    protected_paths=report.protected_paths,
                ):
                    self.mark_reconciled()
            else:
                self.mark_reconciled()

        with self._report_lock:
            self._last_report = report
        return report

    def get_last_report(self) -> ReconcileReport | None:
        with self._report_lock:
            return self._last_report

    def reconcile_directory(
        self,
        raw_dir_path: str | Path,
        *,
        apply_directly: bool | None = None,
    ) -> ReconcileReport:
        """Reconcile a single directory subtree (used for event-loss recovery)."""
        if apply_directly is None:
            apply_directly = self.reconcile_queue is None

        cur_state = self.folder_store.get_recovery_state()
        if cur_state != RECOVERY_ACTIVE:
            if (
                cur_state in (RECOVERY_SAME_VOLUME, RECOVERY_CROSS_VOLUME)
                and not apply_directly
                and self.reconcile_queue is not None
                and self.reconcile_queue.is_busy()
            ):
                self.reconcile_queue.record_follow_up(is_full=True)
                return ReconcileReport(
                    scope=f"dir:{raw_dir_path}",
                    deferred=True,
                    skipped_errors=1,
                    clean_scan=False,
                )
            return ReconcileReport(
                scope=f"dir:{raw_dir_path}",
                skipped_errors=1,
                recovery_required=(cur_state == RECOVERY_REQUIRED),
                root_unavailable=(cur_state == RECOVERY_TEMP_UNAVAILABLE),
                clean_scan=False,
            )

        norm = self.validator.normalize_path(raw_dir_path)
        if norm is None:
            return ReconcileReport(scope=f"dir:{raw_dir_path}")

        cycle_id: int | None = None
        if not apply_directly and self.reconcile_queue is not None:
            cycle_id = self.reconcile_queue.begin_cycle(
                selection_version=self.folder_store.get_selection_version(),
                is_full=False,
                dir_path=str(norm),
                root_generation=self.folder_store.get_root_generation(),
            )
            if cycle_id is None:
                return ReconcileReport(scope=f"dir:{norm}", deferred=True)

        snapshot_version: int | None = None
        scan_ok = True
        try:
            snapshot_version, selected_root = (
                self.folder_store.snapshot_effective_selection()
            )
            cur_state = self.folder_store.get_recovery_state()
            cur_gen = self.folder_store.get_root_generation()
            if cycle_id is not None and self.reconcile_queue is not None:
                self.reconcile_queue.set_cycle_selection_version(
                    cycle_id, snapshot_version
                )

            if cur_state != RECOVERY_ACTIVE:
                scan_ok = False
                report = ReconcileReport(
                    scope=f"dir:{norm}",
                    skipped_errors=1,
                    recovery_required=(cur_state == RECOVERY_REQUIRED),
                    root_unavailable=(cur_state == RECOVERY_TEMP_UNAVAILABLE),
                    clean_scan=False,
                )
            elif self._is_cancelled(cycle_id, snapshot_version):
                report = ReconcileReport(
                    scope=f"dir:{norm}", selection_changed=True, cancelled=True, clean_scan=False
                )
            elif selected_root is not None and (
                self.validator.classify_root_health(
                    selected_root, expected_volume_id=self.folder_store.get_root_volume_id()
                ).status != "healthy"
            ):
                health = self.validator.classify_root_health(
                    selected_root, expected_volume_id=self.folder_store.get_root_volume_id()
                )
                if health.status == "temporarily_unavailable":
                    self.folder_store.mark_temporarily_unavailable(
                        health.reason or "temporarily_unavailable"
                    )
                else:
                    self.folder_store.enter_recovery_required(
                        health.reason or "root_missing_or_invalid"
                    )
                scan_ok = False
                report = ReconcileReport(
                    scope=f"dir:{norm}",
                    skipped_errors=1,
                    root_unavailable=(health.status == "temporarily_unavailable"),
                    recovery_required=(health.status == "recovery_required"),
                    clean_scan=False,
                )
            else:
                safe, reason = self.validator.inspect_chain(norm, check_leaf=True)
                if not safe and reason == "inaccessible":
                    self.folder_store.add_failed_file(norm)
                    report = ReconcileReport(
                        scope=f"dir:{norm}",
                        skipped_errors=1,
                        selection_changed=self._is_cancelled(
                            cycle_id, snapshot_version
                        ),
                        cancelled=self._is_cancelled(cycle_id, snapshot_version),
                        clean_scan=False,
                    )
                else:
                    in_scope = self.validator.is_path_monitored(
                        norm, selected_root, is_directory=True, must_exist=True
                    )
                    scan_dirs = [norm] if in_scope else []
                    report = self._reconcile_scope(
                        scope=f"dir:{norm}",
                        scan_dirs=scan_dirs,
                        selected_root=selected_root,
                        snapshot_version=snapshot_version,
                        cycle_id=cycle_id,
                        doc_filter=lambda doc: self.validator.is_within_directory(
                            doc.path, norm
                        ),
                        apply_directly=apply_directly,
                        run_repair=False,
                        scope_prefixes=[norm],
                        recovery_mode=cur_state,
                        root_generation=cur_gen,
                    )
        except Exception:
            if cycle_id is not None and self.reconcile_queue is not None:
                self.reconcile_queue.abort_cycle(cycle_id)
            raise

        was_cancelled = report.cancelled or self._is_cancelled(
            cycle_id, snapshot_version
        )
        if cycle_id is not None and self.reconcile_queue is not None:
            self.reconcile_queue.finish_enqueueing(
                cycle_id,
                scan_succeeded=scan_ok and not was_cancelled,
                cancelled=was_cancelled,
                clean_scan=report.clean_scan and not was_cancelled,
            )
        return report

    def reconcile_directory_move(
        self,
        src_dir_path: str | Path,
        dest_dir_path: str | Path,
        *,
        apply_directly: bool | None = None,
    ) -> ReconcileReport:
        """Reconcile source and destination subtrees together for directory moves."""
        if apply_directly is None:
            apply_directly = self.reconcile_queue is None

        cur_state = self.folder_store.get_recovery_state()
        if cur_state != RECOVERY_ACTIVE:
            if (
                cur_state in (RECOVERY_SAME_VOLUME, RECOVERY_CROSS_VOLUME)
                and not apply_directly
                and self.reconcile_queue is not None
                and self.reconcile_queue.is_busy()
            ):
                self.reconcile_queue.record_follow_up(is_full=True)
                return ReconcileReport(
                    scope=f"dir_move:{src_dir_path}->{dest_dir_path}",
                    deferred=True,
                    skipped_errors=1,
                    clean_scan=False,
                )
            return ReconcileReport(
                scope=f"dir_move:{src_dir_path}->{dest_dir_path}",
                skipped_errors=1,
                recovery_required=(cur_state == RECOVERY_REQUIRED),
                root_unavailable=(cur_state == RECOVERY_TEMP_UNAVAILABLE),
                clean_scan=False,
            )

        src_norm = self.validator.normalize_path(src_dir_path)
        dest_norm = self.validator.normalize_path(dest_dir_path)
        if src_norm is None and dest_norm is None:
            return ReconcileReport(scope="dir_move")

        cycle_id: int | None = None
        if not apply_directly and self.reconcile_queue is not None:
            cycle_id = self.reconcile_queue.begin_cycle(
                selection_version=self.folder_store.get_selection_version(),
                is_full=False,
                dir_path=str(dest_norm or src_norm),
                root_generation=self.folder_store.get_root_generation(),
            )
            if cycle_id is None:
                return ReconcileReport(
                    scope=f"dir_move:{src_dir_path}->{dest_dir_path}",
                    deferred=True,
                )

        snapshot_version: int | None = None
        scan_ok = True
        try:
            snapshot_version, selected_root = (
                self.folder_store.snapshot_effective_selection()
            )
            cur_state = self.folder_store.get_recovery_state()
            cur_gen = self.folder_store.get_root_generation()
            if cycle_id is not None and self.reconcile_queue is not None:
                self.reconcile_queue.set_cycle_selection_version(
                    cycle_id, snapshot_version
                )

            scan_dirs: list[Path] = []
            scope_prefixes: list[Path] = []
            if dest_norm is not None:
                scope_prefixes.append(dest_norm)
                safe_d, reason_d = self.validator.inspect_chain(
                    dest_norm, check_leaf=True
                )
                if (not safe_d and reason_d == "inaccessible") or self.validator.is_path_monitored(
                    dest_norm, selected_root, is_directory=True, must_exist=True
                ):
                    scan_dirs.append(dest_norm)
            if src_norm is not None:
                scope_prefixes.append(src_norm)
                safe_s, reason_s = self.validator.inspect_chain(
                    src_norm, check_leaf=True
                )
                if (not safe_s and reason_s == "inaccessible") or self.validator.is_path_monitored(
                    src_norm, selected_root, is_directory=True, must_exist=True
                ):
                    scan_dirs.append(src_norm)

            def _in_either(doc: IndexedDocument) -> bool:
                return (
                    src_norm is not None
                    and self.validator.is_within_directory(doc.path, src_norm)
                ) or (
                    dest_norm is not None
                    and self.validator.is_within_directory(doc.path, dest_norm)
                )

            if cur_state != RECOVERY_ACTIVE:
                scan_ok = False
                report = ReconcileReport(
                    scope=f"dir_move:{src_dir_path}->{dest_dir_path}",
                    skipped_errors=1,
                    recovery_required=(cur_state == RECOVERY_REQUIRED),
                    root_unavailable=(cur_state == RECOVERY_TEMP_UNAVAILABLE),
                    clean_scan=False,
                )
            elif self._is_cancelled(cycle_id, snapshot_version):
                report = ReconcileReport(
                    scope=f"dir_move:{src_dir_path}->{dest_dir_path}",
                    selection_changed=True,
                    cancelled=True,
                    clean_scan=False,
                )
            else:
                # Strict identity matching only: unsafe relative-path fallback removed.
                report = self._reconcile_scope(
                    scope=f"dir_move:{src_dir_path}->{dest_dir_path}",
                    scan_dirs=scan_dirs,
                    selected_root=selected_root,
                    snapshot_version=snapshot_version,
                    cycle_id=cycle_id,
                    doc_filter=_in_either,
                    apply_directly=apply_directly,
                    run_repair=False,
                    scope_prefixes=scope_prefixes,
                    recovery_mode=cur_state,
                    root_generation=cur_gen,
                )
        except Exception:
            if cycle_id is not None and self.reconcile_queue is not None:
                self.reconcile_queue.abort_cycle(cycle_id)
            raise

        was_cancelled = report.cancelled or self._is_cancelled(
            cycle_id, snapshot_version
        )
        if cycle_id is not None and self.reconcile_queue is not None:
            self.reconcile_queue.finish_enqueueing(
                cycle_id,
                scan_succeeded=scan_ok and not was_cancelled,
                cancelled=was_cancelled,
                clean_scan=report.clean_scan and not was_cancelled,
            )
        return report

    # ------------------------------------------------------------------
    # Batched directory expansion feeding the desired-state ledger
    # ------------------------------------------------------------------

    def expand_directory_delete(
        self,
        dir_path: str | Path,
        *,
        ledger,
        dir_key: tuple[int, str],
        dir_seq: int,
        root_generation: int,
        batch_size: int = 200,
    ) -> dict[str, int]:
        """Expand a ``DIR_DELETED`` into per-file ``FILE_DELETED`` ledger entries in batches."""
        dir_norm = self.validator.normalize_path(dir_path)
        if dir_norm is None:
            return {"enqueued": 0, "aborted": 0}
        docs = [
            doc
            for doc in self.index_manager.get_all_documents(root_generation=root_generation)
            if self.validator.is_within_directory(doc.path, dir_norm)
        ]
        bsz = max(1, int(batch_size))
        enqueued = 0
        for start in range(0, len(docs), bsz):
            if not ledger.is_dir_seq_current(dir_key, dir_seq):
                return {"enqueued": enqueued, "aborted": 1}
            for doc in docs[start : start + bsz]:
                if not ledger.is_dir_seq_current(dir_key, dir_seq):
                    return {"enqueued": enqueued, "aborted": 1}
                ledger.enqueue(
                    MonitorEvent(
                        event_type=EventType.FILE_DELETED,
                        path=doc.path,
                        is_directory=False,
                        source="dir_expand",
                        root_generation=root_generation,
                    ),
                    origin_dir_key=dir_key,
                    origin_dir_seq=dir_seq,
                )
                enqueued += 1
        return {"enqueued": enqueued, "aborted": 0}

    def expand_directory_create(
        self,
        dir_path: str | Path,
        *,
        ledger,
        dir_key: tuple[int, str],
        dir_seq: int,
        root_generation: int,
        batch_size: int = 200,
    ) -> dict[str, int]:
        """Expand a ``DIR_CREATED`` into per-file ``FILE_CREATED`` ledger entries in batches."""
        selected_root = self.folder_store.get_root()
        dir_norm = self.validator.normalize_path(dir_path)
        if dir_norm is None or selected_root is None:
            return {"enqueued": 0, "aborted": 0, "errors": 0}
        scanned: dict[str, tuple[Path, FileIdentity]] = {}
        inaccessible_prefixes: list[Path] = []
        inaccessible_files: dict[str, Path] = {}
        transient_error_files: dict[str, Path] = {}
        visited_dirs: set[str] = set()
        errors = self._scan_root(
            dir_norm,
            selected_root,
            scanned,
            inaccessible_prefixes,
            inaccessible_files,
            transient_error_files,
            visited_dirs,
            is_cancelled=lambda: not ledger.is_dir_seq_current(dir_key, dir_seq),
        )
        if not ledger.is_dir_seq_current(dir_key, dir_seq):
            return {"enqueued": 0, "aborted": 1, "errors": errors}
        for path in inaccessible_files.values():
            self.folder_store.add_failed_file(path)
        items = list(scanned.values())
        bsz = max(1, int(batch_size))
        enqueued = 0
        for start in range(0, len(items), bsz):
            if not ledger.is_dir_seq_current(dir_key, dir_seq):
                return {"enqueued": enqueued, "aborted": 1, "errors": errors}
            for path, _ident in items[start : start + bsz]:
                if not ledger.is_dir_seq_current(dir_key, dir_seq):
                    return {"enqueued": enqueued, "aborted": 1, "errors": errors}
                ledger.enqueue(
                    MonitorEvent(
                        event_type=EventType.FILE_CREATED,
                        path=str(path),
                        is_directory=False,
                        source="dir_expand",
                        root_generation=root_generation,
                    ),
                    origin_dir_key=dir_key,
                    origin_dir_seq=dir_seq,
                )
                enqueued += 1
        return {"enqueued": enqueued, "aborted": 0, "errors": errors}

    def expand_directory_move(
        self,
        orig_src_dir: str | Path,
        dest_dir: str | Path,
        *,
        ledger,
        dir_key: tuple[int, str],
        dir_seq: int,
        root_generation: int,
        batch_size: int = 200,
    ) -> dict[str, int]:
        """Expand a ``DIR_MOVED`` into batched per-file ledger ops using strict ID matching.

        - Incomplete/inaccessible destination traversal preserves uncertain records.
        - Never uses unsafe relative-path fallback matching.
        - Checks ``ledger.is_dir_seq_current(dir_key, dir_seq)`` before every batch.
        """
        selected_root = self.folder_store.get_root()
        src_norm = self.validator.normalize_path(orig_src_dir)
        dest_norm = self.validator.normalize_path(dest_dir)
        if src_norm is None or dest_norm is None:
            return {"enqueued": 0, "aborted": 0, "errors": 0}

        if not ledger.is_dir_seq_current(dir_key, dir_seq):
            return {"enqueued": 0, "aborted": 1, "errors": 0}

        all_docs = self.index_manager.get_all_documents(root_generation=root_generation)
        scoped_docs = [
            doc
            for doc in all_docs
            if self.validator.is_within_directory(doc.path, src_norm)
            or self.validator.is_within_directory(doc.path, dest_norm)
        ]

        scanned: dict[str, tuple[Path, FileIdentity]] = {}
        inaccessible_prefixes: list[Path] = []
        inaccessible_files: dict[str, Path] = {}
        transient_error_files: dict[str, Path] = {}
        visited_dirs: set[str] = set()
        errors = 0

        dest_in_scope = (
            selected_root is not None
            and self.validator.is_path_monitored(
                dest_norm, selected_root, is_directory=True, must_exist=True
            )
        )
        if dest_in_scope:
            errors += self._scan_root(
                dest_norm,
                selected_root,
                scanned,
                inaccessible_prefixes,
                inaccessible_files,
                transient_error_files,
                visited_dirs,
                is_cancelled=lambda: not ledger.is_dir_seq_current(dir_key, dir_seq),
            )
        elif selected_root is not None:
            # Check whether destination is inaccessible vs genuinely outside/missing.
            safe, reason = self.validator.inspect_chain(dest_norm, check_leaf=True)
            if not safe and reason == "inaccessible":
                inaccessible_prefixes.append(dest_norm)
                self.folder_store.add_failed_file(dest_norm)
                errors += 1

        if not ledger.is_dir_seq_current(dir_key, dir_seq):
            return {"enqueued": 0, "aborted": 1, "errors": errors}

        incomplete_dest = bool(inaccessible_prefixes or inaccessible_files or transient_error_files)
        docs_by_key = {
            os.path.normcase(os.path.normpath(os.path.abspath(doc.path))): doc
            for doc in scoped_docs
        }
        missing_docs: dict[str, IndexedDocument] = {}
        new_files: dict[str, tuple[Path, FileIdentity]] = {}
        modified_paths: list[Path] = []

        for key, doc in docs_by_key.items():
            disk_entry = scanned.get(key)
            if disk_entry is not None:
                disk_path, ident = disk_entry
                if not self._metadata_matches(doc, ident):
                    modified_paths.append(disk_path)
                continue
            # If destination scan was incomplete/inaccessible, preserve uncertain source docs!
            if incomplete_dest:
                continue
            missing_docs[key] = doc

        for key, pair in scanned.items():
            if key not in docs_by_key:
                new_files[key] = pair

        for path in inaccessible_files.values():
            self.folder_store.add_failed_file(path)

        matched_renames = self._match_offline_renames(
            missing_docs,
            new_files,
            selected_root=selected_root,
            allow_outside_existing=True,
        )

        planned: list[MonitorEvent] = []
        for doc, new_path, _ident in matched_renames:
            planned.append(
                MonitorEvent(
                    event_type=EventType.FILE_MOVED,
                    path=doc.path,
                    dest_path=str(new_path),
                    is_directory=False,
                    source="dir_expand",
                    root_generation=root_generation,
                )
            )
        for path, _ident in new_files.values():
            planned.append(
                MonitorEvent(
                    event_type=EventType.FILE_CREATED,
                    path=str(path),
                    is_directory=False,
                    source="dir_expand",
                    root_generation=root_generation,
                )
            )
        for path in modified_paths:
            planned.append(
                MonitorEvent(
                    event_type=EventType.FILE_MODIFIED,
                    path=str(path),
                    is_directory=False,
                    source="dir_expand",
                    root_generation=root_generation,
                )
            )
        if not incomplete_dest:
            for doc in missing_docs.values():
                planned.append(
                    MonitorEvent(
                        event_type=EventType.FILE_DELETED,
                        path=doc.path,
                        is_directory=False,
                        source="dir_expand",
                        root_generation=root_generation,
                    )
                )

        bsz = max(1, int(batch_size))
        enqueued = 0
        for start in range(0, len(planned), bsz):
            if not ledger.is_dir_seq_current(dir_key, dir_seq):
                return {"enqueued": enqueued, "aborted": 1, "errors": errors}
            for ev in planned[start : start + bsz]:
                if not ledger.is_dir_seq_current(dir_key, dir_seq):
                    return {"enqueued": enqueued, "aborted": 1, "errors": errors}
                ledger.enqueue(
                    ev,
                    origin_dir_key=dir_key,
                    origin_dir_seq=dir_seq,
                )
                enqueued += 1
        return {"enqueued": enqueued, "aborted": 0, "errors": errors}

    # ------------------------------------------------------------------
    # Periodic schedule helpers
    # ------------------------------------------------------------------

    def get_last_reconciled_at(self) -> float | None:
        raw = self.folder_store.get_state(_LAST_RECONCILED_KEY)
        if raw is None:
            return None
        try:
            return float(raw)
        except ValueError:
            return None

    def mark_reconciled(self, timestamp: float | None = None) -> None:
        ts = self._clock() if timestamp is None else float(timestamp)
        self.folder_store.set_state(_LAST_RECONCILED_KEY, f"{ts:.6f}")

    def is_periodic_due(
        self,
        interval_seconds: float = RECONCILIATION_INTERVAL_SECONDS,
    ) -> bool:
        last = self.get_last_reconciled_at()
        if last is None:
            return True
        return (self._clock() - last) >= max(0.0, float(interval_seconds))
