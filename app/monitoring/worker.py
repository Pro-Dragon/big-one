from __future__ import annotations

import logging
import threading
from typing import Callable

from app.config import (
    MONITOR_FILE_RETRY_ATTEMPTS,
    MONITOR_FILE_RETRY_DELAY_SECONDS,
)
from app.core.index_manager import FileLockedError, IndexManager
from app.monitoring.event_queue import CoalescingEventQueue
from app.monitoring.events import EventType, MonitorEvent
from app.monitoring.folder_store import FolderStore
from app.monitoring.reconcile_queue import ReconciliationQueue
from app.monitoring.reconciler import Reconciler

logger = logging.getLogger(__name__)


class IndexingWorker:
    """Background worker prioritizing ``ReconciliationQueue`` over ``CoalescingEventQueue``.

    While a reconciliation cycle is active, processes reconciliation operations
    exclusively (letting Watchdog continue accumulating live events into its
    separate queue). Resumes Watchdog queue processing only once every
    reconciliation operation has succeeded or been recorded in ``failed_files``.
    """

    def __init__(
        self,
        index_manager: IndexManager,
        folder_store: FolderStore,
        reconcile_queue: ReconciliationQueue,
        watchdog_queue: CoalescingEventQueue,
        reconciler: Reconciler | None = None,
        retry_attempts: int = MONITOR_FILE_RETRY_ATTEMPTS,
        retry_delay: float = MONITOR_FILE_RETRY_DELAY_SECONDS,
        on_rescan_requested: Callable[[], None] | None = None,
    ):
        self.index_manager = index_manager
        self.folder_store = folder_store
        self.reconcile_queue = reconcile_queue
        self.watchdog_queue = watchdog_queue
        self.reconciler = reconciler
        self.retry_attempts = max(0, int(retry_attempts))
        self.retry_delay = max(0.0, float(retry_delay))
        self.on_rescan_requested = on_rescan_requested

        self._wake = threading.Event()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._processed_count = 0

        self.reconcile_queue.set_notify_callback(self._wake.set)
        self.watchdog_queue.set_notify_callback(self._wake.set)
        self.folder_store.register_selection_listener(
            self.reconcile_queue.cancel_for_selection_change
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="BigOneIndexingWorker",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self._wake.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._thread is not None and self._thread.is_alive())

    @property
    def processed_count(self) -> int:
        with self._lock:
            return self._processed_count

    # ------------------------------------------------------------------
    # Processing loop & single-step execution
    # ------------------------------------------------------------------

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                did_work = self.process_next()
            except Exception as exc:
                logger.exception("Unexpected error in indexing worker loop: %s", exc)
                did_work = False
            if did_work:
                continue

            self._wake.clear()
            # Re-check after clearing wake to avoid missed signal race.
            if self._stop_event.is_set():
                break
            if self.reconcile_queue.has_pending_completion():
                continue
            if self.reconcile_queue.is_active():
                delay = self.reconcile_queue.next_ready_delay()
                if delay is not None and delay <= 0:
                    continue
                wait_for = 0.05 if delay is None else min(delay, 0.25)
                if wait_for > 0:
                    self._wake.wait(timeout=wait_for)
            else:
                if (
                    self.reconcile_queue.is_active()
                    or self.watchdog_queue.pending_count() > 0
                ):
                    delay = self.watchdog_queue.next_ready_delay()
                    if delay is not None and delay <= 0:
                        continue
                    wait_for = 0.25 if delay is None else min(delay, 0.5)
                    self._wake.wait(timeout=wait_for)
                else:
                    self._wake.wait(timeout=0.5)

    def _check_reconcile_completion(self) -> None:
        (
            completed,
            is_full,
            scan_succeeded,
            was_cancelled,
            snap_ver,
            follow_up_full,
            next_dir,
        ) = self.reconcile_queue.consume_completion()
        if not completed:
            return

        selection_changed = self.folder_store.get_selection_version() != snap_ver
        if (
            is_full
            and scan_succeeded
            and not was_cancelled
            and not selection_changed
            and not follow_up_full
            and self.reconciler is not None
        ):
            self.reconciler.mark_reconciled()

        try:
            if follow_up_full or was_cancelled or (scan_succeeded and selection_changed):
                if self.on_rescan_requested is not None:
                    self.on_rescan_requested()
                elif self.reconciler is not None:
                    self.reconciler.reconcile_all(apply_directly=False)
            elif scan_succeeded and next_dir is not None and self.reconciler is not None:
                self.reconciler.reconcile_directory(next_dir, apply_directly=False)
        except Exception as exc:
            logger.exception(
                "Follow-up reconciliation failed (worker staying alive): %s", exc
            )

    def process_next(self) -> bool:
        """Process one ready event, strictly prioritizing ``reconcile_queue``."""
        if self.reconcile_queue.is_active():
            event = self.reconcile_queue.pop_ready()
            if event is None:
                self._check_reconcile_completion()
                return False
            self._handle_queue_event(
                event,
                queue=self.reconcile_queue,
                from_reconcile=True,
            )
            self._check_reconcile_completion()
            return True

        self._check_reconcile_completion()
        if self.reconcile_queue.is_active():
            return True

        event = self.reconcile_queue.try_acquire_watchdog_event(self.watchdog_queue)
        if event is None:
            return False

        try:
            self._handle_queue_event(
                event,
                queue=self.watchdog_queue,
                from_reconcile=False,
            )
        finally:
            self.reconcile_queue.release_watchdog_slot()
        return True

    def _failure_path_for(self, event: MonitorEvent) -> str:
        return event.dest_path or event.path

    def _handle_queue_event(
        self,
        event: MonitorEvent,
        *,
        queue: ReconciliationQueue | CoalescingEventQueue,
        from_reconcile: bool,
    ) -> None:
        try:
            self._execute_event(event, from_reconcile=from_reconcile)
            with self._lock:
                self._processed_count += 1
        except (FileLockedError, PermissionError, OSError) as exc:
            target = self._failure_path_for(event)
            if self._stop_event.is_set() or queue.is_closed():
                logger.info(
                    "Shutdown interrupted retry for %s; leaving for next startup.",
                    target,
                )
                return
            if from_reconcile and self.reconcile_queue.is_event_cancelled(event):
                logger.info(
                    "Reconciliation cancelled during retryable error for %s.",
                    target,
                )
                return
            if event.event_type == EventType.FILE_DELETED and event.reason == "access_denied":
                self.folder_store.remove_failed_file(target)
                logger.warning("Cleanup warning during access-denied delete for %s: %s", target, exc)
                return
            retried = queue.requeue_retry(
                event,
                delay_seconds=self.retry_delay,
                max_retries=self.retry_attempts,
            )
            if not retried:
                if self._stop_event.is_set() or queue.is_closed():
                    logger.info(
                        "Shutdown interrupted failure recording for %s.",
                        target,
                    )
                    return
                if from_reconcile and self.reconcile_queue.is_event_cancelled(event):
                    return
                self.folder_store.add_failed_file(target)
                logger.warning(
                    "Persistent failure after retries for %s (%s): %s",
                    target,
                    event.event_type.value,
                    exc,
                )
        except Exception as exc:
            target = self._failure_path_for(event)
            if self._stop_event.is_set() or queue.is_closed():
                logger.info("Shutdown interrupted processing for %s.", target)
                return
            if from_reconcile and self.reconcile_queue.is_event_cancelled(event):
                logger.info("Reconciliation cancelled during processing of %s.", target)
                return
            if event.event_type == EventType.FILE_DELETED and event.reason == "access_denied":
                self.folder_store.remove_failed_file(target)
                logger.warning("Cleanup error during access-denied delete for %s: %s", target, exc)
                return
            self.folder_store.add_failed_file(target)
            logger.exception(
                "Worker error processing %s (%s): %s",
                target,
                event.event_type.value,
                exc,
            )
        finally:
            queue.mark_done(event)

    def _execute_event(
        self,
        event: MonitorEvent,
        *,
        from_reconcile: bool,
    ) -> None:
        etype = event.event_type

        if etype in (EventType.FILE_CREATED, EventType.FILE_MODIFIED):
            try:
                self.index_manager.index_file(event.path)
                self.folder_store.remove_failed_file(event.path)
            except FileNotFoundError:
                self.index_manager.delete_file(event.path, only_if_missing=True)
                self.folder_store.remove_failed_file(event.path)
            return

        if etype == EventType.FILE_DELETED:
            if (
                from_reconcile
                and event.reason != "access_denied"
                and self.folder_store.validator.is_path_monitored(
                    event.path,
                    self.folder_store.get_effective_folders(),
                    is_directory=False,
                    must_exist=True,
                )
            ):
                return
            self.index_manager.delete_file(event.path)
            self.folder_store.remove_failed_file(event.path)
            return

        if etype == EventType.FILE_MOVED:
            if not event.dest_path:
                return
            try:
                self.index_manager.rename_or_move(
                    event.path, event.dest_path, is_dest_monitored=True
                )
                self.folder_store.remove_failed_file(event.path)
                self.folder_store.remove_failed_file(event.dest_path)
            except FileNotFoundError:
                self.index_manager.delete_file(event.path, only_if_missing=True)
                self.folder_store.remove_failed_file(event.path)
                self.folder_store.remove_failed_file(event.dest_path)
            return

        if etype == EventType.DIR_DELETED:
            self.index_manager.delete_directory_prefix(event.path)
            self.folder_store.remove_failed_files_prefix(event.path)
            return

        if etype in (EventType.DIR_CREATED, EventType.RECONCILE_DIR):
            if self.reconciler is not None:
                self.reconciler.reconcile_directory(event.path, apply_directly=True)
            return

        if etype == EventType.DIR_MOVED:
            if self.reconciler is not None and event.dest_path:
                self.reconciler.reconcile_directory_move(
                    event.path, event.dest_path, apply_directly=True
                )
            return

        if etype == EventType.RECONCILE_FULL:
            if self.reconciler is not None:
                self.reconciler.reconcile_all(apply_directly=True)
