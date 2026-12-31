from __future__ import annotations

from dataclasses import asdict
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Callable

from app.config import (
    DEFAULT_SEARCH_LIMIT,
    INDEX_ROOT_DIR,
    LANCEDB_DIR,
    MONITOR_DEBOUNCE_SECONDS,
    MONITOR_FILE_RETRY_ATTEMPTS,
    MONITOR_FILE_RETRY_DELAY_SECONDS,
    MONITOR_FILE_STABILITY_WAIT_SECONDS,
    RECONCILIATION_INTERVAL_SECONDS,
    SEARCH_DB_PATH,
)
from app.core.index_manager import IndexManager
from app.core.search_policy import (
    RECOVERY_SEARCH_DISABLED_STATES,
    SearchUnavailableError,
    get_search_gate,
    resolve_search_eligibility,
)
from app.monitoring.event_queue import CoalescingEventQueue
from app.monitoring.folder_store import (
    FolderStore,
    RECOVERY_ACTIVE,
    RECOVERY_CLEANING_OBSOLETE,
    RECOVERY_CROSS_VOLUME,
    RECOVERY_REQUIRED,
    RECOVERY_SAME_VOLUME,
    RECOVERY_TEMP_UNAVAILABLE,
    RECOVERY_UNCONFIGURED,
    RecoveryTransitionResult,
)
from app.monitoring.path_validator import FolderValidationResult, PathValidator
from app.monitoring.process_lock import ProcessOwnershipLock, is_process_lock_held
from app.monitoring.reconcile_queue import ReconciliationQueue
from app.monitoring.reconciler import ReconcileReport, Reconciler
from app.monitoring.watcher import WatchdogWatcher
from app.monitoring.worker import IndexingWorker
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch

logger = logging.getLogger(__name__)


class _NullProfiler:
    """No-op profiler used by isolated SearchEngine queries."""

    def checkpoint(self, _label: str) -> None:
        return None


