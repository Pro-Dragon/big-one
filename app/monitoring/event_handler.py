from __future__ import annotations

import logging
import os
from pathlib import Path
import threading
from typing import Callable, Iterable

from watchdog.events import FileSystemEvent, FileSystemEventHandler

from app.monitoring.events import EventSink, EventType, MonitorEvent
from app.monitoring.path_validator import PathValidator

logger = logging.getLogger(__name__)


class BigOneEventHandler(FileSystemEventHandler):
    """Translates raw ``watchdog`` events into validated ``MonitorEvent`` items.

    Never performs text extraction, chunking, embedding, BM25, or LanceDB writes
    directly. All path safety, boundary, extension, and reparse-point checks
    are delegated to ``PathValidator`` before enqueueing into ``EventSink``.
    """

    def __init__(
        self,
        event_sink: EventSink,
        validator: PathValidator,
        selected_roots: str | Path | Iterable[str | Path] | None | Callable[[], object] = None,
        known_dirs: Iterable[str] | None = None,
        root_generation: int | Callable[[], int | None] | None = None,
        on_root_error: Callable[[str, str], None] | None = None,
    ):
        super().__init__()
        self.event_sink = event_sink
        self.validator = validator
        self._selected_roots = selected_roots
        self._root_generation = root_generation
        self._on_root_error = on_root_error
        self._dirs_lock = threading.Lock()
        self._known_dirs: set[str] = {
            self._dir_key(d) for d in (known_dirs or ())
        }

    def _get_generation(self) -> int | None:
        if callable(self._root_generation):
            return self._root_generation()
        return self._root_generation

    def _dir_key(self, path: str | Path) -> str:
        return self.validator.path_key(path)

    def _get_roots(self) -> list[str | Path]:
        selected = (
            self._selected_roots()
            if callable(self._selected_roots)
            else self._selected_roots
        )
        if selected is None:
            return []
        if isinstance(selected, (str, Path)):
            return [selected]
        return list(selected)

    def _canonical_str(self, raw_path: str) -> str | None:
        normalized = self.validator.normalize_path(raw_path)
        if normalized is None:
            return None
        if normalized.exists():
            normalized = self.validator.canonicalize_existing_case(normalized)
        return str(normalized)

    def _track_dir(self, path: str) -> None:
        with self._dirs_lock:
            self._known_dirs.add(self._dir_key(path))

    def _untrack_dir(self, path: str) -> None:
        key = self._dir_key(path)
        with self._dirs_lock:
            self._known_dirs.discard(key)

    def _is_known_dir(self, path: str) -> bool:
        key = self._dir_key(path)
        with self._dirs_lock:
            return key in self._known_dirs

    def seed_known_dirs(self, dirs: Iterable[str | Path]) -> None:
        with self._dirs_lock:
            for d in dirs:
                self._known_dirs.add(self._dir_key(d))

    # ------------------------------------------------------------------
    # Watchdog callbacks
    # ------------------------------------------------------------------

    def on_created(self, event: FileSystemEvent) -> None:
        try:
            roots = self._get_roots()
            if not roots:
                return
            if not self.validator.is_path_monitored(
                event.src_path,
                roots,
                is_directory=event.is_directory,
                must_exist=True,
            ):
                return

            path_str = self._canonical_str(event.src_path)
            if path_str is None:
                return

            if event.is_directory:
                self._track_dir(path_str)
                self.event_sink.enqueue(
                    MonitorEvent(
                        event_type=EventType.DIR_CREATED,
                        path=path_str,
                        is_directory=True,
                        root_generation=self._get_generation(),
                    )
                )
            else:
                self.event_sink.enqueue(
                    MonitorEvent(
                        event_type=EventType.FILE_CREATED,
                        path=path_str,
                        is_directory=False,
                        root_generation=self._get_generation(),
                    )
                )
        except Exception:
            logger.exception("Error handling created event: %s", event.src_path)

    def on_modified(self, event: FileSystemEvent) -> None:
        try:
            # Directory modification timestamps churn on child operations; ignore them.
            if event.is_directory:
                return

            roots = self._get_roots()
            if not roots:
                return
            if not self.validator.is_path_monitored(
                event.src_path,
                roots,
                is_directory=False,
                must_exist=True,
            ):
                return

            path_str = self._canonical_str(event.src_path)
            if path_str is None:
                return

            self.event_sink.enqueue(
                MonitorEvent(
                    event_type=EventType.FILE_MODIFIED,
                    path=path_str,
                    is_directory=False,
                    root_generation=self._get_generation(),
                )
            )
        except Exception:
            logger.exception("Error handling modified event: %s", event.src_path)

    def on_deleted(self, event: FileSystemEvent) -> None:
        try:
            roots = self._get_roots()
            if not roots:
                return

            norm = self.validator.normalize_path(event.src_path)
            if norm is None:
                return
            path_str = str(norm)

            if event.is_directory:
                if not self.validator.is_path_monitored(
                    norm, roots, is_directory=True, must_exist=False
                ):
                    return
                self._untrack_dir(path_str)
                self.event_sink.enqueue(
                    MonitorEvent(
                        event_type=EventType.DIR_DELETED,
                        path=path_str,
                        is_directory=True,
                        root_generation=self._get_generation(),
                    )
                )
                return

            # On Windows, ReadDirectoryChangesW emits FileDeletedEvent even for deleted
            # subdirectories (since the path no longer exists for os.path.isdir).
            if self.validator.is_supported_file(norm):
                if not self.validator.is_path_monitored(
                    norm, roots, is_directory=False, must_exist=False
                ):
                    return
                self.event_sink.enqueue(
                    MonitorEvent(
                        event_type=EventType.FILE_DELETED,
                        path=path_str,
                        is_directory=False,
                        root_generation=self._get_generation(),
                    )
                )
            elif norm.suffix == "" or self._is_known_dir(path_str):
                if not self.validator.is_path_monitored(
                    norm, roots, is_directory=True, must_exist=False
                ):
                    return
                self._untrack_dir(path_str)
                self.event_sink.enqueue(
                    MonitorEvent(
                        event_type=EventType.DIR_DELETED,
                        path=path_str,
                        is_directory=True,
                        root_generation=self._get_generation(),
                    )
                )
        except Exception:
            logger.exception("Error handling deleted event: %s", event.src_path)

    def on_moved(self, event: FileSystemEvent) -> None:
        try:
            roots = self._get_roots()
            if not roots:
                return

            dest_raw = getattr(event, "dest_path", None)
            if not dest_raw:
                return

            if event.is_directory:
                src_ok = self.validator.is_path_monitored(
                    event.src_path, roots, is_directory=True, must_exist=False
                )
                dest_ok = self.validator.is_path_monitored(
                    dest_raw, roots, is_directory=True, must_exist=True
                )

                src_norm = self.validator.normalize_path(event.src_path)
                dest_str = self._canonical_str(dest_raw) if dest_ok else None

                if src_ok and dest_ok and src_norm is not None and dest_str is not None:
                    self._untrack_dir(str(src_norm))
                    self._track_dir(dest_str)
                    self.event_sink.enqueue(
                        MonitorEvent(
                            event_type=EventType.DIR_MOVED,
                            path=str(src_norm),
                            dest_path=dest_str,
                            is_directory=True,
                            root_generation=self._get_generation(),
                        )
                    )
                elif src_ok and not dest_ok and src_norm is not None:
                    self._untrack_dir(str(src_norm))
                    self.event_sink.enqueue(
                        MonitorEvent(
                            event_type=EventType.DIR_DELETED,
                            path=str(src_norm),
                            is_directory=True,
                            root_generation=self._get_generation(),
                        )
                    )
                elif not src_ok and dest_ok and dest_str is not None:
                    self._track_dir(dest_str)
                    self.event_sink.enqueue(
                        MonitorEvent(
                            event_type=EventType.RECONCILE_DIR,
                            path=dest_str,
                            is_directory=True,
                            reason="directory_moved_into_scope",
                            root_generation=self._get_generation(),
                        )
                    )
                return

            # File move / rename across or within monitored boundaries.
            src_ok = self.validator.is_path_monitored(
                event.src_path, roots, is_directory=False, must_exist=False
            )
            dest_ok = self.validator.is_path_monitored(
                dest_raw, roots, is_directory=False, must_exist=True
            )

            src_norm = self.validator.normalize_path(event.src_path)
            dest_str = self._canonical_str(dest_raw) if dest_ok else None

            if src_ok and dest_ok and src_norm is not None and dest_str is not None:
                self.event_sink.enqueue(
                    MonitorEvent(
                        event_type=EventType.FILE_MOVED,
                        path=str(src_norm),
                        dest_path=dest_str,
                        is_directory=False,
                        root_generation=self._get_generation(),
                    )
                )
            elif src_ok and not dest_ok and src_norm is not None:
                self.event_sink.enqueue(
                    MonitorEvent(
                        event_type=EventType.FILE_DELETED,
                        path=str(src_norm),
                        is_directory=False,
                        root_generation=self._get_generation(),
                    )
                )
            elif not src_ok and dest_ok and dest_str is not None:
                self.event_sink.enqueue(
                    MonitorEvent(
                        event_type=EventType.FILE_CREATED,
                        path=dest_str,
                        is_directory=False,
                        root_generation=self._get_generation(),
                    )
                )
        except Exception:
            logger.exception(
                "Error handling moved event: %s -> %s",
                event.src_path,
                getattr(event, "dest_path", None),
            )

    def on_error(self, watch_path: str, reason: str) -> None:
        """Flag a watched root for health check or reconciliation after read error/overflow."""
        try:
            if self._on_root_error is not None:
                self._on_root_error(watch_path, reason)

            roots = self._get_roots()
            if not roots:
                return
            norm = self.validator.normalize_path(watch_path)
            if norm is None:
                self.event_sink.enqueue(
                    MonitorEvent(
                        event_type=EventType.RECONCILE_FULL,
                        path=str(self.validator.root_dir),
                        is_directory=True,
                        reason=reason,
                        root_generation=self._get_generation(),
                    )
                )
                return

            if self.validator.is_path_monitored(
                norm, roots, is_directory=True, must_exist=False
            ):
                self.event_sink.enqueue(
                    MonitorEvent(
                        event_type=EventType.RECONCILE_DIR,
                        path=str(norm),
                        is_directory=True,
                        reason=reason,
                        root_generation=self._get_generation(),
                    )
                )
        except Exception:
            logger.exception("Error handling watcher error for %s", watch_path)

