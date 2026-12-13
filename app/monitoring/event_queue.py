from __future__ import annotations

from dataclasses import dataclass, replace
import os
import threading
import time
from typing import Callable

from app.config import MONITOR_DEBOUNCE_SECONDS
from app.monitoring.events import EventType, MonitorEvent
from app.monitoring.path_validator import PathValidator


@dataclass
class _PendingEntry:
    key: tuple[str, str]
    event: MonitorEvent
    ready_at: float
    seq: int


class CoalescingEventQueue:
    """Thread-safe debouncing and deduplicating queue for filesystem events.

    Separates file events from directory/reconciliation events, collapses rapid
    bursts per normalized path, resolves rapid sequences (such as create+delete,
    delete+create, and chained moves), and prevents overlapping worker execution
    on the same path.
    """

    def __init__(
        self,
        debounce_seconds: float = MONITOR_DEBOUNCE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        validator: PathValidator | None = None,
    ):
        self.debounce_seconds = max(0.0, float(debounce_seconds))
        self._clock = clock
        self._validator = validator if validator is not None else PathValidator()

        self._cond = threading.Condition()
        self._pending: dict[tuple[str, str], _PendingEntry] = {}
        self._in_flight: set[tuple[str, str]] = set()
        self._in_flight_by_event: dict[int, set[tuple[str, str]]] = {}
        self._seq = 0
        self._closed = False
        self._on_notify: Callable[[], None] | None = None

    def set_notify_callback(self, callback: Callable[[], None] | None) -> None:
        with self._cond:
            self._on_notify = callback

    def _notify(self) -> None:
        self._cond.notify_all()
        if self._on_notify is not None:
            self._on_notify()

    # ------------------------------------------------------------------
    # Normalization helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _norm_path(raw_path: str) -> str:
        return os.path.normpath(os.path.abspath(raw_path))

    @classmethod
    def _norm_key(cls, raw_path: str) -> str:
        return os.path.normcase(cls._norm_path(raw_path))

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _put(
        self,
        key: tuple[str, str],
        event: MonitorEvent,
        ready_at: float,
    ) -> None:
        self._pending[key] = _PendingEntry(
            key=key,
            event=event,
            ready_at=ready_at,
            seq=self._next_seq(),
        )

    # ------------------------------------------------------------------
    # Enqueue & coalescing rules
    # ------------------------------------------------------------------

    def enqueue(
        self,
        event: MonitorEvent,
        *,
        delay_override: float | None = None,
    ) -> None:
        """Add an event, coalescing it with any pending event for the same target."""
        with self._cond:
            if self._closed:
                return

            now = self._clock()
            delay = (
                self.debounce_seconds
                if delay_override is None
                else max(0.0, float(delay_override))
            )
            ready_at = now + delay
            etype = event.event_type

            if etype == EventType.RECONCILE_FULL:
                self._enqueue_reconcile_full(event, ready_at)
            elif etype == EventType.RECONCILE_DIR:
                self._enqueue_reconcile_dir(event, ready_at)
            elif etype.is_directory_event:
                self._enqueue_directory(event, ready_at)
            else:
                self._enqueue_file(event, ready_at)

            self._notify()

    def _enqueue_file(self, event: MonitorEvent, ready_at: float) -> None:
        etype = event.event_type
        path = self._norm_path(event.path)
        key = ("file", self._norm_key(path))

        if etype in (EventType.FILE_CREATED, EventType.FILE_MODIFIED):
            existing = self._pending.get(key)
            if existing is None:
                self._put(
                    key,
                    replace(event, path=path, dest_path=None, is_directory=False),
                    ready_at,
                )
                return

            prev_type = existing.event.event_type
            if prev_type == EventType.FILE_CREATED:
                self._put(key, replace(existing.event, timestamp=event.timestamp), ready_at)
            elif prev_type == EventType.FILE_DELETED:
                self._put(
                    key,
                    replace(
                        event,
                        event_type=EventType.FILE_MODIFIED,
                        path=path,
                        dest_path=None,
                        is_directory=False,
                    ),
                    ready_at,
                )
            elif prev_type == EventType.FILE_MOVED:
                self._put(key, replace(existing.event, timestamp=event.timestamp), ready_at)
            else:
                self._put(
                    key,
                    replace(
                        event,
                        event_type=EventType.FILE_MODIFIED,
                        path=path,
                        dest_path=None,
                        is_directory=False,
                    ),
                    ready_at,
                )
            return

        if etype == EventType.FILE_DELETED:
            existing = self._pending.get(key)
            if existing is not None:
                prev_type = existing.event.event_type
                if prev_type == EventType.FILE_CREATED:
                    # File was created and deleted before the worker ever processed it.
                    del self._pending[key]
                    return
                if prev_type == EventType.FILE_MOVED:
                    # The moved destination is gone, so delete the original indexed source.
                    orig_src = existing.event.path
                    del self._pending[key]
                    src_key = ("file", self._norm_key(orig_src))
                    self._put(
                        src_key,
                        replace(
                            event,
                            event_type=EventType.FILE_DELETED,
                            path=orig_src,
                            dest_path=None,
                            is_directory=False,
                        ),
                        ready_at,
                    )
                    return

            self._put(
                key,
                replace(event, path=path, dest_path=None, is_directory=False),
                ready_at,
            )
            return

        if etype == EventType.FILE_MOVED:
            if not event.dest_path:
                raise ValueError("FILE_MOVED event requires dest_path.")
            dest_path = self._norm_path(event.dest_path)
            dest_key = ("file", self._norm_key(dest_path))

            if key == dest_key:
                # Case-only rename on Windows (e.g. notes.txt -> Notes.txt).
                existing = self._pending.get(key)
                if (
                    existing is not None
                    and existing.event.event_type == EventType.FILE_CREATED
                ):
                    self._put(
                        dest_key,
                        replace(existing.event, path=dest_path, timestamp=event.timestamp),
                        ready_at,
                    )
                else:
                    self._put(
                        dest_key,
                        replace(
                            event,
                            path=path,
                            dest_path=dest_path,
                            is_directory=False,
                        ),
                        ready_at,
                    )
                return

            src_existing = self._pending.pop(key, None)
            if src_existing is not None:
                prev_type = src_existing.event.event_type
                if prev_type == EventType.FILE_CREATED:
                    dest_existing = self._pending.get(dest_key)
                    next_type = (
                        EventType.FILE_MODIFIED
                        if dest_existing is not None
                        and dest_existing.event.event_type == EventType.FILE_DELETED
                        else EventType.FILE_CREATED
                    )
                    self._put(
                        dest_key,
                        replace(
                            src_existing.event,
                            event_type=next_type,
                            path=dest_path,
                            dest_path=None,
                            timestamp=event.timestamp,
                        ),
                        ready_at,
                    )
                    return
                if prev_type == EventType.FILE_MOVED:
                    orig_src = src_existing.event.path
                    self._put(
                        dest_key,
                        replace(
                            event,
                            event_type=EventType.FILE_MOVED,
                            path=orig_src,
                            dest_path=dest_path,
                            is_directory=False,
                        ),
                        ready_at,
                    )
                    return

            self._put(
                dest_key,
                replace(
                    event,
                    event_type=EventType.FILE_MOVED,
                    path=path,
                    dest_path=dest_path,
                    is_directory=False,
                ),
                ready_at,
            )

    def _enqueue_directory(self, event: MonitorEvent, ready_at: float) -> None:
        etype = event.event_type
        path = self._norm_path(event.path)
        key = ("dir", self._norm_key(path))

        if etype == EventType.DIR_CREATED:
            existing = self._pending.get(key)
            if existing is not None and existing.event.event_type == EventType.DIR_DELETED:
                self._enqueue_reconcile_dir(
                    replace(
                        event,
                        event_type=EventType.RECONCILE_DIR,
                        path=path,
                        dest_path=None,
                        is_directory=True,
                    ),
                    ready_at,
                )
                return
            self._put(
                key,
                replace(event, path=path, dest_path=None, is_directory=True),
                ready_at,
            )
            return

        if etype == EventType.DIR_DELETED:
            # Drop or convert pending child events under the deleted directory.
            to_delete: list[tuple[str, str]] = []
            to_convert_delete: list[tuple[tuple[str, str], _PendingEntry]] = []

            for k, entry in self._pending.items():
                kind = k[0]
                if kind == "file":
                    target = entry.event.dest_path or entry.event.path
                    if self._validator.is_within_directory(target, path):
                        if entry.event.event_type == EventType.FILE_MOVED:
                            to_convert_delete.append((k, entry))
                        else:
                            to_delete.append(k)
                elif kind in ("dir", "reconcile"):
                    target = entry.event.dest_path or entry.event.path
                    if self._validator.is_within_directory(target, path):
                        to_delete.append(k)

            for k in to_delete:
                self._pending.pop(k, None)

            for k, entry in to_convert_delete:
                self._pending.pop(k, None)
                orig_src = entry.event.path
                if not self._validator.is_within_directory(orig_src, path):
                    src_key = ("file", self._norm_key(orig_src))
                    self._put(
                        src_key,
                        replace(
                            entry.event,
                            event_type=EventType.FILE_DELETED,
                            path=orig_src,
                            dest_path=None,
                            is_directory=False,
                        ),
                        ready_at,
                    )

            self._put(
                key,
                replace(event, path=path, dest_path=None, is_directory=True),
                ready_at,
            )
            return

        if etype == EventType.DIR_MOVED:
            if not event.dest_path:
                raise ValueError("DIR_MOVED event requires dest_path.")
            dest_path = self._norm_path(event.dest_path)
            dest_key = ("dir", self._norm_key(dest_path))

            src_existing = self._pending.pop(key, None)
            if src_existing is not None:
                if src_existing.event.event_type == EventType.DIR_CREATED:
                    self._put(
                        dest_key,
                        replace(
                            src_existing.event,
                            path=dest_path,
                            dest_path=None,
                            is_directory=True,
                            timestamp=event.timestamp,
                        ),
                        ready_at,
                    )
                    return
                if src_existing.event.event_type == EventType.DIR_MOVED:
                    orig_src = src_existing.event.path
                    self._put(
                        dest_key,
                        replace(
                            event,
                            event_type=EventType.DIR_MOVED,
                            path=orig_src,
                            dest_path=dest_path,
                            is_directory=True,
                        ),
                        ready_at,
                    )
                    return

            self._put(
                dest_key,
                replace(
                    event,
                    event_type=EventType.DIR_MOVED,
                    path=path,
                    dest_path=dest_path,
                    is_directory=True,
                ),
                ready_at,
            )

    def _enqueue_reconcile_dir(self, event: MonitorEvent, ready_at: float) -> None:
        if ("reconcile_full", "*") in self._pending:
            return

        path = self._norm_path(event.path)
        key = ("reconcile", self._norm_key(path))

        # Skip if a parent directory reconciliation is already queued.
        for k, entry in self._pending.items():
            if k[0] == "reconcile" and self._validator.is_within_directory(
                path, entry.event.path
            ):
                self._put(k, replace(entry.event, timestamp=event.timestamp), ready_at)
                return

        # Drop any child directory reconciliations subsumed by this broader root.
        subsumed = [
            k
            for k, entry in self._pending.items()
            if k[0] == "reconcile"
            and self._validator.is_within_directory(entry.event.path, path)
        ]
        for k in subsumed:
            self._pending.pop(k, None)

        self._put(
            key,
            replace(
                event,
                event_type=EventType.RECONCILE_DIR,
                path=path,
                dest_path=None,
                is_directory=True,
            ),
            ready_at,
        )

    def _enqueue_reconcile_full(self, event: MonitorEvent, ready_at: float) -> None:
        reconcile_keys = [k for k in self._pending if k[0] == "reconcile"]
        for k in reconcile_keys:
            self._pending.pop(k, None)
        self._put(
            ("reconcile_full", "*"),
            replace(
                event,
                event_type=EventType.RECONCILE_FULL,
                dest_path=None,
                is_directory=True,
            ),
            ready_at,
        )

    # ------------------------------------------------------------------
    # Popping, in-flight isolation, and retry scheduling
    # ------------------------------------------------------------------

    def _event_lock_keys(self, entry: _PendingEntry) -> set[tuple[str, str]]:
        keys = {entry.key}
        if entry.event.event_type in (EventType.FILE_MOVED, EventType.DIR_MOVED):
            kind = entry.key[0]
            keys.add((kind, self._norm_key(entry.event.path)))
        return keys

    def _pop_ready_locked(self, now: float) -> MonitorEvent | None:
        best_entry: _PendingEntry | None = None
        for entry in self._pending.values():
            if entry.ready_at > now:
                continue
            lock_keys = self._event_lock_keys(entry)
            if lock_keys & self._in_flight:
                continue
            if best_entry is None or (entry.ready_at, entry.seq) < (
                best_entry.ready_at,
                best_entry.seq,
            ):
                best_entry = entry

        if best_entry is None:
            return None

        del self._pending[best_entry.key]
        lock_keys = self._event_lock_keys(best_entry)
        self._in_flight.update(lock_keys)
        self._in_flight_by_event[id(best_entry.event)] = lock_keys
        return best_entry.event

    def pop_ready(self) -> MonitorEvent | None:
        """Pop the next debounced, non-overlapping event if ready, else ``None``."""
        with self._cond:
            return self._pop_ready_locked(self._clock())

    def wait_and_pop(self, timeout: float | None = None) -> MonitorEvent | None:
        """Block efficiently until an event becomes ready, timeout elapses, or closed."""
        deadline = None if timeout is None else self._clock() + max(0.0, timeout)

        with self._cond:
            while True:
                if self._closed:
                    return None

                now = self._clock()
                ready = self._pop_ready_locked(now)
                if ready is not None:
                    return ready

                eligible_times = [
                    entry.ready_at
                    for entry in self._pending.values()
                    if not (self._event_lock_keys(entry) & self._in_flight)
                ]

                wait_for: float | None = None
                if eligible_times:
                    wait_for = max(0.0, min(eligible_times) - now)

                if deadline is not None:
                    remaining = deadline - now
                    if remaining <= 0:
                        return None
                    wait_for = remaining if wait_for is None else min(wait_for, remaining)

                self._cond.wait(timeout=wait_for)

    def mark_done(self, event: MonitorEvent) -> None:
        """Release the in-flight guard after the worker finishes ``event``."""
        with self._cond:
            lock_keys = self._in_flight_by_event.pop(id(event), set())
            if lock_keys:
                self._in_flight.difference_update(lock_keys)
            self._notify()

    def requeue_retry(
        self,
        event: MonitorEvent,
        *,
        delay_seconds: float,
        max_retries: int,
    ) -> bool:
        """Schedule a failed event for retry if attempts remain and not superseded."""
        if event.attempt >= max_retries:
            return False

        with self._cond:
            if self._closed:
                return False

            retry_event = replace(event, attempt=event.attempt + 1)
            now = self._clock()
            ready_at = now + max(0.0, float(delay_seconds))
            etype = retry_event.event_type

            if etype == EventType.RECONCILE_FULL:
                key = ("reconcile_full", "*")
            elif etype == EventType.RECONCILE_DIR:
                key = ("reconcile", self._norm_key(retry_event.path))
            elif etype.is_directory_event:
                target = retry_event.dest_path or retry_event.path
                key = ("dir", self._norm_key(target))
            else:
                target = retry_event.dest_path or retry_event.path
                key = ("file", self._norm_key(target))

            # Do not overwrite if a newer event already arrived for the same key.
            if key not in self._pending:
                self._put(key, retry_event, ready_at)
                self._notify()
            return True

    def pending_count(self) -> int:
        with self._cond:
            return len(self._pending)

    def next_ready_delay(self) -> float | None:
        """Return seconds until the next eligible pending item is ready, or None."""
        with self._cond:
            eligible_times = [
                entry.ready_at
                for entry in self._pending.values()
                if not (self._event_lock_keys(entry) & self._in_flight)
            ]
            if not eligible_times:
                return None
            return max(0.0, min(eligible_times) - self._clock())

    def in_flight_count(self) -> int:
        with self._cond:
            return len(self._in_flight_by_event)

    def snapshot_pending(self) -> list[MonitorEvent]:
        with self._cond:
            return [entry.event for entry in self._pending.values()]

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._notify()

    def is_closed(self) -> bool:
        with self._cond:
            return self._closed