class MonitorManager:
    """User-mode coordinator for V1 filesystem monitoring and search synchronization.

    Composes ``PathValidator``, ``FolderStore``, ``CoalescingEventQueue``,
    ``ReconciliationQueue``, ``Reconciler``, ``IndexingWorker``,
    ``WatchdogWatcher``, and ``IndexManager`` under a single start/stop lifecycle
    without requiring administrator privileges or Windows Services.
    """

    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        lance_dir: str | Path | None = None,
        root_dir: str | Path | None = None,
        debounce_seconds: float = MONITOR_DEBOUNCE_SECONDS,
        reconciliation_interval: float = RECONCILIATION_INTERVAL_SECONDS,
        periodic_poll_seconds: float = 60.0,
        recovery_retry_interval: float = 300.0,
        stability_wait: float = MONITOR_FILE_STABILITY_WAIT_SECONDS,
        retry_attempts: int = MONITOR_FILE_RETRY_ATTEMPTS,
        retry_delay: float = MONITOR_FILE_RETRY_DELAY_SECONDS,
        encoder=None,
        observer_factory=None,
        clock: Callable[[], float] = time.time,
        acquire_process_lock: bool = True,
    ):
        self.db_path = Path(db_path) if db_path is not None else SEARCH_DB_PATH
        self.lance_dir = Path(lance_dir) if lance_dir is not None else LANCEDB_DIR
        self.root_dir = Path(root_dir) if root_dir is not None else INDEX_ROOT_DIR
        self.reconciliation_interval = max(1.0, float(reconciliation_interval))
        self.periodic_poll_seconds = max(0.05, float(periodic_poll_seconds))
        self.recovery_retry_interval = max(0.05, float(recovery_retry_interval))
        self._clock = clock
        self._search_gate = get_search_gate(self.db_path)
        self._process_lock: ProcessOwnershipLock | None = (
            ProcessOwnershipLock(self.db_path) if acquire_process_lock else None
        )
        if self._process_lock is not None:
            self._process_lock.acquire()

        self.index_manager: IndexManager | None = None
        placeholder_conn: sqlite3.Connection | None = None
        try:
            self.validator = PathValidator(root_dir=self.root_dir)
            placeholder_conn = sqlite3.connect(":memory:")
            self.bm25 = Bm25Search(placeholder_conn)
            self.semantic = SemanticSearch(db_path=self.lance_dir, encoder=encoder)
            self.index_manager = IndexManager(
                bm25_obj=self.bm25,
                semantic_obj=self.semantic,
                db_path=self.db_path,
                validator=self.validator,
                stability_wait=stability_wait,
                retry_attempts=retry_attempts,
                retry_delay=retry_delay,
            )
            if self.bm25.conn is not placeholder_conn:
                placeholder_conn.close()
                placeholder_conn = None
            # IndexBuild switches bm25.conn to index_manager.conn; close the unowned placeholder if needed.
            self.folder_store = FolderStore(
                conn=self.index_manager.conn,
                validator=self.validator,
            )
            self.reconcile_queue = ReconciliationQueue()
            self.watchdog_queue = CoalescingEventQueue(
                debounce_seconds=debounce_seconds,
                validator=self.validator,
            )
            self.reconciler = Reconciler(
                folder_store=self.folder_store,
                index_manager=self.index_manager,
                validator=self.validator,
                reconcile_queue=self.reconcile_queue,
                clock=clock,
            )
            self.watcher = WatchdogWatcher(
                folder_store=self.folder_store,
                event_sink=self.watchdog_queue,
                validator=self.validator,
                observer_factory=observer_factory,
                on_root_error=self._on_watcher_root_error,
            )
            self.worker = IndexingWorker(
                index_manager=self.index_manager,
                folder_store=self.folder_store,
                reconcile_queue=self.reconcile_queue,
                watchdog_queue=self.watchdog_queue,
                reconciler=self.reconciler,
                retry_attempts=retry_attempts,
                retry_delay=retry_delay,
            )

            self._lifecycle_lock = threading.RLock()
            self._stop_event = threading.Event()
            self._health_wake = threading.Event()
            self._periodic_thread: threading.Thread | None = None
            self._running = False
            self._closed = False
            self._last_seen_generation = self.folder_store.get_root_generation()
            self._last_seen_recovery_state = self.folder_store.get_recovery_state()
            self._last_recovery_retry_at = self._clock()
            if self._last_seen_recovery_state in (
                RECOVERY_ACTIVE,
                RECOVERY_SAME_VOLUME,
                RECOVERY_CROSS_VOLUME,
            ):
                self.watchdog_queue.set_active_generation(self._last_seen_generation)
            else:
                self.watchdog_queue.enter_recovery(self._last_seen_generation)
        except BaseException:
            if placeholder_conn is not None:
                try:
                    placeholder_conn.close()
                except Exception:
                    pass
            if self.index_manager is not None:
                try:
                    self.index_manager.close()
                except Exception:
                    pass
            if self._process_lock is not None:
                self._process_lock.release()
            raise

    def __enter__(self) -> MonitorManager:
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Lifecycle & startup rollback
    # ------------------------------------------------------------------

    def _on_watcher_root_error(self, watch_path: str, reason: str) -> None:
        """Signal health checker and mark startup reconciliation dirty on overflow/errors."""
        if reason == "buffer_overflow":
            self.reconcile_queue.mark_startup_dirty()
        else:
            self.reconcile_queue.mark_startup_dirty(dir_path=watch_path)
            self._health_wake.set()

    def _rollback_startup(
        self,
        *,
        watcher_started: bool,
        worker_started: bool,
        periodic_started: bool,
        timeout: float = 5.0,
    ) -> None:
        """Stop any partially started components if ``start()`` fails mid-sequence."""
        self._stop_event.set()
        self._health_wake.set()
        if watcher_started:
            try:
                self.watcher.stop(timeout=timeout)
            except Exception:
                logger.exception("Error stopping watcher during startup rollback.")
        if worker_started:
            try:
                self.reconcile_queue.cancel_for_recovery()
                self.worker.stop(timeout=timeout)
            except Exception:
                logger.exception("Error stopping worker during startup rollback.")
        if periodic_started and self._periodic_thread is not None:
            periodic = self._periodic_thread
            self._periodic_thread = None
            if periodic is not threading.current_thread():
                periodic.join(timeout=timeout)
        self._running = False

    def start(self, *, reconcile_on_start: bool = True) -> ReconcileReport | None:
        """Validate fixed root, start healthy monitoring pipeline, and reconcile cleanly."""
        with self._lifecycle_lock:
            if self._closed:
                raise RuntimeError("Cannot start a closed MonitorManager.")
            if self._running:
                return None

            # Verify legacy migration state before starting anything (raises if ambiguous).
            self.folder_store.get_root()

            # Stage 1 strict startup order:
            # 1. Recover interrupted durable operation_journal entries (fresh process safe).
            self.index_manager.recover_operation_journal()

            # 2. Resume any crash-interrupted obsolete document cleanup.
            ran_cleanup_drain = False
            cleaned = True
            if self.folder_store.get_recovery_state() == RECOVERY_CLEANING_OBSOLETE:
                ran_cleanup_drain = True
                cleaned = self.reconciler.drain_pending_cleanup()

            # 3. Repair consistency AFTER journal recovery (skip if drain already ran it
            #    or failed transiently so startup can retry cleanly).
            if cleaned and not ran_cleanup_drain:
                try:
                    self.index_manager.repair_consistency()
                except Exception as exc:
                    logger.warning(
                        "Startup repair_consistency failed transiently (continuing startup): %s",
                        exc,
                    )

            self._stop_event.clear()
            self._health_wake.clear()
            if cleaned:
                health = self.check_root_health(reconcile_if_recovered=False)
            else:
                health = self.folder_store.get_recovery_info()
            cur_state = str(health["recovery_state"])
            cur_gen = self.folder_store.get_root_generation()
            self._last_seen_generation = cur_gen
            self._last_seen_recovery_state = cur_state

            # Pre-seed known directories from existing indexed document parents
            # (closes Windows dotted-directory delete quirk).
            try:
                known_parents = {
                    str(Path(doc.path).parent)
                    for doc in self.index_manager.get_all_documents(root_generation=cur_gen)
                }
                if known_parents:
                    self.watcher.handler.seed_known_dirs(known_parents)
            except Exception:
                logger.warning("Failed to pre-seed known directories.", exc_info=True)

            healthy_for_watch = cur_state in (
                RECOVERY_ACTIVE,
                RECOVERY_SAME_VOLUME,
                RECOVERY_CROSS_VOLUME,
            )
            if healthy_for_watch:
                self.watchdog_queue.set_active_generation(cur_gen)
            else:
                self.watchdog_queue.enter_recovery(cur_gen)

            watcher_started = False
            worker_started = False
            periodic_started = False
            report: ReconcileReport | None = None

            try:
                hold_for_startup = bool(reconcile_on_start and healthy_for_watch)
                baseline_seq: int | None = None
                if hold_for_startup:
                    # MANDATORY ORDER: hold live dispatch AND capture baseline_seq
                    # BEFORE Watchdog starts delivering events!
                    self.watchdog_queue.set_hold_live_dispatch(True)
                    self.reconcile_queue.set_startup_mode(True)
                    baseline_seq = self.watchdog_queue.capture_baseline_seq()
                else:
                    self.watchdog_queue.set_hold_live_dispatch(False)
                    self.reconcile_queue.set_startup_mode(False)

                if healthy_for_watch:
                    self.watcher.start()
                    watcher_started = self.watcher.is_running()
                else:
                    logger.warning(
                        "MonitorManager starting in %s state; Watchdog idle. %s",
                        cur_state,
                        health.get("recovery_prompt") or "",
                    )

                self.worker.start()
                worker_started = True

                if hold_for_startup:
                    self._last_recovery_retry_at = self._clock()
                    report = self.reconciler.reconcile_all(
                        apply_directly=False,
                        baseline_seq=baseline_seq,
                    )
                    self.worker._wake.set()
                elif reconcile_on_start and cur_state == RECOVERY_UNCONFIGURED:
                    repaired = self.index_manager.repair_consistency()
                    report = ReconcileReport(
                        scope="full",
                        repaired_orphans=repaired["orphan_lancedb_docs_removed"],
                        repaired_incomplete=repaired["incomplete_docs_removed"],
                    )

                self._periodic_thread = threading.Thread(
                    target=self._periodic_loop,
                    name="BigOnePeriodicReconciler",
                    daemon=True,
                )
                self._periodic_thread.start()
                periodic_started = True
                self._running = True
                logger.info(
                    "MonitorManager started (state=%s, root=%s, gen=%s).",
                    cur_state,
                    self.folder_store.get_root(),
                    cur_gen,
                )
                return report
            except BaseException:
                self.reconcile_queue.set_startup_mode(False)
                self.watchdog_queue.set_hold_live_dispatch(False)
                self._rollback_startup(
                    watcher_started=watcher_started,
                    worker_started=worker_started,
                    periodic_started=periodic_started,
                )
                raise

    def stop(self, timeout: float = 5.0) -> None:
        """Gracefully shut down periodic scheduling, Watchdog, queues, and worker."""
        with self._lifecycle_lock:
            if not self._running and self._periodic_thread is None:
                return
            self._stop_event.set()
            self._health_wake.set()
            periodic = self._periodic_thread
            self._periodic_thread = None
            self._running = False

        try:
            self.watcher.stop(timeout=timeout)
        finally:
            if periodic is not None and periodic is not threading.current_thread():
                periodic.join(timeout=timeout)
            self.reconcile_queue.close()
            self.watchdog_queue.close()
            self.worker.stop(timeout=timeout)
            logger.info("MonitorManager stopped.")

    def close(self, timeout: float = 5.0) -> None:
        """Stop monitoring and close owned database connections safely."""
        if self._closed:
            return
        try:
            self.stop(timeout=timeout)
        finally:
            self._closed = True
            try:
                self.folder_store.close()
            finally:
                try:
                    if self.index_manager is not None:
                        self.index_manager.close()
                finally:
                    if self._process_lock is not None:
                        self._process_lock.release()

    def is_running(self) -> bool:
        with self._lifecycle_lock:
            return self._running

    def _stop_and_drain_old_pipeline(
        self,
        generation: int | None = None,
        *,
        timeout: float = 5.0,
    ) -> bool:
        """Stop Watchdog, pause/cancel queues, and confirm all in-flight operations finish."""
        self.watcher.stop(timeout=timeout)
        if self.watcher.is_running():
            logger.warning("Timed out stopping Watchdog observer.")
            return False
        self.watchdog_queue.enter_recovery(generation)
        self.reconcile_queue.cancel_for_recovery(generation)
        if not self.reconcile_queue.wait_for_in_flight(timeout=timeout):
            logger.warning("Timed out waiting for active reconciliation work to finish.")
            return False
        if not self.watchdog_queue.wait_for_in_flight(timeout=timeout):
            logger.warning("Timed out waiting for active Watchdog event to finish.")
            return False
        return True

    def _activate_watchdog_for_active_state_locked(self, generation: int) -> None:
        self._last_seen_generation = int(generation)
        self._last_seen_recovery_state = RECOVERY_ACTIVE
        self.watchdog_queue.set_active_generation(int(generation))
        if (
            self.watchdog_queue.is_live_dispatch_held()
            and not self.reconcile_queue.is_active()
            and not self.reconcile_queue.has_follow_up()
            and not self.reconcile_queue.has_pending_completion()
        ):
            self.reconcile_queue.set_startup_mode(False)
            self.watchdog_queue.set_hold_live_dispatch(False)
        if self.is_running():
            self.watcher.refresh_watches()

    def _sync_external_state_changes(self, *, timeout: float = 5.0) -> None:
        """Detect root setup/recovery changes written by CLI in another process."""
        with self._lifecycle_lock:
            cur_gen = self.folder_store.get_root_generation()
            cur_state = self.folder_store.get_recovery_state()
            if (
                cur_gen == self._last_seen_generation
                and cur_state == self._last_seen_recovery_state
            ):
                return

            if (
                cur_gen == self._last_seen_generation
                and cur_state == RECOVERY_ACTIVE
                and self._last_seen_recovery_state in (
                    RECOVERY_SAME_VOLUME,
                    RECOVERY_CROSS_VOLUME,
                    RECOVERY_CLEANING_OBSOLETE,
                )
            ):
                self._activate_watchdog_for_active_state_locked(cur_gen)
                return

            if cur_state in (
                RECOVERY_REQUIRED,
                RECOVERY_TEMP_UNAVAILABLE,
                RECOVERY_UNCONFIGURED,
                RECOVERY_CLEANING_OBSOLETE,
            ):
                draining_search = cur_state in RECOVERY_SEARCH_DISABLED_STATES
                if draining_search and not self._search_gate.begin_recovery(timeout=timeout):
                    self._search_gate.end_recovery()
                    return
                try:
                    if not self._stop_and_drain_old_pipeline(cur_gen, timeout=timeout):
                        return
                    self._last_seen_generation = cur_gen
                    self._last_seen_recovery_state = cur_state
                    return
                finally:
                    if draining_search:
                        self._search_gate.end_recovery()

            if cur_state in (RECOVERY_ACTIVE, RECOVERY_SAME_VOLUME, RECOVERY_CROSS_VOLUME):
                draining_search = cur_state in RECOVERY_SEARCH_DISABLED_STATES
                if draining_search and not self._search_gate.begin_recovery(timeout=timeout):
                    self._search_gate.end_recovery()
                    return
                try:
                    if not self._stop_and_drain_old_pipeline(cur_gen, timeout=timeout):
                        return
                    self._last_seen_generation = cur_gen
                    self._last_seen_recovery_state = cur_state
                    self.watchdog_queue.set_active_generation(cur_gen)
                    if self.is_running():
                        self.watcher.refresh_watches()
                        if (
                            not self.reconcile_queue.is_active()
                            and not self.reconcile_queue.has_pending_completion()
                        ):
                            self._last_recovery_retry_at = self._clock()
                            self.reconciler.reconcile_all(apply_directly=False)
                finally:
                    if draining_search:
                        self._search_gate.end_recovery()

    def _periodic_loop(self) -> None:
        while not self._stop_event.is_set():
            woke = self._health_wake.wait(timeout=self.periodic_poll_seconds)
            self._health_wake.clear()
            if self._stop_event.is_set():
                break
            try:
                with self._lifecycle_lock:
                    if self._stop_event.is_set():
                        break
                    self._sync_external_state_changes()
                    cur_state = self.folder_store.get_recovery_state()
                    if cur_state == RECOVERY_CLEANING_OBSOLETE:
                        if self.reconciler.drain_pending_cleanup():
                            cur_gen = self.folder_store.get_root_generation()
                            self._activate_watchdog_for_active_state_locked(cur_gen)
                    elif cur_state in (RECOVERY_ACTIVE, RECOVERY_TEMP_UNAVAILABLE) or woke:
                        self.check_root_health(reconcile_if_recovered=True)

                    cur_state = self.folder_store.get_recovery_state()
                    cur_gen = self.folder_store.get_root_generation()
                    if (
                        cur_state == RECOVERY_ACTIVE
                        and self.is_running()
                        and (
                            not self.watcher.is_running()
                            or self.watchdog_queue.is_paused_for_recovery()
                        )
                    ):
                        self._activate_watchdog_for_active_state_locked(cur_gen)

                    # Automatic periodic full reconciliation is intentionally disabled.
                    # Only health checks, CLEANING_OBSOLETE drains, and recovery retries run here.
                    if (
                        cur_state in (RECOVERY_SAME_VOLUME, RECOVERY_CROSS_VOLUME)
                        and not self.reconcile_queue.is_active()
                        and not self.reconcile_queue.has_pending_completion()
                        and (
                            woke
                            or (self._clock() - self._last_recovery_retry_at)
                            >= self.recovery_retry_interval
                        )
                    ):
                        self._last_recovery_retry_at = self._clock()
                        self.reconciler.reconcile_all(apply_directly=False)
                    elif (
                        cur_state == RECOVERY_ACTIVE
                        and self.watchdog_queue.is_live_dispatch_held()
                        and self.reconcile_queue.has_follow_up()
                        and not self.reconcile_queue.is_active()
                        and not self.reconcile_queue.has_pending_completion()
                        and (
                            woke
                            or (self._clock() - self._last_recovery_retry_at)
                            >= self.recovery_retry_interval
                        )
                    ):
                        self._last_recovery_retry_at = self._clock()
                        baseline = self.watchdog_queue.capture_baseline_seq()
                        self.reconcile_queue.clear_startup_dirty()
                        self.reconciler.reconcile_all(
                            apply_directly=False,
                            baseline_seq=baseline,
                        )
            except Exception as exc:
                logger.exception("Periodic health/reconciliation check failed: %s", exc)

    # ------------------------------------------------------------------
    # Fixed-root setup, health checking, and root-change recovery
    # ------------------------------------------------------------------

    def _isolate_old_root_pipeline(
        self,
        reason: str,
        *,
        via_initiate: bool = False,
        via_abort: bool = False,
        timeout: float = 5.0,
    ) -> int:
        """Stop Watchdog, wait for in-flight searches, cancel reconciliation, drain in-flight."""
        with self._lifecycle_lock:
            cur_gen = self.folder_store.get_root_generation()
            if not self._search_gate.begin_recovery(timeout=timeout):
                self._search_gate.end_recovery()
                if via_initiate:
                    raise TimeoutError(
                        "Timed out waiting for in-flight searches before entering recovery."
                    )
                return cur_gen
            try:
                if not self._stop_and_drain_old_pipeline(cur_gen, timeout=timeout):
                    if via_initiate:
                        raise TimeoutError(
                            "Timed out waiting for in-flight operations before entering recovery."
                        )
                    return cur_gen
                if via_initiate:
                    new_gen = self.folder_store.initiate_recovery(reason=reason)
                elif via_abort:
                    new_gen = self.folder_store.abort_recovery_to_required(reason=reason)
                else:
                    new_gen = self.folder_store.enter_recovery_required(reason=reason)
                self._last_seen_generation = new_gen
                self._last_seen_recovery_state = self.folder_store.get_recovery_state()
                self.watchdog_queue.enter_recovery(new_gen)
                self.reconcile_queue.cancel_for_recovery(new_gen)
                return new_gen
            finally:
                self._search_gate.end_recovery()

    def check_root_health(
        self,
        *,
        reconcile_if_recovered: bool = True,
        timeout: float = 5.0,
    ) -> dict[str, object]:
        """Inspect configured root availability and drive safe state transitions."""
        with self._lifecycle_lock:
            selected = self.folder_store.get_root()
            cur_state = self.folder_store.get_recovery_state()

            if selected is None or cur_state == RECOVERY_UNCONFIGURED:
                return self.folder_store.get_recovery_info()
            if cur_state in (RECOVERY_REQUIRED, RECOVERY_CLEANING_OBSOLETE):
                return self.folder_store.get_recovery_info()

            expected_vol = self.folder_store.get_root_volume_id()
            health = self.validator.classify_root_health(
                selected, expected_volume_id=expected_vol
            )

            if health.status == "temporarily_unavailable":
                if cur_state in (RECOVERY_SAME_VOLUME, RECOVERY_CROSS_VOLUME):
                    logger.warning(
                        "Recovery target %s temporarily unavailable (%s); staying in %s.",
                        selected,
                        health.reason,
                        cur_state,
                    )
                    return self.folder_store.get_recovery_info()
                cur_gen = self.folder_store.get_root_generation()
                if not self._stop_and_drain_old_pipeline(cur_gen, timeout=timeout):
                    return self.folder_store.get_recovery_info()
                self.folder_store.mark_temporarily_unavailable(
                    health.reason or "temporarily_unavailable"
                )
                self._last_seen_recovery_state = self.folder_store.get_recovery_state()
                logger.warning(
                    "Configured root %s temporarily unavailable (%s); preserving index.",
                    selected,
                    health.reason,
                )
            elif health.status == "recovery_required":
                self._isolate_old_root_pipeline(
                    health.reason or "root_missing_or_invalid",
                    via_initiate=False,
                    via_abort=(cur_state in (RECOVERY_SAME_VOLUME, RECOVERY_CROSS_VOLUME)),
                    timeout=timeout,
                )
                logger.error(
                    "Root recovery required: configured root '%s' is invalid/missing (%s). "
                    "Old index preserved; awaiting new root selection.",
                    selected,
                    health.reason,
                )
            else:
                was_temp = cur_state == RECOVERY_TEMP_UNAVAILABLE
                if was_temp:
                    self.folder_store.restore_available(
                        health.resolved_path, health.volume_id
                    )
                    cur_gen = self.folder_store.get_root_generation()
                    self._activate_watchdog_for_active_state_locked(cur_gen)
                    if (
                        self.is_running()
                        and reconcile_if_recovered
                        and not self.reconcile_queue.is_active()
                        and not self.reconcile_queue.has_pending_completion()
                    ):
                        self.reconciler.reconcile_all(apply_directly=False)
                else:
                    self.folder_store.ensure_root_volume_id(health.volume_id)

            return self.folder_store.get_recovery_info()

    def configure_initial_root(self, raw_path: str | Path) -> FolderValidationResult:
        """Select the fixed parent folder once during initial setup."""
        with self._lifecycle_lock:
            result = self.folder_store.configure_initial_root(raw_path)
            if result.valid:
                new_gen = self.folder_store.get_root_generation()
                self._activate_watchdog_for_active_state_locked(new_gen)
                if (
                    self.is_running()
                    and not self.reconcile_queue.is_active()
                    and not self.reconcile_queue.has_pending_completion()
                ):
                    self.reconciler.reconcile_all(apply_directly=False)
            return result

    def initiate_recovery(
        self,
        reason: str = "user_requested",
        *,
        timeout: float = 5.0,
    ) -> int:
        """Explicitly stop monitoring old root and enter recovery mode."""
        with self._lifecycle_lock:
            return self._isolate_old_root_pipeline(
                reason, via_initiate=True, timeout=timeout
            )

    def recover_root(
        self,
        raw_path: str | Path,
        *,
        initiate_if_active: bool = False,
        apply_directly: bool = False,
        timeout: float = 5.0,
    ) -> RecoveryTransitionResult:
        """Relocate fixed root during recovery, reusing or replacing index by volume."""
        with self._lifecycle_lock:
            cur_gen = self.folder_store.get_root_generation()
            if not self._search_gate.begin_recovery(timeout=timeout):
                self._search_gate.end_recovery()
                return RecoveryTransitionResult(
                    ok=False,
                    validation=FolderValidationResult(
                        valid=False, reason="in_flight_timeout"
                    ),
                    recovery_state=self.folder_store.get_recovery_state(),
                    reason="in_flight_timeout",
                )
            try:
                if not self._stop_and_drain_old_pipeline(cur_gen, timeout=timeout):
                    return RecoveryTransitionResult(
                        ok=False,
                        validation=FolderValidationResult(
                            valid=False, reason="in_flight_timeout"
                        ),
                        recovery_state=self.folder_store.get_recovery_state(),
                        reason="in_flight_timeout",
                    )

                cur_state = self.folder_store.get_recovery_state()
                if initiate_if_active and cur_state in (
                    RECOVERY_ACTIVE,
                    RECOVERY_CLEANING_OBSOLETE,
                ):
                    self.initiate_recovery("user_requested", timeout=timeout)

                res = self.folder_store.begin_root_recovery(raw_path)
                if not res.ok:
                    return res

                self._last_seen_generation = res.root_generation
                self._last_seen_recovery_state = res.recovery_state
                self.reconcile_queue.cancel_for_recovery(res.root_generation)
                self.watchdog_queue.set_active_generation(res.root_generation)

                if self.is_running():
                    self.watcher.refresh_watches()
                    self._last_recovery_retry_at = self._clock()
                    self.reconciler.reconcile_all(apply_directly=apply_directly)
                elif apply_directly:
                    self._last_recovery_retry_at = self._clock()
                    self.reconciler.reconcile_all(apply_directly=True)
                return res
            finally:
                self._search_gate.end_recovery()

    def cancel_recovery(
        self,
        reason: str = "recovery_cancelled",
        *,
        timeout: float = 5.0,
    ) -> int:
        """Abort an incomplete recovery without deleting the original old-root index."""
        with self._lifecycle_lock:
            cur_gen = self.folder_store.get_root_generation()
            if not self._search_gate.begin_recovery(timeout=timeout):
                self._search_gate.end_recovery()
                raise TimeoutError(
                    "Timed out waiting for in-flight searches before cancelling recovery."
                )
            try:
                if not self._stop_and_drain_old_pipeline(cur_gen, timeout=timeout):
                    raise TimeoutError(
                        "Timed out waiting for in-flight operations before cancelling recovery."
                    )

                cur_state = self.folder_store.get_recovery_state()
                if cur_state == RECOVERY_CROSS_VOLUME:
                    partial_ids = self.index_manager.get_document_ids_for_generation(cur_gen)
                    if partial_ids:
                        self.index_manager.delete_documents_by_ids(partial_ids)

                new_gen = self.folder_store.abort_recovery_to_required(reason=reason)
                self._last_seen_generation = new_gen
                self._last_seen_recovery_state = RECOVERY_REQUIRED
                self.watchdog_queue.enter_recovery(new_gen)
                self.reconcile_queue.cancel_for_recovery(new_gen)
                return new_gen
            finally:
                self._search_gate.end_recovery()

    def get_root(self) -> Path | None:
        """Return the active selected parent folder, or ``None`` if unset."""
        return self.folder_store.get_root()

    def get_recovery_info(self) -> dict[str, object]:
        return self.folder_store.get_recovery_info()

    def list_failed_files(self) -> list[str]:
        return self.folder_store.list_failed_files()

    def retry_failed(self, path: str | None = None) -> int:
        """Re-queue exhausted/UNKNOWN ledger entries without requiring a full scan."""
        return self.watchdog_queue.retry_failed(path)

    def get_journal_history(self, limit: int = 50) -> list[dict[str, object]]:
        """Return bounded recent ``operation_journal`` rows for diagnostics."""
        return self.index_manager.get_journal_history(limit=max(1, min(200, int(limit))))

    def retry_pending_cleanup(self) -> bool:
        """Retry draining ``recovery_cleanup_docs`` if stuck in ``CLEANING_OBSOLETE``."""
        with self._lifecycle_lock:
            ok = self.reconciler.drain_pending_cleanup()
            if ok and self.folder_store.get_recovery_state() == RECOVERY_ACTIVE:
                self._activate_watchdog_for_active_state_locked(
                    self.folder_store.get_root_generation()
                )
            return ok

    def trigger_reconciliation(self) -> ReconcileReport:
        """Trigger a non-blocking queue-backed reconciliation cycle with baseline."""
        with self._lifecycle_lock:
            baseline = self.watchdog_queue.capture_baseline_seq()
            return self.reconciler.reconcile_all(
                apply_directly=False,
                baseline_seq=baseline,
            )

    # ------------------------------------------------------------------
    # Search & status diagnostics
    # ------------------------------------------------------------------

    def search(self, query: str, limit: int = DEFAULT_SEARCH_LIMIT) -> list[dict]:
        """Run hybrid search + failed-path lookup using an isolated read-only SQLite connection."""
        from app.core.search_engine import SearchEngine

        if self._search_gate.is_blocking():
            raise SearchUnavailableError(
                self.folder_store.get_recovery_state(),
                reason="recovery_starting",
                message="Search is temporarily disabled because root recovery is starting.",
            )

        conn = sqlite3.connect(
            f"{self.db_path.resolve(strict=False).as_uri()}?mode=ro",
            uri=True,
            timeout=30,
            check_same_thread=False,
        )
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA query_only=ON")
            bm25 = Bm25Search(conn=conn, read_only=True)
            engine = SearchEngine(bm25, self.semantic, _NullProfiler())
            return engine.search(query, LIMIT=limit)
        finally:
            conn.close()

    def wait_until_idle(self, timeout: float = 5.0) -> bool:
        """Wait until both reconciliation and Watchdog queues finish draining."""
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            if (
                not self.reconcile_queue.is_active()
                and not self.reconcile_queue.has_pending_completion()
                and not self.watchdog_queue.is_live_dispatch_held()
                and self.watchdog_queue.pending_count() == 0
                and self.watchdog_queue.in_flight_count() == 0
            ):
                return True
            time.sleep(0.02)
        return False

    def status(self) -> dict[str, object]:
        """Return live V1 monitoring, recovery state, queue, and index metrics."""
        with self.folder_store._lock:
            eligibility = resolve_search_eligibility(self.index_manager.conn)
            doc_count = len(
                self.index_manager.get_all_documents(
                    search_generation=(
                        eligibility.searchable_generation if eligibility.enforced else None
                    )
                )
            )
            pending_migration = self.folder_store.get_pending_migration_roots()
            recovery = self.folder_store.get_recovery_info()
            selected_root = (
                None if pending_migration else self.folder_store.get_root()
            )
            sel_version = self.folder_store.get_selection_version()
            failed = self.folder_store.list_failed_files()
            last_reconciled = self.reconciler.get_last_reconciled_at()
            last_report = self.reconciler.get_last_report()
            active_journal_ops = len(self.index_manager.get_active_journal_ops())
        # LanceDB count() is snapshot-isolated; keep it outside the SQLite lock.
        vector_chunks = self.semantic.count()
        cur_file = self.worker.current_file
        chunk_prog = (
            getattr(self.index_manager, "_current_chunk_progress", None)
            if cur_file
            else None
        )
        return {
            "running": self.is_running(),
            "daemon_pid": os.getpid(),
            "watcher_running": self.watcher.is_running(),
            "worker_running": self.worker.is_running(),
            "watched_paths": [str(p) for p in self.watcher.watched_paths()],
            "selected_root": str(selected_root) if selected_root is not None else None,
            "pending_migration_roots": pending_migration,
            "selection_version": sel_version,
            **recovery,
            "indexed_documents": doc_count,
            "vector_chunks": vector_chunks,
            "reconcile_active": self.reconcile_queue.is_active(),
            "reconcile_pending": self.reconcile_queue.pending_count(),
            "watchdog_pending": self.watchdog_queue.pending_count(),
            "watchdog_in_flight": self.watchdog_queue.in_flight_count(),
            "live_dispatch_held": self.watchdog_queue.is_live_dispatch_held(),
            "current_file": cur_file,
            "current_chunk_done": int(chunk_prog[0]) if chunk_prog else None,
            "current_chunk_total": int(chunk_prog[1]) if chunk_prog else None,
            "exhausted_count": len(self.watchdog_queue.exhausted_entries()),
            "active_journal_ops": active_journal_ops,
            "model_loaded": self.semantic.is_model_loaded,
            "model_loading": self.semantic.is_model_loading,
            "last_reconcile_report": asdict(last_report) if last_report is not None else None,
            "failed_files": failed,
            "last_reconciled_at": last_reconciled,
            "worker_processed_count": self.worker.processed_count,
            "daemon_running": is_process_lock_held(self.db_path),
        }
