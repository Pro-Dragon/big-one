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
from app.monitoring.folder_store import (
    FolderStore,
    RECOVERY_REQUIRED,
    RECOVERY_TEMP_UNAVAILABLE,
    RECOVERY_UNCONFIGURED,
)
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
        on_root_error: Callable[[str, str], None] | None = None,
    ):
        self.folder_store = folder_store
        self.event_sink = event_sink
        self.validator = (
            validator if validator is not None else folder_store.validator
        )
        self._observer_factory = observer_factory
        self._on_root_error = on_root_error

        self._lock = threading.RLock()
        self._observer: BaseObserver | None = None
        self._watched_paths: list[Path] = []
        self._selected_root: Path | None = None
        self._current_generation: int = 0

        self.handler = BigOneEventHandler(
            event_sink=self.event_sink,
            validator=self.validator,
            selected_roots=self._get_cached_root,
            root_generation=self._get_cached_generation,
            on_root_error=self._handle_handler_error,
        )

    def _get_cached_root(self) -> Path | None:
        with self._lock:
            return self._selected_root

    def _get_cached_generation(self) -> int:
        with self._lock:
            return self._current_generation

    def _handle_handler_error(self, watch_path: str, reason: str) -> None:
        if self._on_root_error is not None:
            self._on_root_error(watch_path, reason)

    def _create_observer(self) -> BaseObserver:
        if self._observer_factory is not None:
            return self._observer_factory(self.handler.on_error)
        if os.name == "nt" and WindowsApiEmitter is not None:
            emitter_cls = _make_safe_emitter_class(self.handler.on_error)
            return BaseObserver(emitter_class=emitter_cls)
        return Observer()

    def start(self) -> None:
        """Start recursive ``watchdog`` watch on the configured parent folder if healthy."""
        with self._lock:
            if self._observer is not None and self._observer.is_alive():
                return

            recovery_state = self.folder_store.get_recovery_state()
            if recovery_state in (
                RECOVERY_UNCONFIGURED,
                RECOVERY_TEMP_UNAVAILABLE,
                RECOVERY_REQUIRED,
            ):
                self._watched_paths = []
                self._selected_root = None
                logger.info(
                    "Watcher staying idle in root state %s.", recovery_state
                )
                return

            selected_root = self.folder_store.get_root()
            if selected_root is None:
                self._watched_paths = []
                self._selected_root = None
                logger.info("No selected parent folder configured; watcher idle.")
                return

            expected_vol = self.folder_store.get_root_volume_id()
            health = self.validator.classify_root_health(
                selected_root, expected_volume_id=expected_vol
            )
            if health.status != "healthy" or health.resolved_path is None:
                self._watched_paths = []
                self._selected_root = None
                logger.warning(
                    "Skipping invalid/unavailable watch root %s (%s: %s)",
                    selected_root,
                    health.status,
                    health.reason,
                )
                if self._on_root_error is not None:
                    self._on_root_error(
                        str(selected_root), health.reason or health.status
                    )
                return

            observer = self._create_observer()
            scheduled: list[Path] = []
            try:
                observer.schedule(
                    self.handler,
                    str(health.resolved_path),
                    recursive=True,
                )
                scheduled.append(health.resolved_path)
            except OSError as exc:
                logger.warning(
                    "Failed to schedule watch for %s: %s",
                    health.resolved_path,
                    exc,
                )
                if self._on_root_error is not None:
                    self._on_root_error(
                        str(health.resolved_path),
                        f"{type(exc).__name__}: {exc}",
                    )
                return

            self._current_generation = self.folder_store.get_root_generation()
            self._selected_root = health.resolved_path
            observer.start()
            self._observer = observer
            self._watched_paths = scheduled
            logger.info(
                "WatchdogWatcher started on root: %s (gen=%s)",
                scheduled[0],
                self._current_generation,
            )

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the underlying ``watchdog`` observer and wait for clean exit."""
        with self._lock:
            observer = self._observer
            self._observer = None
            self._watched_paths = []
            self._selected_root = None

        if observer is not None:
            observer.stop()
            observer.join(timeout=timeout)
            logger.info("WatchdogWatcher stopped.")

    def refresh_watches(self) -> None:
        """Reload root state and generation, restarting watch only when needed."""
        recovery_state = self.folder_store.get_recovery_state()
        if recovery_state in (
            RECOVERY_UNCONFIGURED,
            RECOVERY_TEMP_UNAVAILABLE,
            RECOVERY_REQUIRED,
        ):
            self.stop()
            return

        new_root = self.folder_store.get_root()
        new_gen = self.folder_store.get_root_generation()
        new_roots = [new_root] if new_root is not None else []
        with self._lock:
            current_keys = [
                os.path.normcase(str(p)) for p in self._watched_paths
            ]
            new_keys = [os.path.normcase(str(p)) for p in new_roots]
            if (
                current_keys == new_keys
                and self._current_generation == new_gen
                and (
                    (not new_keys and self._observer is None)
                    or (
                        bool(new_keys)
                        and self._observer is not None
                        and self._observer.is_alive()
                    )
                )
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

