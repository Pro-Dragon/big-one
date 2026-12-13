from __future__ import annotations

from dataclasses import dataclass
import errno
import logging
import os
from pathlib import Path
import stat
import time
from typing import Callable

from app.config import RECONCILIATION_INTERVAL_SECONDS
from app.core.index_manager import FileIdentity, IndexedDocument, IndexManager
from app.monitoring.events import EventType, MonitorEvent
from app.monitoring.folder_store import FolderStore
from app.monitoring.path_validator import PathValidator
from app.monitoring.reconcile_queue import ReconciliationQueue

logger = logging.getLogger(__name__)

_MTIME_EPSILON = 1e-6
_LAST_RECONCILED_KEY = "last_reconciled_at"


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
        selected_roots: list[str],
        scanned: dict[str, tuple[Path, FileIdentity]],
        inaccessible_prefixes: list[Path],
        inaccessible_files: dict[str, Path],
        transient_error_files: set[str],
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
            norm, selected_roots, is_directory=True, must_exist=True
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
                        rel = self.validator.to_relative(entry_path)
                        if rel is not None and not self.validator.is_excluded_relative(
                            rel, check_leaf_dir=True
                        ):
                            stack.append(entry_path)
                        continue

                    if not entry.is_file(follow_symlinks=False):
                        continue

                    if not self.validator.is_supported_file(entry_path):
                        continue

                    try:
                        os.lstat(entry_path)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        if self._is_access_denied(exc):
                            inaccessible_files[entry_key] = entry_path
                        else:
                            transient_error_files.add(entry_key)
                            self.folder_store.add_failed_file(entry_path)
                        errors += 1
                        continue

                    identity = self.index_manager.stat_identity(entry_path)
                    if identity is None:
                        continue

                    scanned[entry_key] = (entry_path, identity)
                except OSError as exc:
                    if self._is_access_denied(exc) and self.validator.is_supported_file(
                        entry_path
                    ):
                        inaccessible_files[entry_key] = entry_path
                    elif self.validator.is_supported_file(entry_path):
                        transient_error_files.add(entry_key)
                        if isinstance(exc, PermissionError):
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
        selected_roots: list[str],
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
            rel = self.validator.to_relative(norm) if norm is not None else None
            in_selected = False
            if norm is not None and selected_roots:
                for root_rel in selected_roots:
                    root_abs = self.validator.resolve_relative(root_rel)
                    if root_abs is not None and self.validator.is_within_directory(
                        norm, root_abs
                    ):
                        in_selected = True
                        break
            if not selection_changed and (
                norm is None or rel is None or not in_selected
            ):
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
                if not selection_changed and rel is not None:
                    is_excluded = self.validator.is_excluded_relative(
                        rel,
                        check_leaf_dir=not self.validator.is_supported_file(failed_path),
                    )
                    if is_excluded:
                        self.folder_store.remove_failed_file(failed_path)
                continue

            is_dir = stat.S_ISDIR(st.st_mode)
            if not selection_changed and not self.validator.is_path_monitored(
                failed_path, selected_roots, is_directory=is_dir, must_exist=False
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
    ) -> list[tuple[IndexedDocument, Path, FileIdentity]]:
        """Pair vanished indexed docs with newly discovered files sharing ``file_id``."""
        new_by_file_id: dict[int, list[tuple[str, Path, FileIdentity]]] = {}
        for new_key, (new_path, identity) in new_files.items():
            if identity.file_id is not None:
                new_by_file_id.setdefault(identity.file_id, []).append(
                    (new_key, new_path, identity)
                )

        matched: list[tuple[IndexedDocument, Path, FileIdentity]] = []
        for miss_key in list(missing_docs.keys()):
            doc = missing_docs[miss_key]
            if doc.file_id is None:
                continue
            candidates = new_by_file_id.get(doc.file_id, [])
            if len(candidates) != 1:
                continue
            new_key, new_path, identity = candidates[0]
            if new_key not in new_files:
                continue
            if os.path.exists(doc.path):
                continue
            if not self._metadata_matches(doc, identity):
                continue

            matched.append((doc, new_path, identity))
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
                    )
                )
            for path in created_paths:
                events.append(
                    MonitorEvent(
                        event_type=EventType.FILE_CREATED,
                        path=str(path),
                        is_directory=False,
                        source="reconciler",
                    )
                )
            for path in modified_paths:
                events.append(
                    MonitorEvent(
                        event_type=EventType.FILE_MODIFIED,
                        path=str(path),
                        is_directory=False,
                        source="reconciler",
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
                self.index_manager.delete_file(doc.path)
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
                self.index_manager.rename_or_move(
                    doc.path, new_path, is_dest_monitored=True
                )
                self.folder_store.remove_failed_file(doc.path)
                self.folder_store.remove_failed_file(new_path)
            except FileNotFoundError:
                self.folder_store.remove_failed_file(new_path)
            except Exception as exc:
                errors += 1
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
                self.index_manager.index_file(path)
                self.folder_store.remove_failed_file(path)
            except FileNotFoundError:
                self.folder_store.remove_failed_file(path)
            except Exception as exc:
                errors += 1
                self.folder_store.add_failed_file(path)
                logger.warning("Reconcile index failed for %s: %s", path, exc)

        for path in modified_paths:
            if is_cancelled is not None and is_cancelled():
                return errors, True
            try:
                self.index_manager.index_file(path)
                self.folder_store.remove_failed_file(path)
            except FileNotFoundError:
                self.folder_store.remove_failed_file(path)
            except Exception as exc:
                errors += 1
                self.folder_store.add_failed_file(path)
                logger.warning("Reconcile update failed for %s: %s", path, exc)

        return errors, bool(is_cancelled is not None and is_cancelled())

    def _reconcile_scope(
        self,
        *,
        scope: str,
        scan_dirs: list[Path],
        selected_roots: list[str],
        snapshot_version: int | None,
        cycle_id: int | None,
        doc_filter: Callable[[IndexedDocument], bool],
        apply_directly: bool,
        run_repair: bool,
        scope_prefixes: list[Path],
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
        transient_error_files: set[str] = set()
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
                selected_roots,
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

        existing_docs = [
            doc for doc in self.index_manager.get_all_documents() if doc_filter(doc)
        ]
        docs_by_key = {
            os.path.normcase(os.path.normpath(os.path.abspath(doc.path))): doc
            for doc in existing_docs
        }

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
                    if self._is_under_any(doc.path, scan_dirs) and not os.path.exists(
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
                if doc.file_id is None and identity.file_id is not None:
                    if self.index_manager.backfill_file_id(doc.id, identity.file_id):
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
                duration_seconds=time.perf_counter() - start,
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
                duration_seconds=time.perf_counter() - start,
            )

        self._cleanup_resolved_failed_files(
            selected_roots=selected_roots,
            scope_prefixes=scope_prefixes,
            inaccessible_prefixes=inaccessible_prefixes,
            access_denied_keys=access_denied_keys,
            visited_dirs=visited_dirs,
            selection_changed=selection_changed,
        )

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
            duration_seconds=duration,
        )

    # ------------------------------------------------------------------
    # Public reconciliation entry points
    # ------------------------------------------------------------------

    def reconcile_all(
        self,
        *,
        apply_directly: bool | None = None,
        prune_when_empty: bool | None = None,
    ) -> ReconcileReport:
        """Perform startup or periodic reconciliation across a snapshot of selected folders."""
        if apply_directly is None:
            apply_directly = self.reconcile_queue is None
        if prune_when_empty is None:
            prune_when_empty = self.folder_store.has_configured_folders()

        cycle_id: int | None = None
        if not apply_directly and self.reconcile_queue is not None:
            cycle_id = self.reconcile_queue.begin_cycle(
                selection_version=self.folder_store.get_selection_version(),
                is_full=True,
            )
            if cycle_id is None:
                return ReconcileReport(scope="full", deferred=True)

        snapshot_version: int | None = None
        try:
            snapshot_version, selected_roots, scan_dirs = (
                self.folder_store.snapshot_effective_selection()
            )
            if cycle_id is not None and self.reconcile_queue is not None:
                self.reconcile_queue.set_cycle_selection_version(
                    cycle_id, snapshot_version
                )

            if self._is_cancelled(cycle_id, snapshot_version):
                report = ReconcileReport(
                    scope="full", selection_changed=True, cancelled=True
                )
            elif not selected_roots and not prune_when_empty:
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
            else:
                report = self._reconcile_scope(
                    scope="full",
                    scan_dirs=scan_dirs,
                    selected_roots=selected_roots,
                    snapshot_version=snapshot_version,
                    cycle_id=cycle_id,
                    doc_filter=lambda _doc: True,
                    apply_directly=apply_directly,
                    run_repair=True,
                    scope_prefixes=[],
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
                scan_succeeded=not was_cancelled,
                cancelled=was_cancelled,
            )
        elif not was_cancelled and not report.selection_changed:
            self.mark_reconciled()

        return report

    def reconcile_directory(
        self,
        raw_dir_path: str | Path,
        *,
        apply_directly: bool | None = None,
    ) -> ReconcileReport:
        """Reconcile a single directory subtree (used for event-loss recovery)."""
        if apply_directly is None:
            apply_directly = self.reconcile_queue is None

        norm = self.validator.normalize_path(raw_dir_path)
        if norm is None:
            return ReconcileReport(scope=f"dir:{raw_dir_path}")

        cycle_id: int | None = None
        if not apply_directly and self.reconcile_queue is not None:
            cycle_id = self.reconcile_queue.begin_cycle(
                selection_version=self.folder_store.get_selection_version(),
                is_full=False,
                dir_path=str(norm),
            )
            if cycle_id is None:
                return ReconcileReport(scope=f"dir:{norm}", deferred=True)

        snapshot_version: int | None = None
        try:
            snapshot_version, selected_roots, _ = (
                self.folder_store.snapshot_effective_selection()
            )
            if cycle_id is not None and self.reconcile_queue is not None:
                self.reconcile_queue.set_cycle_selection_version(
                    cycle_id, snapshot_version
                )

            if self._is_cancelled(cycle_id, snapshot_version):
                report = ReconcileReport(
                    scope=f"dir:{norm}", selection_changed=True, cancelled=True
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
                    )
                else:
                    in_scope = self.validator.is_path_monitored(
                        norm, selected_roots, is_directory=True, must_exist=True
                    )
                    scan_dirs = [norm] if in_scope else []
                    report = self._reconcile_scope(
                        scope=f"dir:{norm}",
                        scan_dirs=scan_dirs,
                        selected_roots=selected_roots,
                        snapshot_version=snapshot_version,
                        cycle_id=cycle_id,
                        doc_filter=lambda doc: self.validator.is_within_directory(
                            doc.path, norm
                        ),
                        apply_directly=apply_directly,
                        run_repair=False,
                        scope_prefixes=[norm],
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
                scan_succeeded=not was_cancelled,
                cancelled=was_cancelled,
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
            )
            if cycle_id is None:
                return ReconcileReport(
                    scope=f"dir_move:{src_dir_path}->{dest_dir_path}",
                    deferred=True,
                )

        snapshot_version: int | None = None
        try:
            snapshot_version, selected_roots, _ = (
                self.folder_store.snapshot_effective_selection()
            )
            if cycle_id is not None and self.reconcile_queue is not None:
                self.reconcile_queue.set_cycle_selection_version(
                    cycle_id, snapshot_version
                )

            scan_dirs: list[Path] = []
            scope_prefixes: list[Path] = []
            if dest_norm is not None:
                scope_prefixes.append(dest_norm)
                if self.validator.is_path_monitored(
                    dest_norm, selected_roots, is_directory=True, must_exist=True
                ):
                    scan_dirs.append(dest_norm)
            if src_norm is not None:
                scope_prefixes.append(src_norm)
                if self.validator.is_path_monitored(
                    src_norm, selected_roots, is_directory=True, must_exist=True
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

            def _match_subpath_fallback(
                missing_docs: dict[str, IndexedDocument],
                new_files: dict[str, tuple[Path, FileIdentity]],
            ) -> list[tuple[IndexedDocument, Path, FileIdentity]]:
                if src_norm is None or dest_norm is None:
                    return []
                by_rel: dict[str, tuple[str, Path, FileIdentity]] = {}
                for new_key, (new_path, identity) in new_files.items():
                    if self.validator.is_within_directory(new_path, dest_norm):
                        rel_sub = os.path.normcase(
                            os.path.relpath(str(new_path), str(dest_norm))
                        )
                        by_rel[rel_sub] = (new_key, new_path, identity)

                matched: list[tuple[IndexedDocument, Path, FileIdentity]] = []
                for miss_key in list(missing_docs.keys()):
                    doc = missing_docs[miss_key]
                    if not self.validator.is_within_directory(doc.path, src_norm):
                        continue
                    rel_sub = os.path.normcase(
                        os.path.relpath(doc.path, str(src_norm))
                    )
                    candidate = by_rel.get(rel_sub)
                    if candidate is None:
                        continue
                    new_key, new_path, identity = candidate
                    if new_key not in new_files:
                        continue
                    if self._metadata_matches(doc, identity):
                        matched.append((doc, new_path, identity))
                        del missing_docs[miss_key]
                        del new_files[new_key]
                return matched

            if self._is_cancelled(cycle_id, snapshot_version):
                report = ReconcileReport(
                    scope=f"dir_move:{src_dir_path}->{dest_dir_path}",
                    selection_changed=True,
                    cancelled=True,
                )
            else:
                report = self._reconcile_scope(
                    scope=f"dir_move:{src_dir_path}->{dest_dir_path}",
                    scan_dirs=scan_dirs,
                    selected_roots=selected_roots,
                    snapshot_version=snapshot_version,
                    cycle_id=cycle_id,
                    doc_filter=_in_either,
                    apply_directly=apply_directly,
                    run_repair=False,
                    scope_prefixes=scope_prefixes,
                    extra_rename_matcher=_match_subpath_fallback,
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
                scan_succeeded=not was_cancelled,
                cancelled=was_cancelled,
            )
        return report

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
