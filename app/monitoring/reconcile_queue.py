from __future__ import annotations

from dataclasses import dataclass, replace
import os
import threading
import time
from typing import TYPE_CHECKING, Callable, Iterable

from app.monitoring.events import MonitorEvent

if TYPE_CHECKING:
    from app.monitoring.event_queue import CoalescingEventQueue


@dataclass
class _ReconcileEntry:
    event: MonitorEvent
    ready_at: float
    seq: int
    cycle_id: int = 0


class ReconciliationQueue:
    """Dedicated sequential queue for reconciliation operations, isolated from Watchdog.

    Enforces a single active reconciliation cycle at a time, preserves overlapping
    reconciliation requests as sequential follow-ups without overwriting active
    cycle state, and coordinates an atomic handoff with ``IndexingWorker`` so
    any active Watchdog operation finishes cleanly before reconciliation starts.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._clock = clock
        self._cond = threading.Condition()
        self._pending: list[_ReconcileEntry] = []
        self._in_flight: set[int] = set()
        self._in_flight_cycles: dict[int, int] = {}
        self._seq = 0
        self._closed = False

        self._cycle_id = 0
        self._reconcile_waiters = 0
        self._watchdog_active = False
        self._enqueueing = False
        self._cycle_pending_completion = False
        self._cycle_scan_succeeded = True
        self._cycle_cancelled = False
        self._cancelled_cycles: set[int] = set()
        self._cycle_is_full = False
        self._cycle_selection_version = 0

        self._follow_up_full = False
        self._follow_up_dirs: list[str] = []
        self._on_notify: Callable[[], None] | None = None

    def set_notify_callback(self, callback: Callable[[], None] | None) -> None:
        with self._cond:
            self._on_notify = callback

    def _notify(self) -> None:
        self._cond.notify_all()
        if self._on_notify is not None:
            self._on_notify()

    def _cycle_busy_locked(self) -> bool:
        return bool(
            self._reconcile_waiters > 0
            or self._enqueueing
            or self._pending
            or self._in_flight
            or self._cycle_pending_completion
        )

    def _record_follow_up_locked(
        self,
        *,
        is_full: bool,
        dir_path: str | None = None,
    ) -> None:
        if is_full:
            self._follow_up_full = True
            self._follow_up_dirs.clear()
            return
        if self._follow_up_full or not dir_path:
            return
        norm = os.path.normpath(os.path.abspath(dir_path))
        key = os.path.normcase(norm)
        if not any(os.path.normcase(existing) == key for existing in self._follow_up_dirs):
            self._follow_up_dirs.append(norm)

    # ------------------------------------------------------------------
    # Coordinated Watchdog-to-reconciliation handoff
    # ------------------------------------------------------------------

    def try_acquire_watchdog_event(
        self,
        watchdog_queue: CoalescingEventQueue,
    ) -> MonitorEvent | None:
        """Atomically admit a Watchdog event only when reconciliation is inactive."""
        with self._cond:
            if self._closed or self._cycle_busy_locked():
                return None
            event = watchdog_queue.pop_ready()
            if event is not None:
                self._watchdog_active = True
            return event

    def release_watchdog_slot(self) -> None:
        """Mark the current Watchdog operation finished and wake any waiting cycle."""
        with self._cond:
            self._watchdog_active = False
            self._notify()

    def is_watchdog_active(self) -> bool:
        with self._cond:
            return self._watchdog_active

    # ------------------------------------------------------------------
    # Sequential cycle lifecycle
    # ------------------------------------------------------------------

    def begin_cycle(
        self,
        selection_version: int = 0,
        *,
        is_full: bool = True,
        dir_path: str | None = None,
        wait_for_watchdog: bool = True,
    ) -> int | None:
        """Start the single active reconciliation cycle, or preserve as follow-up.

        If a Watchdog operation is currently executing, sets the reconciliation
        waiter flag (pausing new Watchdog admissions immediately) and waits
        without interrupting the running Watchdog operation before starting.
        Returns the new ``cycle_id``, or ``None`` if a cycle is already active
        (request preserved) or the queue is closed.
        """
        with self._cond:
            if self._closed:
                return None

            if self._cycle_busy_locked():
                self._record_follow_up_locked(is_full=is_full, dir_path=dir_path)
                self._notify()
                return None

            self._reconcile_waiters += 1
            self._notify()
            try:
                if wait_for_watchdog:
                    while self._watchdog_active and not self._closed:
                        self._cond.wait()
                if self._closed:
                    return None

                self._cycle_id += 1
                self._enqueueing = True
                self._cycle_pending_completion = True
                self._cycle_scan_succeeded = True
                self._cycle_cancelled = False
                self._cycle_is_full = is_full
                self._cycle_selection_version = selection_version
                return self._cycle_id
            finally:
                self._reconcile_waiters -= 1
                self._notify()

    def set_cycle_selection_version(
        self,
        cycle_id: int,
        selection_version: int,
    ) -> None:
        with self._cond:
            if cycle_id == self._cycle_id:
                self._cycle_selection_version = selection_version

    def cancel_for_selection_change(
        self,
        _selection_version: int | None = None,
    ) -> bool:
        """Cancel active reconciliation due to a monitored-selection change.

        Stops further enqueueing from the cancelled cycle, discards its
        pending unprocessed operations, clears obsolete follow-up directory
        requests, and schedules a fresh full reconciliation once any currently
        executing operation settles cleanly.
        """
        with self._cond:
            if self._closed:
                return False
            cycle_started = bool(
                self._enqueueing
                or self._pending
                or self._in_flight
                or self._cycle_pending_completion
            )
            if not cycle_started:
                if self._reconcile_waiters > 0:
                    # A directory cycle waiting on Watchdog must also refresh full scope.
                    self._follow_up_full = True
                    self._follow_up_dirs.clear()
                    self._notify()
                    return True
                return False

            self._cycle_cancelled = True
            self._cycle_scan_succeeded = False
            self._cancelled_cycles.add(self._cycle_id)
            self._pending = [
                entry
                for entry in self._pending
                if entry.cycle_id != self._cycle_id
                and entry.cycle_id not in self._cancelled_cycles
            ]
            self._follow_up_dirs.clear()
            self._follow_up_full = True
            self._notify()
            return True

    def is_cycle_cancelled(self, cycle_id: int | None = None) -> bool:
        with self._cond:
            if cycle_id is None:
                return self._cycle_cancelled
            return cycle_id in self._cancelled_cycles

    def is_event_cancelled(self, event: MonitorEvent) -> bool:
        with self._cond:
            cid = self._in_flight_cycles.get(id(event))
            if cid is None:
                return False
            return cid in self._cancelled_cycles

    def finish_enqueueing(
        self,
        cycle_id: int | None = None,
        *,
        scan_succeeded: bool = True,
        cancelled: bool = False,
    ) -> None:
        """Mark the scanning phase finished for the active reconciliation cycle."""
        with self._cond:
            if cycle_id is not None and cycle_id != self._cycle_id:
                return
            self._enqueueing = False
            if cancelled:
                self._cycle_cancelled = True
                self._cycle_scan_succeeded = False
                self._cancelled_cycles.add(self._cycle_id)
                self._pending = [
                    entry
                    for entry in self._pending
                    if entry.cycle_id != self._cycle_id
                    and entry.cycle_id not in self._cancelled_cycles
                ]
                self._follow_up_dirs.clear()
                self._follow_up_full = True
            elif not scan_succeeded:
                self._cycle_scan_succeeded = False
            self._notify()

    def abort_cycle(self, cycle_id: int | None = None) -> None:
        """Clear scanning state on unexpected error so Watchdog cannot stay blocked."""
        self.finish_enqueueing(cycle_id=cycle_id, scan_succeeded=False)

    def is_active(self) -> bool:
        """Return True while waiting, scanning, or draining reconciliation items."""
        with self._cond:
            return bool(
                self._reconcile_waiters > 0
                or self._enqueueing
                or self._pending
                or self._in_flight
            )

    def has_pending_completion(self) -> bool:
        """Return True when the active cycle has drained and awaits completion."""
        with self._cond:
            return bool(
                self._cycle_pending_completion
                and self._reconcile_waiters == 0
                and not self._enqueueing
                and not self._pending
                and not self._in_flight
            )

    def consume_completion(self) -> tuple[bool, bool, bool, bool, int, bool, str | None]:
        """Consume cycle completion metadata once the active cycle has drained.

        Returns ``(completed, is_full, scan_succeeded, was_cancelled,
        selection_version, follow_up_full, next_follow_up_dir)``.
        """
        with self._cond:
            if (
                self._reconcile_waiters > 0
                or self._enqueueing
                or self._pending
                or self._in_flight
            ):
                return (
                    False,
                    False,
                    False,
                    False,
                    self._cycle_selection_version,
                    False,
                    None,
                )
            if not self._cycle_pending_completion:
                return (
                    False,
                    False,
                    False,
                    False,
                    self._cycle_selection_version,
                    False,
                    None,
                )
            self._cycle_pending_completion = False
            was_cancelled = self._cycle_cancelled
            self._cycle_cancelled = False
            self._cancelled_cycles.clear()
            follow_full = self._follow_up_full
            self._follow_up_full = False
            next_dir: str | None = None
            if follow_full:
                self._follow_up_dirs.clear()
            elif self._follow_up_dirs:
                next_dir = self._follow_up_dirs.pop(0)
            return (
                True,
                self._cycle_is_full,
                self._cycle_scan_succeeded and not was_cancelled,
                was_cancelled,
                self._cycle_selection_version,
                follow_full,
                next_dir,
            )

    # ------------------------------------------------------------------
    # Queue operations
    # ------------------------------------------------------------------

    def enqueue(
        self,
        event: MonitorEvent,
        *,
        delay_seconds: float = 0.0,
        cycle_id: int | None = None,
    ) -> None:
        with self._cond:
            if self._closed:
                return
            target_cycle = self._cycle_id if cycle_id is None else cycle_id
            if (cycle_id is not None and target_cycle != self._cycle_id) or (
                target_cycle in self._cancelled_cycles
            ) or (target_cycle == self._cycle_id and self._cycle_cancelled):
                return
            self._seq += 1
            ready_at = self._clock() + max(0.0, float(delay_seconds))
            self._pending.append(
                _ReconcileEntry(
                    event=replace(event, source="reconciler"),
                    ready_at=ready_at,
                    seq=self._seq,
                    cycle_id=target_cycle,
                )
            )
            self._notify()

    def enqueue_batch(
        self,
        events: Iterable[MonitorEvent],
        *,
        cycle_id: int | None = None,
    ) -> None:
        with self._cond:
            if self._closed:
                return
            target_cycle = self._cycle_id if cycle_id is None else cycle_id
            if (cycle_id is not None and target_cycle != self._cycle_id) or (
                target_cycle in self._cancelled_cycles
            ) or (target_cycle == self._cycle_id and self._cycle_cancelled):
                return
            now = self._clock()
            added = False
            for event in events:
                self._seq += 1
                self._pending.append(
                    _ReconcileEntry(
                        event=replace(event, source="reconciler"),
                        ready_at=now,
                        seq=self._seq,
                        cycle_id=target_cycle,
                    )
                )
                added = True
            if added:
                self._notify()

    def pop_ready(self) -> MonitorEvent | None:
        """Pop the earliest ready reconciliation operation, skipping delayed retries."""
        with self._cond:
            if self._cancelled_cycles:
                self._pending = [
                    entry
                    for entry in self._pending
                    if entry.cycle_id not in self._cancelled_cycles
                ]
            now = self._clock()
            for idx, entry in enumerate(self._pending):
                if entry.ready_at <= now:
                    self._pending.pop(idx)
                    self._in_flight.add(id(entry.event))
                    self._in_flight_cycles[id(entry.event)] = entry.cycle_id
                    return entry.event
            return None

    def next_ready_delay(self) -> float | None:
        """Return seconds until the next delayed entry becomes ready, or None."""
        with self._cond:
            if not self._pending:
                return None
            now = self._clock()
            earliest = min(entry.ready_at for entry in self._pending)
            return max(0.0, earliest - now)

    def requeue_retry(
        self,
        event: MonitorEvent,
        *,
        delay_seconds: float,
        max_retries: int,
    ) -> bool:
        if event.attempt >= max_retries:
            return False
        with self._cond:
            if self._closed:
                return False
            cid = self._in_flight_cycles.get(id(event), self._cycle_id)
            if cid in self._cancelled_cycles or (
                cid == self._cycle_id and self._cycle_cancelled
            ):
                return False
            self._seq += 1
            retry_event = replace(event, attempt=event.attempt + 1, source="reconciler")
            ready_at = self._clock() + max(0.0, float(delay_seconds))
            self._pending.append(
                _ReconcileEntry(
                    event=retry_event,
                    ready_at=ready_at,
                    seq=self._seq,
                    cycle_id=cid,
                )
            )
            self._notify()
            return True

    def mark_done(self, event: MonitorEvent) -> None:
        with self._cond:
            self._in_flight.discard(id(event))
            self._in_flight_cycles.pop(id(event), None)
            self._notify()

    def pending_count(self) -> int:
        with self._cond:
            return len(self._pending)

    def in_flight_count(self) -> int:
        with self._cond:
            return len(self._in_flight)

    def is_closed(self) -> bool:
        with self._cond:
            return self._closed

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._enqueueing = False
            self._notify()
