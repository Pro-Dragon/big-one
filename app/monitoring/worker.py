from __future__ import annotations

import logging
import sqlite3
import threading
from typing import Callable

from app.config import (
    MONITOR_FILE_RETRY_ATTEMPTS,
    MONITOR_FILE_RETRY_DELAY_SECONDS,
)
from app.core.index_manager import FileLockedError, IndexManager, IndexOperationResult
from app.monitoring.event_queue import (
    ClaimedWork,
    CoalescingEventQueue,
    DesiredState,
)
from app.monitoring.events import EventType, MonitorEvent
from app.monitoring.folder_store import (
    FolderStore,
    RECOVERY_ACTIVE,
    RECOVERY_CLEANING_OBSOLETE,
    RECOVERY_CROSS_VOLUME,
    RECOVERY_REQUIRED,
    RECOVERY_SAME_VOLUME,
    RECOVERY_TEMP_UNAVAILABLE,
)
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
        self._current_file: str | None = None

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

    @property
    def current_file(self) -> str | None:
        with self._lock:
            return self._current_file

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
        rec_state = self.folder_store.get_recovery_state()
        clean_completion = self.reconcile_queue.is_last_completion_clean()

        try:
            if (
                is_full
                and scan_succeeded
                and not was_cancelled
                and not selection_changed
                and not follow_up_full
                and self.reconciler is not None
            ):
                if rec_state in (
                    RECOVERY_SAME_VOLUME,
                    RECOVERY_CROSS_VOLUME,
                    RECOVERY_CLEANING_OBSOLETE,
                ):
                    prot_prefixes, prot_paths = self.reconcile_queue.get_last_protected_scopes()
                    if self.reconciler.finalize_recovery_cleanup(
                        clean_scan=clean_completion,
                        protected_prefixes=prot_prefixes,
                        protected_paths=prot_paths,
                    ):
                        self.reconciler.mark_reconciled()
                        opt_fn = getattr(self.index_manager, "maybe_optimize", None)
                        if callable(opt_fn):
                            opt_fn(force=True)
                else:
                    self.reconciler.mark_reconciled()
                    opt_fn = getattr(self.index_manager, "maybe_optimize", None)
                    if callable(opt_fn):
                        opt_fn(force=True)
        finally:
            self.reconcile_queue.end_completion()

        try:
            rec_state = self.folder_store.get_recovery_state()
            if rec_state in (RECOVERY_REQUIRED, RECOVERY_TEMP_UNAVAILABLE):
                return
            if follow_up_full or was_cancelled or (scan_succeeded and selection_changed):
                if self.on_rescan_requested is not None:
                    self.on_rescan_requested()
                elif self.reconciler is not None:
                    new_baseline = self.watchdog_queue.capture_baseline_seq()
                    self.reconcile_queue.clear_startup_dirty()
                    self.reconciler.reconcile_all(
                        apply_directly=False,
                        baseline_seq=new_baseline,
                    )
                return
            if scan_succeeded and next_dir is not None and self.reconciler is not None:
                self.reconciler.reconcile_directory(next_dir, apply_directly=False)
                return
            # Release startup live-event dispatch gate ONLY when reconciliation fully succeeded
            # with zero pending items, zero dirty/follow-up flags, and ACTIVE recovery state.
            if (
                is_full
                and scan_succeeded
                and not was_cancelled
                and not selection_changed
                and not self.reconcile_queue.has_follow_up()
                and not self.reconcile_queue.is_active()
                and rec_state == RECOVERY_ACTIVE
                and self.watchdog_queue.is_live_dispatch_held()
            ):
                self.reconcile_queue.set_startup_mode(False)
                self.watchdog_queue.set_hold_live_dispatch(False)
            elif (
                is_full
                and not scan_succeeded
                and rec_state == RECOVERY_ACTIVE
                and self.watchdog_queue.is_live_dispatch_held()
                and not self.reconcile_queue.is_active()
                and not self.reconcile_queue.has_follow_up()
            ):
                # Keep the gate held but mark dirty so _periodic_loop retries cleanly.
                self.reconcile_queue.mark_startup_dirty()
        except Exception as exc:
            if (
                self.watchdog_queue.is_live_dispatch_held()
                and not self.reconcile_queue.has_follow_up()
            ):
                self.reconcile_queue.mark_startup_dirty()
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
                claimed=None,
            )
            self._check_reconcile_completion()
            return True

        self._check_reconcile_completion()
        if self.reconcile_queue.is_active():
            return True

        claimed = self.reconcile_queue.try_acquire_watchdog_claimed(self.watchdog_queue)
        if claimed is None:
            return False

        try:
            self._handle_queue_event(
                claimed.event,
                queue=self.watchdog_queue,
                from_reconcile=False,
                claimed=claimed,
            )
            opt_fn = getattr(self.index_manager, "maybe_optimize", None)
            if callable(opt_fn):
                opt_fn(force=False)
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
        claimed: ClaimedWork | None = None,
    ) -> None:
        finished = False
        target_label = self._failure_path_for(event)
        with self._lock:
            self._current_file = target_label
        try:
            op_result = self._execute_event(
                event,
                from_reconcile=from_reconcile,
                claimed=claimed,
            )
            if (
                isinstance(op_result, IndexOperationResult)
                and op_result.status in ("unknown_inaccessible", "stale_modified")
            ):
                if not from_reconcile and claimed is not None:
                    is_uncertain = op_result.status == "unknown_inaccessible"
                    exhausted = self.watchdog_queue.complete_attempt(
                        claimed,
                        succeeded=False,
                        retryable=True,
                        uncertain=is_uncertain,
                        error=op_result.status,
                        retry_delay=self.retry_delay,
                        max_retries=self.retry_attempts,
                    )
                    finished = True
                    if exhausted:
                        target = self._failure_path_for(event)
                        self.folder_store.add_failed_file(target)
                    return
                if from_reconcile:
                    target = self._failure_path_for(event)
                    if self._stop_event.is_set() or queue.is_closed():
                        finished = True
                        return
                    if self.reconcile_queue.is_event_cancelled(event):
                        finished = True
                        return
                    retried = queue.requeue_retry(
                        event,
                        delay_seconds=self.retry_delay,
                        max_retries=self.retry_attempts,
                    )
                    finished = True
                    if not retried:
                        self.reconcile_queue.add_protected_path(target, event=event)
                        self.folder_store.add_failed_file(target)
                        logger.warning(
                            "Persistent %s after retries for reconciliation event %s (%s).",
                            op_result.status,
                            target,
                            event.event_type.value,
                        )
                    return
            with self._lock:
                self._processed_count += 1
        except (FileLockedError, PermissionError, OSError) as exc:
            target = self._failure_path_for(event)
            if self._stop_event.is_set() or queue.is_closed():
                finished = True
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
            if not from_reconcile and claimed is not None:
                exhausted = self.watchdog_queue.complete_attempt(
                    claimed,
                    succeeded=False,
                    retryable=True,
                    uncertain=True,
                    error=f"{type(exc).__name__}: {exc}",
                    retry_delay=self.retry_delay,
                    max_retries=self.retry_attempts,
                )
                finished = True
                if exhausted:
                    self.folder_store.add_failed_file(target)
                    logger.warning(
                        "Persistent failure after retries for %s (%s): %s",
                        target,
                        event.event_type.value,
                        exc,
                    )
                return
            retried = queue.requeue_retry(
                event,
                delay_seconds=self.retry_delay,
                max_retries=self.retry_attempts,
            )
            if not retried:
                if self._stop_event.is_set() or queue.is_closed():
                    finished = True
                    logger.info(
                        "Shutdown interrupted failure recording for %s.",
                        target,
                    )
                    return
                if from_reconcile and self.reconcile_queue.is_event_cancelled(event):
                    return
                if from_reconcile:
                    self.reconcile_queue.add_protected_path(target, event=event)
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
                finished = True
                logger.info("Shutdown interrupted processing for %s.", target)
                return
            if from_reconcile and self.reconcile_queue.is_event_cancelled(event):
                logger.info("Reconciliation cancelled during processing of %s.", target)
                return
            if event.event_type == EventType.FILE_DELETED and event.reason == "access_denied":
                self.folder_store.remove_failed_file(target)
                logger.warning("Cleanup error during access-denied delete for %s: %s", target, exc)
                return
            if not from_reconcile and claimed is not None:
                self.watchdog_queue.complete_attempt(
                    claimed,
                    succeeded=False,
                    retryable=False,
                    uncertain=False,
                    error=f"{type(exc).__name__}: {exc}",
                )
                finished = True
            if from_reconcile:
                if isinstance(exc, sqlite3.Error):
                    self.reconcile_queue.mark_cycle_error(event)
                else:
                    self.reconcile_queue.add_protected_path(target, event=event)
            self.folder_store.add_failed_file(target)
            logger.exception(
                "Worker error processing %s (%s): %s",
                target,
                event.event_type.value,
                exc,
            )
        finally:
            with self._lock:
                self._current_file = None
            if not finished:
                if not from_reconcile and claimed is not None:
                    self.watchdog_queue.complete_attempt(claimed, succeeded=True)
                else:
                    queue.mark_done(event)

    def _execute_event(
        self,
        event: MonitorEvent,
        *,
        from_reconcile: bool,
        claimed: ClaimedWork | None = None,
    ) -> IndexOperationResult | None:
        etype = event.event_type
        active_gen = self.folder_store.get_root_generation()
        rec_state = self.folder_store.get_recovery_state()

        if not from_reconcile:
            if rec_state != RECOVERY_ACTIVE:
                logger.debug("Ignoring Watchdog event in state %s: %s", rec_state, event.path)
                return
            tracked_gen = self.watchdog_queue.get_active_generation()
            if tracked_gen is not None:
                if event.root_generation is None or (
                    event.root_generation != tracked_gen
                    or event.root_generation != active_gen
                ):
                    logger.debug(
                        "Dropping unscoped/stale Watchdog event (event_gen=%s, tracked=%s, active=%s): %s",
                        event.root_generation,
                        tracked_gen,
                        active_gen,
                        event.path,
                    )
                    return
            elif event.root_generation is not None and event.root_generation != active_gen:
                logger.debug(
                    "Dropping stale-generation Watchdog event (event_gen=%s != active_gen=%s): %s",
                    event.root_generation,
                    active_gen,
                    event.path,
                )
                return
            elif active_gen > 1 and event.root_generation is None:
                logger.debug(
                    "Dropping missing-generation Watchdog event post-recovery (active_gen=%s): %s",
                    active_gen,
                    event.path,
                )
                return
            target_gen = active_gen
            recovering = False
            gen_arg: int | None = active_gen
        else:
            if self.reconcile_queue.is_cycle_generation_enforced():
                cycle_gen = self.reconcile_queue.get_cycle_generation()
                if event.root_generation is None or (
                    event.root_generation != cycle_gen
                    or event.root_generation != active_gen
                ):
                    logger.debug(
                        "Dropping unscoped/stale reconcile event (event_gen=%s, cycle=%s, active=%s): %s",
                        event.root_generation,
                        cycle_gen,
                        active_gen,
                        event.path,
                    )
                    return
            elif event.root_generation is not None and event.root_generation != active_gen:
                logger.debug(
                    "Dropping stale reconcile event (event_gen=%s != active_gen=%s): %s",
                    event.root_generation,
                    active_gen,
                    event.path,
                )
                return
            target_gen = event.root_generation if event.root_generation is not None else active_gen
            recovering = rec_state in (RECOVERY_SAME_VOLUME, RECOVERY_CROSS_VOLUME)
            gen_arg = target_gen if event.root_generation is not None or recovering else None

        pub_guard = (
            self.watchdog_queue.make_publication_guard(claimed)
            if (not from_reconcile and claimed is not None and claimed.kind == "file")
            else None
        )
        baseline_seq = event.baseline_seq if from_reconcile else None

        if etype in (EventType.FILE_CREATED, EventType.FILE_MODIFIED):
            if (
                from_reconcile
                and baseline_seq is not None
                and self.watchdog_queue.has_newer_live_event(
                    event.path, baseline_seq, root_generation=gen_arg
                )
            ):
                logger.debug(
                    "Skipping stale reconcile %s superseded by live event: %s",
                    etype.value,
                    event.path,
                )
                return None
            try:
                res = self.index_manager.index_file(
                    event.path,
                    root_generation=gen_arg,
                    publication_guard=pub_guard,
                )
                if res.status in ("indexed", "updated", "unchanged", "skipped_empty", "skipped_unsupported"):
                    self.folder_store.remove_failed_file(event.path)
                return res
            except FileNotFoundError:
                self.index_manager.delete_file(
                    event.path,
                    only_if_missing=True,
                    root_generation=gen_arg,
                    publication_guard=pub_guard,
                )
                self.folder_store.remove_failed_file(event.path)
                return None

        if etype == EventType.FILE_DELETED:
            if (
                from_reconcile
                and baseline_seq is not None
                and self.watchdog_queue.has_newer_live_event(
                    event.path, baseline_seq, root_generation=gen_arg
                )
            ):
                logger.debug(
                    "Skipping stale reconcile FILE_DELETED superseded by live event: %s",
                    event.path,
                )
                return None
            if (
                from_reconcile
                and event.reason != "access_denied"
                and self.folder_store.validator.is_path_monitored(
                    event.path,
                    self.folder_store.get_root(),
                    is_directory=False,
                    must_exist=True,
                )
            ):
                return None
            # For live DELETE, permission errors on lstat mean UNKNOWN -> preserve doc.
            if not from_reconcile and event.reason != "access_denied":
                _snap, status = self.index_manager.stat_metadata_snapshot(event.path)
                if status == "inaccessible":
                    return IndexOperationResult(
                        status="unknown_inaccessible",
                        path=event.path,
                        reason="metadata_inaccessible",
                    )
            res = self.index_manager.delete_file(
                event.path,
                root_generation=gen_arg,
                publication_guard=pub_guard,
            )
            self.folder_store.remove_failed_file(event.path)
            return res

        if etype == EventType.FILE_MOVED:
            if not event.dest_path:
                return None

            # Cross-path reconciliation move resolution: evaluate source A and dest B independently.
            if from_reconcile and baseline_seq is not None:
                a_live, _a_state, _a_seq = self.watchdog_queue.get_live_state_snapshot(
                    event.path, baseline_seq, root_generation=gen_arg
                )
                b_live, b_state, _b_seq = self.watchdog_queue.get_live_state_snapshot(
                    event.dest_path, baseline_seq, root_generation=gen_arg
                )
                if a_live and b_live:
                    logger.debug(
                        "Skipping reconcile FILE_MOVED (both endpoints have live events): %s -> %s",
                        event.path,
                        event.dest_path,
                    )
                    return None
                if a_live and not b_live:
                    # Live event owns A (e.g. unrelated file recreated at A). Still relocate
                    # original doc to B without touching A on disk or A's live ledger entry!
                    if event.src_doc_id is not None:
                        try:
                            res = self.index_manager.rename_doc_by_id(
                                event.src_doc_id,
                                event.dest_path,
                                expected_volume_id=event.src_volume_id,
                                expected_file_id=event.src_file_id,
                                target_root_generation=gen_arg,
                                require_metadata_match=False,
                            )
                            if res.status == "identity_mismatch":
                                res = self.index_manager.index_file(
                                    event.dest_path,
                                    root_generation=gen_arg,
                                )
                            self.folder_store.remove_failed_file(event.dest_path)
                            return res
                        except FileNotFoundError:
                            self.folder_store.remove_failed_file(event.dest_path)
                            return None
                    try:
                        return self.index_manager.index_file(
                            event.dest_path,
                            root_generation=gen_arg,
                        )
                    except FileNotFoundError:
                        return None
                if not a_live and b_live:
                    # Live event owns B. Reuse index ONLY if exact identity + metadata match;
                    # otherwise delete A if definitely missing so live B handles B cleanly.
                    if b_state == DesiredState.PRESENT and event.src_doc_id is not None:
                        try:
                            res = self.index_manager.rename_doc_by_id(
                                event.src_doc_id,
                                event.dest_path,
                                expected_volume_id=event.src_volume_id,
                                expected_file_id=event.src_file_id,
                                target_root_generation=gen_arg,
                                require_metadata_match=True,
                            )
                            if res.status == "renamed":
                                self.folder_store.remove_failed_file(event.path)
                                return res
                        except FileNotFoundError:
                            pass
                    if self.index_manager._is_definitely_missing(event.path):
                        if event.src_doc_id is not None:
                            self.index_manager.delete_documents_by_ids([event.src_doc_id])
                        else:
                            self.index_manager.delete_file(
                                event.path, only_if_missing=True, root_generation=gen_arg
                            )
                        self.folder_store.remove_failed_file(event.path)
                    return None

            try:
                source_gen = (
                    None
                    if (from_reconcile and event.reason == "recovery_same_volume")
                    else gen_arg
                )
                res = self.index_manager.rename_or_move(
                    event.path,
                    event.dest_path,
                    is_dest_monitored=True,
                    source_root_generation=source_gen,
                    target_root_generation=gen_arg,
                    publication_guard=pub_guard,
                )
                if res.status in ("renamed", "indexed", "updated", "unchanged", "deleted", "not_found"):
                    self.folder_store.remove_failed_file(event.path)
                    self.folder_store.remove_failed_file(event.dest_path)
                return res
            except FileNotFoundError:
                self.index_manager.delete_file(
                    event.path,
                    only_if_missing=True,
                    root_generation=gen_arg,
                    publication_guard=pub_guard,
                )
                self.folder_store.remove_failed_file(event.path)
                self.folder_store.remove_failed_file(event.dest_path)
                return None

        if etype == EventType.DIR_DELETED:
            if not from_reconcile and claimed is not None and self.reconciler is not None:
                dir_seq = claimed.claimed_seq
                dir_key = claimed.key
                # If deleting the destination of an unexpanded DIR_MOVED, clean orig_src_dir too.
                if claimed.orig_src_dir:
                    self.reconciler.expand_directory_delete(
                        claimed.orig_src_dir,
                        ledger=self.watchdog_queue,
                        dir_key=dir_key,
                        dir_seq=dir_seq,
                        root_generation=target_gen,
                    )
                self.reconciler.expand_directory_delete(
                    event.path,
                    ledger=self.watchdog_queue,
                    dir_key=dir_key,
                    dir_seq=dir_seq,
                    root_generation=target_gen,
                )
                self.folder_store.remove_failed_files_prefix(event.path)
                return None
            self.index_manager.delete_directory_prefix(
                event.path,
                root_generation=gen_arg,
            )
            self.folder_store.remove_failed_files_prefix(event.path)
            return None

        if etype == EventType.DIR_CREATED:
            if rec_state != RECOVERY_ACTIVE:
                logger.debug(
                    "Ignoring directory created event in state %s: %s",
                    rec_state,
                    event.path,
                )
                return None
            if not from_reconcile and claimed is not None and self.reconciler is not None:
                self.reconciler.expand_directory_create(
                    event.path,
                    ledger=self.watchdog_queue,
                    dir_key=claimed.key,
                    dir_seq=claimed.claimed_seq,
                    root_generation=target_gen,
                )
                return None
            if self.reconciler is not None:
                self.reconciler.reconcile_directory(event.path, apply_directly=True)
            return None

        if etype == EventType.RECONCILE_DIR:
            if rec_state != RECOVERY_ACTIVE:
                logger.debug(
                    "Ignoring directory reconciliation event in state %s: %s",
                    rec_state,
                    event.path,
                )
                return None
            if self.reconciler is not None:
                self.reconciler.reconcile_directory(event.path, apply_directly=True)
            return None

        if etype == EventType.DIR_MOVED:
            if rec_state != RECOVERY_ACTIVE:
                logger.debug(
                    "Ignoring directory move event in state %s: %s -> %s",
                    rec_state,
                    event.path,
                    event.dest_path,
                )
                return None
            if not from_reconcile and claimed is not None and self.reconciler is not None and event.dest_path:
                orig_src = claimed.orig_src_dir or event.path
                self.reconciler.expand_directory_move(
                    orig_src,
                    event.dest_path,
                    ledger=self.watchdog_queue,
                    dir_key=claimed.key,
                    dir_seq=claimed.claimed_seq,
                    root_generation=target_gen,
                )
                return None
            if self.reconciler is not None and event.dest_path:
                self.reconciler.reconcile_directory_move(
                    event.path, event.dest_path, apply_directly=True
                )
            return None

        if etype == EventType.RECONCILE_FULL:
            if self.reconciler is not None:
                self.reconciler.reconcile_all(apply_directly=True)
            return None
        return None
