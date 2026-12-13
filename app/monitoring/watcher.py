from __future__ import annotations

import logging
import os
from pathlib import Path
import threading
import time
from typing import Callable

from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from app.monitoring.event_handler import BigOneEventHandler
from app.monitoring.events import EventSink
from app.monitoring.folder_store import FolderStore
from app.monitoring.path_validator import PathValidator

if os.name == "nt":
    from watchdog.observers.read_directory_changes import WindowsApiEmitter
else:
    WindowsApiEmitter = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


def _make_safe_emitter_class(
    on_error: Callable[[str, str], None],
):
    """Create a ``WindowsApiEmitter`` subclass that recovers from overflow/errors."""
    assert WindowsApiEmitter is not None

    class _SafeWindowsApiEmitter(WindowsApiEmitter):
        def _read_events(self):
            try:
                events = super()._read_events()
            except Exception as exc:
                logger.warning(
                    "Watchdog ReadDirectoryChangesW failed for %s: %s",
                    self.watch.path,
                    exc,
                )
                if self.should_keep_running():
                    on_error(self.watch.path, f"{type(exc).__name__}: {exc}")
                    time.sleep(0.5)
                return []

            if not events and self.should_keep_running() and self._whandle:
                logger.warning(
                    "Watchdog buffer overflow or empty read on %s; flagging reconciliation.",
                    self.watch.path,
                )
                on_error(self.watch.path, "buffer_overflow")
            return events

    return _SafeWindowsApiEmitter


class WatchdogWatcher:
    """User-mode ``watchdog`` ``EventProvider`` monitoring selected roots."""

    def __init__(
        self,
        folder_store: FolderStore,
        event_sink: EventSink,
        validator: PathValidator | None = None,
        observer_factory: Callable[[Callable[[str, str], None]], BaseObserver]
        | None = None,
    ):
        self.folder_store = folder_store
        self.event_sink = event_sink
        self.validator = (
            validator if validator is not None else folder_store.validator
        )
        self._observer_factory = observer_factory

        self._lock = threading.Lock()
        self._observer: BaseObserver | None = None
        self._watched_paths: list[Path] = []
        self._effective_roots: list[str] = []

        self.handler = BigOneEventHandler(
            event_sink=self.event_sink,
            validator=self.validator,
            selected_roots=self._get_cached_roots,
        )

    def _get_cached_roots(self) -> list[str]:
        with self._lock:
            return list(self._effective_roots)

    def _create_observer(self) -> BaseObserver:
        if self._observer_factory is not None:
            return self._observer_factory(self.handler.on_error)
        if os.name == "nt" and WindowsApiEmitter is not None:
            emitter_cls = _make_safe_emitter_class(self.handler.on_error)
            return BaseObserver(emitter_class=emitter_cls)
        return Observer()

    def start(self) -> None:
        """Start recursive ``watchdog`` watches on effective selected folders."""
        with self._lock:
            if self._observer is not None and self._observer.is_alive():
                return

            roots = self.folder_store.get_effective_paths()
            if not roots:
                self._watched_paths = []
                self._effective_roots = []
                logger.info("No selected folders configured; watcher idle.")
                return

            self._effective_roots = self.folder_store.get_effective_folders()
            observer = self._create_observer()
            scheduled: list[Path] = []

            for root_path in roots:
                check = self.validator.validate_folder_selection(root_path)
                if not check.valid or check.resolved_path is None:
                    logger.warning(
                        "Skipping invalid/inaccessible watch root %s (%s)",
                        root_path,
                        check.reason,
                    )
                    self.handler.on_error(
                        str(root_path), check.reason or "invalid_root"
                    )
                    continue

                try:
                    observer.schedule(
                        self.handler,
                        str(check.resolved_path),
                        recursive=True,
                    )
                    scheduled.append(check.resolved_path)
                except OSError as exc:
                    logger.warning(
                        "Failed to schedule watch for %s: %s",
                        check.resolved_path,
                        exc,
                    )
                    self.handler.on_error(
                        str(check.resolved_path),
                        f"{type(exc).__name__}: {exc}",
                    )

            if not scheduled:
                return

            observer.start()
            self._observer = observer
            self._watched_paths = scheduled
            logger.info(
                "WatchdogWatcher started on %d root(s): %s",
                len(scheduled),
                [str(p) for p in scheduled],
            )

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the underlying ``watchdog`` observer and wait for clean exit."""
        with self._lock:
            observer = self._observer
            self._observer = None
            self._watched_paths = []
            self._effective_roots = []

        if observer is not None:
            observer.stop()
            observer.join(timeout=timeout)
            logger.info("WatchdogWatcher stopped.")

    def refresh_watches(self) -> None:
        """Reload selected folders and restart watches if effective roots changed."""
        new_roots = self.folder_store.get_effective_paths()
        with self._lock:
            current_keys = [
                os.path.normcase(str(p)) for p in self._watched_paths
            ]
            new_keys = [os.path.normcase(str(p)) for p in new_roots]
            if (
                current_keys == new_keys
                and self._observer is not None
                and self._observer.is_alive()
            ):
                return

        self.stop()
        self.start()

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._observer is not None and self._observer.is_alive())

    def watched_paths(self) -> list[Path]:
        with self._lock:
            return list(self._watched_paths)

