from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from enum import Enum
import threading
import time
from typing import Callable

from app.config import MONITOR_DEBOUNCE_SECONDS
from app.monitoring.events import EventType, MonitorEvent
from app.monitoring.path_validator import PathValidator, normalize_path_key


class DesiredState(str, Enum):
    """Authoritative latest desired index outcome for a normalized path."""

    PRESENT = "PRESENT"
    DELETED = "DELETED"
    UNKNOWN = "UNKNOWN"


class EntryStatus(str, Enum):
    """Lifecycle state of a path entry in the desired-state ledger."""

    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    CLEAN = "CLEAN"


@dataclass
class LedgerEntry:
    """Authoritative desired-state record for ``(root_generation, path_key)``."""

    key: tuple[int, str]
    path: str
    desired_state: DesiredState
    latest_seq: int
    content_seq: int = 0
    path_seq: int = 0
    live_seq: int = 0
    status: EntryStatus = EntryStatus.PENDING
    processing_seq: int | None = None
    queued: bool = False
    committing: bool = False
    exhausted: bool = False
    retry_after: float | None = None
    attempt: int = 0
    last_error: str | None = None
    last_error_at: float | None = None
    failed_seq: int | None = None
    reason: str | None = None
    source: str = "watchdog"
    last_event_type: EventType = EventType.FILE_MODIFIED
    source_path: str | None = None
    event_root_generation: int | None = None
    move_id: int | None = None
    move_role: str | None = None  # "src" | "dest" | None
    peer_key: tuple[int, str] | None = None
    origin_dir_key: tuple[int, str] | None = None
    origin_dir_seq: int | None = None
    timestamp: float = 0.0

    def to_event(self) -> MonitorEvent:
        root_gen = self.event_root_generation
        if self.desired_state == DesiredState.DELETED:
            return MonitorEvent(
                event_type=EventType.FILE_DELETED,
                path=self.path,
                dest_path=None,
                is_directory=False,
                timestamp=self.timestamp,
                source=self.source,
                reason=self.reason,
                attempt=self.attempt,
                root_generation=root_gen,
            )
        if self.last_event_type == EventType.FILE_MOVED and self.source_path:
            return MonitorEvent(
                event_type=EventType.FILE_MOVED,
                path=self.source_path,
                dest_path=self.path,
                is_directory=False,
                timestamp=self.timestamp,
                source=self.source,
                reason=self.reason,
                attempt=self.attempt,
                root_generation=root_gen,
            )
        etype = (
            EventType.FILE_CREATED
            if self.last_event_type == EventType.FILE_CREATED
            else EventType.FILE_MODIFIED
        )
        return MonitorEvent(
            event_type=etype,
            path=self.path,
            dest_path=None,
            is_directory=False,
            timestamp=self.timestamp,
            source=self.source,
            reason=self.reason,
            attempt=self.attempt,
            root_generation=root_gen,
        )


@dataclass
class DirLedgerEntry:
    """Versioned directory operation state used to invalidate stale expansions."""

    key: tuple[int, str]
    path: str
    event_type: EventType
    latest_seq: int
    live_seq: int = 0
    dest_path: str | None = None
    orig_src_dir: str | None = None
    status: EntryStatus = EntryStatus.PENDING
    processing_seq: int | None = None
    queued: bool = False
    exhausted: bool = False
    retry_after: float | None = None
    attempt: int = 0
    reason: str | None = None
    source: str = "watchdog"
    timestamp: float = 0.0

    def to_event(self) -> MonitorEvent:
        root_gen = self.key[0]
        if self.event_type == EventType.DIR_MOVED and self.dest_path:
            return MonitorEvent(
                event_type=EventType.DIR_MOVED,
                path=self.orig_src_dir or self.path,
                dest_path=self.dest_path,
                is_directory=True,
                timestamp=self.timestamp,
                source=self.source,
                reason=self.reason,
                attempt=self.attempt,
                root_generation=root_gen,
            )
        return MonitorEvent(
            event_type=self.event_type,
            path=self.path,
            dest_path=None,
            is_directory=True,
            timestamp=self.timestamp,
            source=self.source,
            reason=self.reason,
            attempt=self.attempt,
            root_generation=root_gen,
        )


@dataclass
class _ControlEntry:
    key: tuple[str, str]
    event: MonitorEvent
    seq: int
    retry_after: float | None = None


@dataclass(frozen=True)
class ClaimedWork:
    """Snapshot of a single claimed unit of work handed to the indexing worker."""

    kind: str  # "file" | "dir" | "control"
    key: tuple
    claimed_seq: int
    event: MonitorEvent
    desired_state: DesiredState | None = None
    peer_key: tuple[int, str] | None = None
    peer_claimed_seq: int | None = None
    move_id: int | None = None
    origin_dir_key: tuple[int, str] | None = None
    origin_dir_seq: int | None = None
    orig_src_dir: str | None = None


class LedgerPublicationGuard:
    """``PublicationGuard`` bound to one claimed ledger entry (leaf lock only)."""

    def __init__(
        self,
        ledger: CoalescingEventQueue,
        claimed: ClaimedWork,
    ):
        self._ledger = ledger
        self._claimed = claimed
        self._committing = False

    def begin_commit(self) -> bool:
        if self._claimed.kind != "file":
            return True
        ok = self._ledger.begin_commit(
            self._claimed.key,
            self._claimed.claimed_seq,
            expected_state=self._claimed.desired_state,
            peer_key=self._claimed.peer_key,
            peer_seq=self._claimed.peer_claimed_seq,
        )
        self._committing = ok
        return ok

    def abort_commit(self) -> None:
        if self._claimed.kind != "file" or not self._committing:
            return
        self._ledger.abort_commit(
            self._claimed.key,
            self._claimed.claimed_seq,
            peer_key=self._claimed.peer_key,
        )
        self._committing = False


class CoalescingEventQueue:
    """Path-based desired-state ledger and deduplicated single-worker work queue.

    Invariants maintained under ``self._cond`` (strict leaf lock; no disk/DB I/O):
    - Every file entry is keyed by ``(root_generation, normalized_path_key)``.
    - Each path has at most ONE active ``PROCESSING`` operation and at most ONE
      waiting entry in ``_ready_queue`` (``entry.queued``).
    - Ordinary event intake has zero fixed-time debouncing; ``retry_after`` is
      used solely for transient locked/failed-file retry backoff.
    - ``CREATE -> DELETE`` preserves ``desired_state = DELETED``.
    - ``_hold_live_dispatch`` pauses live-event consumption while keeping event
      capture and ledger updates fully active.
    """

    def __init__(
        self,
        debounce_seconds: float = MONITOR_DEBOUNCE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        validator: PathValidator | None = None,
    ):
        # Accepted for backward compatibility; ordinary event intake never debounces.
        _ = debounce_seconds
        self.debounce_seconds = 0.0
        self._clock = clock
        self._validator = validator if validator is not None else PathValidator()

        self._cond = threading.Condition()
        self._seq = 0
        self._move_seq = 0

        self._file_ledger: dict[tuple[int, str], LedgerEntry] = {}
        self._ready_queue: deque[tuple[int, str]] = deque()
        self._ready_set: set[tuple[int, str]] = set()

        self._dir_ledger: dict[tuple[int, str], DirLedgerEntry] = {}
        self._dir_ready_queue: deque[tuple[int, str]] = deque()
        self._dir_ready_set: set[tuple[int, str]] = set()

        self._control_pending: dict[tuple[str, str], _ControlEntry] = {}

        self._in_flight_keys: set[tuple] = set()
        self._in_flight_by_event: dict[int, ClaimedWork] = {}

        self._closed = False
        self._paused_for_recovery = False
        self._hold_live_dispatch = False
        self._active_generation: int | None = None
        self._on_notify: Callable[[], None] | None = None

    def set_notify_callback(self, callback: Callable[[], None] | None) -> None:
        with self._cond:
            self._on_notify = callback

    def _notify(self) -> None:
        self._cond.notify_all()
        if self._on_notify is not None:
            self._on_notify()

    # ------------------------------------------------------------------
    # Normalization helpers (centralized, no disk I/O)
    # ------------------------------------------------------------------

    def _norm_path(self, raw_path: str) -> str:
        norm = self._validator.canonical_path_str(raw_path)
        if norm is not None:
            return norm
        import os

        return os.path.normpath(os.path.abspath(str(raw_path)))

    def _norm_key(self, raw_path: str) -> str:
        return self._validator.path_key(raw_path)

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _next_move_id(self) -> int:
        self._move_seq += 1
        return self._move_seq

    def _effective_gen(self, event_gen: int | None) -> int:
        if event_gen is not None:
            return int(event_gen)
        if self._active_generation is not None:
            return int(self._active_generation)
        return 0

    def _unqueue_file_locked(self, entry: LedgerEntry) -> None:
        if entry.queued or entry.key in self._ready_set:
            entry.queued = False
            self._ready_set.discard(entry.key)
            self._ready_queue = deque(k for k in self._ready_queue if k != entry.key)

    def _unqueue_dir_locked(self, entry: DirLedgerEntry) -> None:
        if entry.queued or entry.key in self._dir_ready_set:
            entry.queued = False
            self._dir_ready_set.discard(entry.key)
            self._dir_ready_queue = deque(
                k for k in self._dir_ready_queue if k != entry.key
            )

    def _enqueue_file_key_locked(self, entry: LedgerEntry) -> None:
        if entry.status == EntryStatus.PROCESSING:
            return
        entry.status = EntryStatus.PENDING
        if not entry.queued and entry.key not in self._ready_set:
            entry.queued = True
            self._ready_set.add(entry.key)
            self._ready_queue.append(entry.key)

    def _enqueue_dir_key_locked(self, entry: DirLedgerEntry) -> None:
        if entry.status == EntryStatus.PROCESSING:
            return
        entry.status = EntryStatus.PENDING
        if not entry.queued and entry.key not in self._dir_ready_set:
            entry.queued = True
            self._dir_ready_set.add(entry.key)
            self._dir_ready_queue.append(entry.key)

    def _is_origin_dir_stale_locked(self, entry: LedgerEntry) -> bool:
        if entry.origin_dir_key is None or entry.origin_dir_seq is None:
            return False
        d_entry = self._dir_ledger.get(entry.origin_dir_key)
        if d_entry is None:
            return False
        return d_entry.latest_seq != entry.origin_dir_seq

    # ------------------------------------------------------------------
    # Startup dispatch gate & baseline capture
    # ------------------------------------------------------------------

    def set_hold_live_dispatch(self, held: bool) -> None:
        """Hold or release live-event consumption without stopping event capture."""
        with self._cond:
            self._hold_live_dispatch = bool(held)
            self._notify()

    def is_live_dispatch_held(self) -> bool:
        with self._cond:
            return self._hold_live_dispatch

    def capture_baseline_seq(self) -> int:
        """Atomically capture current monotonic sequence before Watchdog starts."""
        with self._cond:
            return self._seq

    def has_newer_live_event(
        self,
        path: str,
        baseline_seq: int,
        *,
        root_generation: int | None = None,
    ) -> bool:
        with self._cond:
            gen = self._effective_gen(root_generation)
            key = (gen, self._norm_key(path))
            entry = self._file_ledger.get(key)
            return entry is not None and entry.live_seq > int(baseline_seq)

    def get_live_state_snapshot(
        self,
        path: str,
        baseline_seq: int,
        *,
        root_generation: int | None = None,
    ) -> tuple[bool, DesiredState | None, int]:
        """Return ``(is_newer, desired_state, live_seq)`` for ``path`` vs ``baseline_seq``."""
        with self._cond:
            gen = self._effective_gen(root_generation)
            key = (gen, self._norm_key(path))
            entry = self._file_ledger.get(key)
            if entry is None:
                return False, None, 0
            return entry.live_seq > int(baseline_seq), entry.desired_state, entry.live_seq

    def get_dir_latest_seq(
        self,
        dir_path: str,
        *,
        root_generation: int | None = None,
    ) -> int:
        with self._cond:
            gen = self._effective_gen(root_generation)
            entry = self._dir_ledger.get((gen, self._norm_key(dir_path)))
            return entry.latest_seq if entry is not None else 0

    def is_dir_seq_current(
        self,
        dir_key: tuple[int, str],
        expected_seq: int,
    ) -> bool:
        with self._cond:
            entry = self._dir_ledger.get(dir_key)
            return entry is not None and entry.latest_seq == int(expected_seq)

    # ------------------------------------------------------------------
    # Recovery & generation isolation
    # ------------------------------------------------------------------

    def set_active_generation(self, generation: int) -> None:
        """Allow Watchdog enqueueing for ``generation`` and drop older/unscoped pending items."""
        with self._cond:
            self._active_generation = int(generation)
            self._paused_for_recovery = False
            self._drop_other_generations_locked(self._active_generation)
            self._notify()

    def _drop_other_generations_locked(self, active_gen: int) -> int:
        dropped = 0
        for k in list(self._file_ledger.keys()):
            if k[0] != active_gen:
                entry = self._file_ledger[k]
                if entry.status != EntryStatus.PROCESSING:
                    if entry.queued:
                        dropped += 1
                    self._ready_set.discard(k)
                    del self._file_ledger[k]
        self._ready_queue = deque(k for k in self._ready_queue if k in self._ready_set)

        for k in list(self._dir_ledger.keys()):
            if k[0] != active_gen:
                d_entry = self._dir_ledger[k]
                if d_entry.status != EntryStatus.PROCESSING:
                    if d_entry.queued:
                        dropped += 1
                    self._dir_ready_set.discard(k)
                    del self._dir_ledger[k]
        self._dir_ready_queue = deque(
            k for k in self._dir_ready_queue if k in self._dir_ready_set
        )

        for k in list(self._control_pending.keys()):
            ev = self._control_pending[k].event
            if ev.root_generation is None or ev.root_generation != active_gen:
                del self._control_pending[k]
                dropped += 1
        return dropped

    def get_active_generation(self) -> int | None:
        with self._cond:
            return self._active_generation

    def enter_recovery(self, new_generation: int | None = None) -> int:
        """Pause new Watchdog admissions and discard pending old-root Watchdog events."""
        with self._cond:
            self._paused_for_recovery = True
            if new_generation is not None:
                self._active_generation = int(new_generation)
            dropped = len(self._ready_set) + len(self._dir_ready_set) + len(self._control_pending)
            self._ready_queue.clear()
            self._ready_set.clear()
            self._dir_ready_queue.clear()
            self._dir_ready_set.clear()
            self._control_pending.clear()
            for k in list(self._file_ledger.keys()):
                if self._file_ledger[k].status != EntryStatus.PROCESSING:
                    del self._file_ledger[k]
            for k in list(self._dir_ledger.keys()):
                if self._dir_ledger[k].status != EntryStatus.PROCESSING:
                    del self._dir_ledger[k]
            self._notify()
            return dropped

    def resume_after_recovery(self, generation: int | None = None) -> None:
        with self._cond:
            if generation is not None:
                self._active_generation = int(generation)
            self._paused_for_recovery = False
            self._notify()

    def is_paused_for_recovery(self) -> bool:
        with self._cond:
            return self._paused_for_recovery

    def wait_for_in_flight(self, timeout: float = 5.0) -> bool:
        deadline = self._clock() + max(0.0, float(timeout))
        with self._cond:
            while self._in_flight_by_event:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    # ------------------------------------------------------------------
    # Event admission & desired-state transitions
    # ------------------------------------------------------------------

    def enqueue(
        self,
        event: MonitorEvent,
        *,
        delay_override: float | None = None,
        origin_dir_key: tuple[int, str] | None = None,
        origin_dir_seq: int | None = None,
    ) -> int | None:
        """Accept a normalized event into the desired-state ledger.

        Returns the assigned sequence number, or ``None`` if dropped due to
        closure, recovery pause, or generation mismatch.
        """
        with self._cond:
            if self._closed or self._paused_for_recovery:
                return None
            if self._active_generation is not None and (
                event.root_generation is None
                or event.root_generation != self._active_generation
            ):
                return None

            # Ignore stale child events emitted by an already-superseded directory expansion.
            if origin_dir_key is not None and origin_dir_seq is not None:
                d_entry = self._dir_ledger.get(origin_dir_key)
                if d_entry is not None and d_entry.latest_seq != origin_dir_seq:
                    return None

            # Ordinary intake uses zero debounce; delay_override applies only to explicit retries.
            retry_after = (
                self._clock() + max(0.0, float(delay_override))
                if delay_override is not None and delay_override > 0
                else None
            )

            etype = event.event_type
            if etype == EventType.RECONCILE_FULL:
                seq = self._enqueue_reconcile_full_locked(event, retry_after)
            elif etype == EventType.RECONCILE_DIR:
                seq = self._enqueue_reconcile_dir_locked(event, retry_after)
            elif etype.is_directory_event:
                seq = self._enqueue_directory_locked(event, retry_after)
            else:
                seq = self._enqueue_file_locked(
                    event,
                    retry_after,
                    origin_dir_key=origin_dir_key,
                    origin_dir_seq=origin_dir_seq,
                )

            self._notify()
            return seq

    def _get_or_create_file_locked(
        self,
        key: tuple[int, str],
        path: str,
        timestamp: float,
    ) -> LedgerEntry:
        entry = self._file_ledger.get(key)
        if entry is None:
            entry = LedgerEntry(
                key=key,
                path=path,
                desired_state=DesiredState.PRESENT,
                latest_seq=0,
                status=EntryStatus.CLEAN,
                timestamp=timestamp,
            )
            self._file_ledger[key] = entry
        return entry

    def _unlink_move_pair_locked(self, entry: LedgerEntry) -> None:
        was_dest = entry.move_role == "dest"
        if entry.peer_key is not None:
            peer = self._file_ledger.get(entry.peer_key)
            if peer is not None and peer.move_id == entry.move_id:
                peer.move_id = None
                peer.move_role = None
                peer.peer_key = None
                if peer.desired_state == DesiredState.PRESENT:
                    peer.source_path = None
                elif (
                    was_dest
                    and peer.desired_state == DesiredState.DELETED
                    and not peer.queued
                    and peer.status != EntryStatus.PROCESSING
                    and not self._closed
                    and not self._paused_for_recovery
                ):
                    self._enqueue_file_key_locked(peer)
        entry.move_id = None
        entry.move_role = None
        entry.peer_key = None

    def _enqueue_file_locked(
        self,
        event: MonitorEvent,
        retry_after: float | None,
        *,
        origin_dir_key: tuple[int, str] | None = None,
        origin_dir_seq: int | None = None,
    ) -> int:
        etype = event.event_type
        gen = self._effective_gen(event.root_generation)
        path = self._norm_path(event.path)
        key = (gen, self._norm_key(path))
        is_live = event.source != "reconciler" and origin_dir_seq is None

        # Never let a delayed directory-expansion child overwrite a newer live file event.
        if not is_live and origin_dir_seq is not None:
            if etype == EventType.FILE_MOVED and event.dest_path:
                dest_norm_check = self._norm_path(event.dest_path)
                dest_key_check = (gen, self._norm_key(dest_norm_check))
                dest_existing = self._file_ledger.get(dest_key_check)
                if dest_existing is not None and dest_existing.live_seq > origin_dir_seq:
                    return dest_existing.latest_seq
                src_existing = self._file_ledger.get(key)
                if src_existing is not None and src_existing.live_seq > origin_dir_seq:
                    # Preserve the newer live source event while still indexing the destination.
                    etype = EventType.FILE_CREATED
                    path = dest_norm_check
                    key = dest_key_check
            else:
                existing = self._file_ledger.get(key)
                if existing is not None and existing.live_seq > origin_dir_seq:
                    return existing.latest_seq

        seq = self._next_seq()

        if etype in (EventType.FILE_CREATED, EventType.FILE_MODIFIED):
            entry = self._get_or_create_file_locked(key, path, event.timestamp)
            # Keep FILE_MOVED only if destination has a live modify arriving right after move.
            preserve_move = (
                etype == EventType.FILE_MODIFIED
                and entry.last_event_type == EventType.FILE_MOVED
                and entry.desired_state == DesiredState.PRESENT
                and entry.source_path is not None
                and entry.status == EntryStatus.PENDING
            )
            if entry.move_id is not None and not preserve_move:
                self._unlink_move_pair_locked(entry)
            entry.path = path
            entry.desired_state = DesiredState.PRESENT
            entry.latest_seq = seq
            entry.content_seq = seq
            if is_live:
                entry.live_seq = seq
                entry.origin_dir_key = None
                entry.origin_dir_seq = None
            elif origin_dir_seq is not None:
                entry.origin_dir_key = origin_dir_key
                entry.origin_dir_seq = origin_dir_seq
            entry.exhausted = False
            entry.attempt = int(event.attempt)
            entry.retry_after = retry_after
            entry.reason = event.reason
            entry.source = event.source
            entry.event_root_generation = event.root_generation
            entry.timestamp = event.timestamp
            if not preserve_move:
                entry.last_event_type = (
                    EventType.FILE_CREATED
                    if (
                        (
                            etype == EventType.FILE_CREATED
                            and entry.last_event_type != EventType.FILE_DELETED
                        )
                        or (
                            etype == EventType.FILE_MODIFIED
                            and entry.last_event_type == EventType.FILE_CREATED
                            and entry.status == EntryStatus.PENDING
                        )
                    )
                    else EventType.FILE_MODIFIED
                )
                entry.source_path = None
            self._enqueue_file_key_locked(entry)
            return seq

        if etype == EventType.FILE_DELETED:
            entry = self._get_or_create_file_locked(key, path, event.timestamp)
            # If deleting the destination of a pending/unprocessed move, unlink source
            # so the original indexed source path is still deleted!
            if entry.move_role == "dest" and entry.peer_key is not None:
                src_entry = self._file_ledger.get(entry.peer_key)
                if src_entry is not None and src_entry.move_id == entry.move_id:
                    src_entry.move_id = None
                    src_entry.move_role = None
                    src_entry.peer_key = None
                    src_entry.desired_state = DesiredState.DELETED
                    src_entry.latest_seq = seq
                    src_entry.content_seq = seq
                    if is_live:
                        src_entry.live_seq = seq
                        src_entry.origin_dir_key = None
                        src_entry.origin_dir_seq = None
                    src_entry.exhausted = False
                    src_entry.attempt = 0
                    src_entry.retry_after = retry_after
                    src_entry.last_event_type = EventType.FILE_DELETED
                    src_entry.source_path = None
                    src_entry.source = event.source
                    src_entry.timestamp = event.timestamp
                    self._enqueue_file_key_locked(src_entry)
                entry.move_id = None
                entry.move_role = None
                entry.peer_key = None
            elif entry.move_id is not None:
                self._unlink_move_pair_locked(entry)

            # CREATE -> DELETE explicitly preserves DELETED (never dropped!).
            entry.path = path
            entry.desired_state = DesiredState.DELETED
            entry.latest_seq = seq
            entry.content_seq = seq
            if is_live:
                entry.live_seq = seq
                entry.origin_dir_key = None
                entry.origin_dir_seq = None
            elif origin_dir_seq is not None:
                entry.origin_dir_key = origin_dir_key
                entry.origin_dir_seq = origin_dir_seq
            entry.exhausted = False
            entry.attempt = int(event.attempt)
            entry.retry_after = retry_after
            entry.reason = event.reason
            entry.source = event.source
            entry.event_root_generation = event.root_generation
            entry.source_path = None
            entry.last_event_type = EventType.FILE_DELETED
            entry.timestamp = event.timestamp
            self._enqueue_file_key_locked(entry)
            return seq

        if etype == EventType.FILE_MOVED:
            if not event.dest_path:
                raise ValueError("FILE_MOVED event requires dest_path.")
            dest_path = self._norm_path(event.dest_path)
            dest_key = (gen, self._norm_key(dest_path))

            # Case-only rename on Windows (e.g. notes.txt -> Notes.txt).
            if key == dest_key:
                entry = self._get_or_create_file_locked(dest_key, dest_path, event.timestamp)
                old_path = entry.source_path or path
                entry.path = dest_path
                entry.source_path = old_path
                entry.desired_state = DesiredState.PRESENT
                entry.latest_seq = seq
                entry.path_seq = seq
                if is_live:
                    entry.live_seq = seq
                    entry.origin_dir_key = None
                    entry.origin_dir_seq = None
                elif origin_dir_seq is not None:
                    entry.origin_dir_key = origin_dir_key
                    entry.origin_dir_seq = origin_dir_seq
                entry.exhausted = False
                entry.attempt = int(event.attempt)
                entry.retry_after = retry_after
                entry.reason = event.reason
                entry.source = event.source
                entry.event_root_generation = event.root_generation
                entry.last_event_type = EventType.FILE_MOVED
                entry.timestamp = event.timestamp
                self._enqueue_file_key_locked(entry)
                return seq

            src_entry = self._get_or_create_file_locked(key, path, event.timestamp)
            dest_entry = self._get_or_create_file_locked(dest_key, dest_path, event.timestamp)

            # Determine chained move source (A -> B followed by B -> C preserves orig_src=A).
            orig_src_entry = src_entry
            if (
                src_entry.move_role == "dest"
                and src_entry.peer_key is not None
                and src_entry.status == EntryStatus.PENDING
            ):
                prev_src = self._file_ledger.get(src_entry.peer_key)
                if prev_src is not None and prev_src.move_id == src_entry.move_id:
                    orig_src_entry = prev_src
                    move_id = src_entry.move_id or self._next_move_id()
                    # Intermediate B becomes DELETED with no move link.
                    src_entry.move_id = None
                    src_entry.move_role = None
                    src_entry.peer_key = None
                    src_entry.desired_state = DesiredState.DELETED
                    src_entry.latest_seq = seq
                    src_entry.path_seq = seq
                    if is_live:
                        src_entry.live_seq = seq
                        src_entry.origin_dir_key = None
                        src_entry.origin_dir_seq = None
                    src_entry.source_path = None
                    src_entry.last_event_type = EventType.FILE_DELETED
                    src_entry.exhausted = False
                    src_entry.attempt = 0
                    src_entry.retry_after = None
                    src_entry.timestamp = event.timestamp
                    # Drop B from ready queue cleanly; C now drives A -> C.
                    self._unqueue_file_locked(src_entry)
                else:
                    move_id = self._next_move_id()
            else:
                move_id = self._next_move_id()

            if orig_src_entry.move_id is not None and orig_src_entry.move_id != move_id:
                self._unlink_move_pair_locked(orig_src_entry)
            if dest_entry.move_id is not None and dest_entry.move_id != move_id:
                self._unlink_move_pair_locked(dest_entry)

            # Update source ledger record as linked DELETED (driven by destination B/C).
            orig_src_entry.desired_state = DesiredState.DELETED
            orig_src_entry.latest_seq = seq
            orig_src_entry.path_seq = seq
            if is_live:
                orig_src_entry.live_seq = seq
                orig_src_entry.origin_dir_key = None
                orig_src_entry.origin_dir_seq = None
            elif origin_dir_seq is not None:
                orig_src_entry.origin_dir_key = origin_dir_key
                orig_src_entry.origin_dir_seq = origin_dir_seq
            orig_src_entry.exhausted = False
            orig_src_entry.attempt = 0
            orig_src_entry.retry_after = None
            orig_src_entry.move_id = move_id
            orig_src_entry.move_role = "src"
            orig_src_entry.peer_key = dest_key
            orig_src_entry.last_event_type = EventType.FILE_DELETED
            orig_src_entry.source_path = None
            orig_src_entry.source = event.source
            orig_src_entry.event_root_generation = event.root_generation
            orig_src_entry.timestamp = event.timestamp
            # Remove linked source from ready queue so it does not delete before dest reuses it.
            self._unqueue_file_locked(orig_src_entry)
            if orig_src_entry.status != EntryStatus.PROCESSING:
                orig_src_entry.status = EntryStatus.PENDING

            # Update destination ledger record as linked PRESENT driving the coordinated move.
            dest_entry.path = dest_path
            dest_entry.source_path = orig_src_entry.path
            dest_entry.desired_state = DesiredState.PRESENT
            dest_entry.latest_seq = seq
            dest_entry.path_seq = seq
            if is_live:
                dest_entry.live_seq = seq
                dest_entry.origin_dir_key = None
                dest_entry.origin_dir_seq = None
            elif origin_dir_seq is not None:
                dest_entry.origin_dir_key = origin_dir_key
                dest_entry.origin_dir_seq = origin_dir_seq
            dest_entry.exhausted = False
            dest_entry.attempt = int(event.attempt)
            dest_entry.retry_after = retry_after
            dest_entry.reason = event.reason
            dest_entry.source = event.source
            dest_entry.event_root_generation = event.root_generation
            dest_entry.move_id = move_id
            dest_entry.move_role = "dest"
            dest_entry.peer_key = orig_src_entry.key
            dest_entry.last_event_type = EventType.FILE_MOVED
            dest_entry.timestamp = event.timestamp
            self._enqueue_file_key_locked(dest_entry)
            return seq

        return seq

    def _retarget_expanded_children_on_dir_delete_locked(
        self,
        gen: int,
        dir_path: str,
        dir_key: tuple[int, str],
        dir_seq: int,
        timestamp: float,
    ) -> None:
        """Invalidate pending directory-expanded children under a deleted directory."""
        for entry in list(self._file_ledger.values()):
            if entry.key[0] != gen or entry.origin_dir_seq is None:
                continue
            if not self._validator.is_within_directory(entry.path, dir_path):
                continue
            if entry.move_role == "dest" and entry.peer_key is not None:
                src_entry = self._file_ledger.get(entry.peer_key)
                if src_entry is not None and src_entry.move_id == entry.move_id:
                    src_entry.move_id = None
                    src_entry.move_role = None
                    src_entry.peer_key = None
                    src_entry.desired_state = DesiredState.DELETED
                    src_entry.latest_seq = self._next_seq()
                    if self._validator.is_within_directory(src_entry.path, dir_path):
                        src_entry.origin_dir_key = dir_key
                        src_entry.origin_dir_seq = dir_seq
                    else:
                        src_entry.origin_dir_key = None
                        src_entry.origin_dir_seq = None
                    src_entry.last_event_type = EventType.FILE_DELETED
                    src_entry.exhausted = False
                    src_entry.attempt = 0
                    src_entry.retry_after = None
                    src_entry.timestamp = timestamp
                    self._enqueue_file_key_locked(src_entry)
                entry.move_id = None
                entry.move_role = None
                entry.peer_key = None
            entry.desired_state = DesiredState.DELETED
            entry.latest_seq = self._next_seq()
            entry.origin_dir_key = dir_key
            entry.origin_dir_seq = dir_seq
            entry.last_event_type = EventType.FILE_DELETED
            entry.source_path = None
            entry.exhausted = False
            entry.attempt = 0
            entry.retry_after = None
            entry.timestamp = timestamp
            self._enqueue_file_key_locked(entry)

    def _enqueue_directory_locked(
        self,
        event: MonitorEvent,
        retry_after: float | None,
    ) -> int:
        etype = event.event_type
        gen = self._effective_gen(event.root_generation)
        path = self._norm_path(event.path)
        key = (gen, self._norm_key(path))
        is_live = event.source != "reconciler"
        seq = self._next_seq()

        if etype == EventType.DIR_CREATED:
            d_entry = self._dir_ledger.get(key)
            if d_entry is None:
                d_entry = DirLedgerEntry(
                    key=key,
                    path=path,
                    event_type=EventType.DIR_CREATED,
                    latest_seq=seq,
                    live_seq=seq if is_live else 0,
                    status=EntryStatus.PENDING,
                    source=event.source,
                    reason=event.reason,
                    retry_after=retry_after,
                    timestamp=event.timestamp,
                )
                self._dir_ledger[key] = d_entry
            else:
                d_entry.path = path
                d_entry.event_type = (
                    EventType.RECONCILE_DIR
                    if d_entry.event_type == EventType.DIR_DELETED
                    else EventType.DIR_CREATED
                )
                d_entry.latest_seq = seq
                if is_live:
                    d_entry.live_seq = seq
                d_entry.dest_path = None
                d_entry.orig_src_dir = None
                d_entry.exhausted = False
                d_entry.attempt = 0
                d_entry.retry_after = retry_after
                d_entry.reason = event.reason
                d_entry.source = event.source
                d_entry.timestamp = event.timestamp
            self._enqueue_dir_key_locked(d_entry)
            return seq

        if etype == EventType.DIR_DELETED:
            # Advance latest_seq on this dir AND any nested dir entry whose active target
            # lies under it (for pending DIR_MOVED, that target is dest_path, not orig_src).
            orphaned_move_srcs: list[str] = []
            for dk, existing_dir in list(self._dir_ledger.items()):
                if dk[0] != gen or dk == key:
                    continue
                target_dir = existing_dir.dest_path or existing_dir.path
                if self._validator.is_within_directory(target_dir, path):
                    if (
                        existing_dir.event_type == EventType.DIR_MOVED
                        and existing_dir.orig_src_dir
                        and not self._validator.is_within_directory(
                            existing_dir.orig_src_dir, path
                        )
                    ):
                        orphaned_move_srcs.append(existing_dir.orig_src_dir)
                    existing_dir.latest_seq = seq
                    if is_live:
                        existing_dir.live_seq = seq
                    existing_dir.orig_src_dir = None
                    self._unqueue_dir_locked(existing_dir)
                    if existing_dir.status != EntryStatus.PROCESSING:
                        existing_dir.status = EntryStatus.CLEAN

            d_entry = self._dir_ledger.get(key)
            if d_entry is None:
                d_entry = DirLedgerEntry(
                    key=key,
                    path=path,
                    event_type=EventType.DIR_DELETED,
                    latest_seq=seq,
                    live_seq=seq if is_live else 0,
                    status=EntryStatus.PENDING,
                    source=event.source,
                    reason=event.reason,
                    retry_after=retry_after,
                    timestamp=event.timestamp,
                )
                self._dir_ledger[key] = d_entry
            else:
                # Preserve original source if deleting the destination of an unexpanded move!
                prior_orig = d_entry.orig_src_dir if d_entry.event_type == EventType.DIR_MOVED else None
                d_entry.path = path
                d_entry.event_type = EventType.DIR_DELETED
                d_entry.latest_seq = seq
                if is_live:
                    d_entry.live_seq = seq
                d_entry.dest_path = None
                d_entry.orig_src_dir = prior_orig
                d_entry.exhausted = False
                d_entry.attempt = 0
                d_entry.retry_after = retry_after
                d_entry.reason = event.reason
                d_entry.source = event.source
                d_entry.timestamp = event.timestamp

            self._retarget_expanded_children_on_dir_delete_locked(
                gen, path, key, seq, event.timestamp
            )
            self._enqueue_dir_key_locked(d_entry)
            for orphan_src in orphaned_move_srcs:
                self._enqueue_directory_locked(
                    MonitorEvent(
                        event_type=EventType.DIR_DELETED,
                        path=orphan_src,
                        is_directory=True,
                        timestamp=event.timestamp,
                        source=event.source,
                        reason=event.reason,
                        root_generation=event.root_generation,
                    ),
                    retry_after,
                )
            return seq

        if etype == EventType.DIR_MOVED:
            if not event.dest_path:
                raise ValueError("DIR_MOVED event requires dest_path.")
            dest_path = self._norm_path(event.dest_path)
            dest_key = (gen, self._norm_key(dest_path))

            orig_src = path
            src_existing = self._dir_ledger.get(key)
            if src_existing is not None:
                if src_existing.event_type == EventType.DIR_MOVED and src_existing.orig_src_dir:
                    orig_src = src_existing.orig_src_dir
                # Invalidate the superseded source expansion immediately.
                src_existing.latest_seq = seq
                if is_live:
                    src_existing.live_seq = seq
                self._unqueue_dir_locked(src_existing)
                if src_existing.status != EntryStatus.PROCESSING:
                    src_existing.status = EntryStatus.CLEAN

            d_entry = self._dir_ledger.get(dest_key)
            if d_entry is None:
                d_entry = DirLedgerEntry(
                    key=dest_key,
                    path=orig_src,
                    dest_path=dest_path,
                    orig_src_dir=orig_src,
                    event_type=EventType.DIR_MOVED,
                    latest_seq=seq,
                    live_seq=seq if is_live else 0,
                    status=EntryStatus.PENDING,
                    source=event.source,
                    reason=event.reason,
                    retry_after=retry_after,
                    timestamp=event.timestamp,
                )
                self._dir_ledger[dest_key] = d_entry
            else:
                d_entry.path = orig_src
                d_entry.dest_path = dest_path
                d_entry.orig_src_dir = orig_src
                d_entry.event_type = EventType.DIR_MOVED
                d_entry.latest_seq = seq
                if is_live:
                    d_entry.live_seq = seq
                d_entry.exhausted = False
                d_entry.attempt = 0
                d_entry.retry_after = retry_after
                d_entry.reason = event.reason
                d_entry.source = event.source
                d_entry.timestamp = event.timestamp

            self._enqueue_dir_key_locked(d_entry)
            return seq

        return seq

    def _enqueue_reconcile_dir_locked(
        self,
        event: MonitorEvent,
        retry_after: float | None,
    ) -> int:
        seq = self._next_seq()
        if ("reconcile_full", "*") in self._control_pending:
            return seq
        path = self._norm_path(event.path)
        key = ("reconcile", self._norm_key(path))
        for k, entry in list(self._control_pending.items()):
            if k[0] == "reconcile" and self._validator.is_within_directory(
                path, entry.event.path
            ):
                self._control_pending[k] = _ControlEntry(
                    key=k,
                    event=replace(entry.event, timestamp=event.timestamp),
                    seq=seq,
                    retry_after=retry_after,
                )
                return seq
        for k, entry in list(self._control_pending.items()):
            if k[0] == "reconcile" and self._validator.is_within_directory(
                entry.event.path, path
            ):
                self._control_pending.pop(k, None)
        self._control_pending[key] = _ControlEntry(
            key=key,
            event=replace(
                event,
                event_type=EventType.RECONCILE_DIR,
                path=path,
                dest_path=None,
                is_directory=True,
            ),
            seq=seq,
            retry_after=retry_after,
        )
        return seq

    def _enqueue_reconcile_full_locked(
        self,
        event: MonitorEvent,
        retry_after: float | None,
    ) -> int:
        seq = self._next_seq()
        for k in list(self._control_pending.keys()):
            if k[0] == "reconcile":
                self._control_pending.pop(k, None)
        self._control_pending[("reconcile_full", "*")] = _ControlEntry(
            key=("reconcile_full", "*"),
            event=replace(
                event,
                event_type=EventType.RECONCILE_FULL,
                dest_path=None,
                is_directory=True,
            ),
            seq=seq,
            retry_after=retry_after,
        )
        return seq

    # ------------------------------------------------------------------
    # Claiming, publication fence, and attempt completion
    # ------------------------------------------------------------------

    def _claim_next_locked(self, now: float) -> ClaimedWork | None:
        if self._hold_live_dispatch:
            return None

        # 1. Control events (reconcile_full / reconcile_dir) take highest priority.
        best_ctrl: _ControlEntry | None = None
        for entry in self._control_pending.values():
            if entry.retry_after is not None and entry.retry_after > now:
                continue
            if entry.key in self._in_flight_keys:
                continue
            if best_ctrl is None or entry.seq < best_ctrl.seq:
                best_ctrl = entry
        if best_ctrl is not None:
            del self._control_pending[best_ctrl.key]
            self._in_flight_keys.add(best_ctrl.key)
            claimed = ClaimedWork(
                kind="control",
                key=best_ctrl.key,
                claimed_seq=best_ctrl.seq,
                event=best_ctrl.event,
            )
            self._in_flight_by_event[id(claimed.event)] = claimed
            return claimed

        # 2. Directory expansion events next (skipping stale/superseded entries).
        deferred_dirs: list[tuple[int, str]] = []
        claimed_dir: ClaimedWork | None = None
        while self._dir_ready_queue:
            dk = self._dir_ready_queue.popleft()
            if dk not in self._dir_ready_set:
                continue
            d_entry = self._dir_ledger.get(dk)
            if d_entry is None or d_entry.status == EntryStatus.CLEAN or d_entry.exhausted:
                self._dir_ready_set.discard(dk)
                if d_entry is not None:
                    d_entry.queued = False
                continue
            if d_entry.status == EntryStatus.PROCESSING or dk in self._in_flight_keys:
                deferred_dirs.append(dk)
                continue
            if d_entry.retry_after is not None and d_entry.retry_after > now:
                deferred_dirs.append(dk)
                continue
            self._dir_ready_set.discard(dk)
            d_entry.queued = False
            d_entry.status = EntryStatus.PROCESSING
            d_entry.processing_seq = d_entry.latest_seq
            self._in_flight_keys.add(("dir", dk))
            claimed_dir = ClaimedWork(
                kind="dir",
                key=dk,
                claimed_seq=d_entry.latest_seq,
                event=d_entry.to_event(),
                orig_src_dir=d_entry.orig_src_dir,
            )
            self._in_flight_by_event[id(claimed_dir.event)] = claimed_dir
            break
        for dk in reversed(deferred_dirs):
            self._dir_ready_queue.appendleft(dk)
        if claimed_dir is not None:
            return claimed_dir

        # 3. File desired-state ledger entries.
        deferred_files: list[tuple[int, str]] = []
        claimed_file: ClaimedWork | None = None
        while self._ready_queue:
            fk = self._ready_queue.popleft()
            if fk not in self._ready_set:
                continue
            entry = self._file_ledger.get(fk)
            if entry is None or entry.status == EntryStatus.CLEAN or entry.exhausted:
                self._ready_set.discard(fk)
                if entry is not None:
                    entry.queued = False
                continue
            if self._is_origin_dir_stale_locked(entry):
                # Expanded child was superseded by a newer directory event; drop cleanly.
                self._ready_set.discard(fk)
                entry.queued = False
                entry.status = EntryStatus.CLEAN
                entry.processing_seq = None
                continue
            if entry.status == EntryStatus.PROCESSING or ("file", fk) in self._in_flight_keys:
                deferred_files.append(fk)
                continue
            if entry.retry_after is not None and entry.retry_after > now:
                deferred_files.append(fk)
                continue
            # Also check linked move source is not already processing.
            peer_key = entry.peer_key if entry.move_role == "dest" else None
            peer_seq: int | None = None
            if peer_key is not None:
                if ("file", peer_key) in self._in_flight_keys:
                    deferred_files.append(fk)
                    continue
                peer_entry = self._file_ledger.get(peer_key)
                if peer_entry is not None and peer_entry.move_id == entry.move_id:
                    if peer_entry.status == EntryStatus.PROCESSING:
                        deferred_files.append(fk)
                        continue
                    peer_seq = peer_entry.latest_seq
                    peer_entry.status = EntryStatus.PROCESSING
                    peer_entry.processing_seq = peer_seq
                    self._in_flight_keys.add(("file", peer_key))
                else:
                    peer_key = None

            self._ready_set.discard(fk)
            entry.queued = False
            entry.status = EntryStatus.PROCESSING
            entry.processing_seq = entry.latest_seq
            self._in_flight_keys.add(("file", fk))
            claimed_file = ClaimedWork(
                kind="file",
                key=fk,
                claimed_seq=entry.latest_seq,
                event=entry.to_event(),
                desired_state=entry.desired_state,
                peer_key=peer_key,
                peer_claimed_seq=peer_seq,
                move_id=entry.move_id,
                origin_dir_key=entry.origin_dir_key,
                origin_dir_seq=entry.origin_dir_seq,
            )
            self._in_flight_by_event[id(claimed_file.event)] = claimed_file
            break
        for fk in reversed(deferred_files):
            self._ready_queue.appendleft(fk)
        return claimed_file

    def claim_next(self) -> ClaimedWork | None:
        """Atomically claim one eligible work item from the ledger."""
        with self._cond:
            return self._claim_next_locked(self._clock())

    def pop_ready(self) -> MonitorEvent | None:
        """Backward-compatible wrapper returning ``ClaimedWork.event``."""
        claimed = self.claim_next()
        return claimed.event if claimed is not None else None

    def make_publication_guard(self, claimed: ClaimedWork) -> LedgerPublicationGuard:
        return LedgerPublicationGuard(self, claimed)

    def begin_commit(
        self,
        key: tuple[int, str],
        claimed_seq: int,
        *,
        expected_state: DesiredState | None = None,
        peer_key: tuple[int, str] | None = None,
        peer_seq: int | None = None,
    ) -> bool:
        """Microsecond leaf-lock commit gate setting ``committing = True`` if still current."""
        with self._cond:
            if self._closed or self._paused_for_recovery:
                return False
            if self._active_generation is not None and key[0] != self._active_generation:
                return False
            entry = self._file_ledger.get(key)
            if entry is None:
                return False
            if entry.latest_seq != claimed_seq:
                return False
            if expected_state is not None and entry.desired_state != expected_state:
                return False
            if self._is_origin_dir_stale_locked(entry):
                return False
            peer_entry = None
            if peer_key is not None:
                peer_entry = self._file_ledger.get(peer_key)
                if peer_entry is None:
                    return False
                if peer_seq is not None and peer_entry.latest_seq != peer_seq:
                    return False
            entry.committing = True
            if peer_entry is not None:
                peer_entry.committing = True
            return True

    def abort_commit(
        self,
        key: tuple[int, str],
        claimed_seq: int,
        *,
        peer_key: tuple[int, str] | None = None,
    ) -> None:
        with self._cond:
            entry = self._file_ledger.get(key)
            if entry is not None and entry.processing_seq == claimed_seq:
                entry.committing = False
            if peer_key is not None:
                peer_entry = self._file_ledger.get(peer_key)
                if peer_entry is not None:
                    peer_entry.committing = False

    def complete_attempt(
        self,
        claimed: ClaimedWork,
        *,
        succeeded: bool = True,
        retryable: bool = False,
        uncertain: bool = False,
        error: str | None = None,
        retry_delay: float = 0.0,
        max_retries: int = 0,
    ) -> bool:
        """Finalize an active attempt. Returns ``True`` if terminally exhausted."""
        exhausted_now = False
        with self._cond:
            self._in_flight_by_event.pop(id(claimed.event), None)
            now = self._clock()

            if claimed.kind == "control":
                self._in_flight_keys.discard(claimed.key)
                if not succeeded and retryable and claimed.event.attempt < max_retries:
                    if not self._closed and not self._paused_for_recovery:
                        retry_ev = replace(claimed.event, attempt=claimed.event.attempt + 1)
                        if claimed.key not in self._control_pending:
                            self._control_pending[claimed.key] = _ControlEntry(
                                key=claimed.key,
                                event=retry_ev,
                                seq=self._next_seq(),
                                retry_after=now + max(0.0, float(retry_delay)),
                            )
                elif not succeeded:
                    exhausted_now = True
                self._notify()
                return exhausted_now

            if claimed.kind == "dir":
                self._in_flight_keys.discard(("dir", claimed.key))
                d_entry = self._dir_ledger.get(claimed.key)
                if d_entry is None:
                    self._notify()
                    return False
                d_entry.processing_seq = None
                if d_entry.latest_seq != claimed.claimed_seq:
                    # Superseded while expanding -> reschedule once (unless closed/recovery).
                    d_entry.status = EntryStatus.PENDING
                    if not self._closed and not self._paused_for_recovery:
                        d_entry.exhausted = False
                        d_entry.retry_after = None
                        self._enqueue_dir_key_locked(d_entry)
                    self._notify()
                    return False
                if succeeded:
                    d_entry.status = EntryStatus.CLEAN
                    d_entry.attempt = 0
                    d_entry.exhausted = False
                    d_entry.retry_after = None
                elif retryable and d_entry.attempt < max_retries:
                    d_entry.status = EntryStatus.PENDING
                    d_entry.attempt += 1
                    d_entry.retry_after = now + max(0.0, float(retry_delay))
                    d_entry.exhausted = False
                    if not self._closed and not self._paused_for_recovery:
                        self._enqueue_dir_key_locked(d_entry)
                else:
                    d_entry.status = EntryStatus.PENDING
                    d_entry.queued = False
                    d_entry.exhausted = True
                    exhausted_now = True
                self._notify()
                return exhausted_now

            # File ledger entry
            self._in_flight_keys.discard(("file", claimed.key))
            if claimed.peer_key is not None:
                self._in_flight_keys.discard(("file", claimed.peer_key))

            entry = self._file_ledger.get(claimed.key)
            peer_entry = (
                self._file_ledger.get(claimed.peer_key)
                if claimed.peer_key is not None
                else None
            )

            if entry is not None:
                entry.committing = False
                entry.processing_seq = None
            if peer_entry is not None:
                peer_entry.committing = False
                peer_entry.processing_seq = None

            if entry is None:
                self._notify()
                return False

            newer_arrived = entry.latest_seq != claimed.claimed_seq
            stale_dir = self._is_origin_dir_stale_locked(entry)

            # Finalize linked peer (and never leave an unlinked/retargeted peer stuck PROCESSING!).
            if peer_entry is not None:
                peer_newer = (
                    claimed.peer_claimed_seq is not None
                    and peer_entry.latest_seq != claimed.peer_claimed_seq
                )
                if peer_entry.move_id == claimed.move_id:
                    if peer_newer:
                        peer_entry.status = EntryStatus.PENDING
                        if not self._closed and not self._paused_for_recovery:
                            self._enqueue_file_key_locked(peer_entry)
                    elif succeeded and not newer_arrived and not stale_dir:
                        peer_entry.status = EntryStatus.CLEAN
                        peer_entry.move_id = None
                        peer_entry.move_role = None
                        peer_entry.peer_key = None
                        peer_entry.attempt = 0
                        peer_entry.exhausted = False
                        peer_entry.retry_after = None
                    elif stale_dir and not peer_newer:
                        # Superseded dir expansion: release peer from PROCESSING cleanly.
                        peer_entry.status = EntryStatus.CLEAN
                        peer_entry.move_id = None
                        peer_entry.move_role = None
                        peer_entry.peer_key = None
                        peer_entry.queued = False
                    elif not succeeded:
                        # Leave peer recoverable if destination move failed.
                        peer_entry.status = EntryStatus.PENDING
                        peer_entry.queued = False
                elif peer_entry.status == EntryStatus.PROCESSING:
                    peer_entry.status = EntryStatus.PENDING
                    if (
                        peer_newer or peer_entry.desired_state == DesiredState.DELETED
                    ) and not self._closed and not self._paused_for_recovery:
                        peer_entry.exhausted = False
                        peer_entry.retry_after = None
                        self._enqueue_file_key_locked(peer_entry)

            if stale_dir and not newer_arrived:
                # Obsolete expanded child: never re-enqueue, never damage newer dir state.
                entry.status = EntryStatus.CLEAN
                entry.queued = False
                self._notify()
                return False

            if newer_arrived:
                # Never mark CLEAN when newer event arrived while PROCESSING!
                entry.status = EntryStatus.PENDING
                if not self._closed and not self._paused_for_recovery:
                    entry.exhausted = False
                    entry.retry_after = None
                    self._enqueue_file_key_locked(entry)
                self._notify()
                return False

            if succeeded:
                entry.status = EntryStatus.CLEAN
                entry.attempt = 0
                entry.exhausted = False
                entry.retry_after = None
                entry.last_error = None
                entry.last_error_at = None
                entry.failed_seq = None
                entry.move_id = None
                entry.move_role = None
                entry.peer_key = None
                entry.origin_dir_key = None
                entry.origin_dir_seq = None
            elif retryable and entry.attempt < max_retries:
                entry.status = EntryStatus.PENDING
                entry.attempt += 1
                entry.retry_after = now + max(0.0, float(retry_delay))
                entry.exhausted = False
                entry.last_error = error
                entry.last_error_at = now
                if uncertain:
                    entry.desired_state = DesiredState.UNKNOWN
                if not self._closed and not self._paused_for_recovery:
                    self._enqueue_file_key_locked(entry)
            else:
                # Terminal failure: NEVER mark CLEAN, stay recoverable via live event / reconcile / retry_failed.
                entry.status = EntryStatus.PENDING
                entry.queued = False
                entry.exhausted = True
                entry.failed_seq = claimed.claimed_seq
                entry.last_error = error
                entry.last_error_at = now
                if uncertain:
                    entry.desired_state = DesiredState.UNKNOWN
                exhausted_now = True

            self._notify()
            return exhausted_now

    def wait_and_pop(self, timeout: float | None = None) -> MonitorEvent | None:
        deadline = None if timeout is None else self._clock() + max(0.0, timeout)
        with self._cond:
            while True:
                if self._closed:
                    return None
                now = self._clock()
                claimed = self._claim_next_locked(now)
                if claimed is not None:
                    return claimed.event

                wait_for = self._next_ready_delay_locked(now)
                if deadline is not None:
                    remaining = deadline - now
                    if remaining <= 0:
                        return None
                    wait_for = remaining if wait_for is None else min(wait_for, remaining)
                self._cond.wait(timeout=wait_for)

    def mark_done(self, event: MonitorEvent) -> None:
        """Backward-compatible wrapper completing an in-flight event cleanly."""
        with self._cond:
            claimed = self._in_flight_by_event.get(id(event))
        if claimed is None:
            return
        self.complete_attempt(claimed, succeeded=True)

    def requeue_retry(
        self,
        event: MonitorEvent,
        *,
        delay_seconds: float,
        max_retries: int,
    ) -> bool:
        """Backward-compatible retry helper updating the ledger entry's ``retry_after``."""
        if event.attempt >= max_retries:
            return False
        with self._cond:
            if self._closed or self._paused_for_recovery:
                return False
            if self._active_generation is not None and (
                event.root_generation is None
                or event.root_generation != self._active_generation
            ):
                return False
            claimed = self._in_flight_by_event.get(id(event))
            if claimed is not None:
                if claimed.kind == "file":
                    entry = self._file_ledger.get(claimed.key)
                    if entry is not None and entry.latest_seq == claimed.claimed_seq:
                        entry.attempt = event.attempt + 1
                        entry.retry_after = self._clock() + max(0.0, float(delay_seconds))
                        entry.exhausted = False
                        self._notify()
                        return True
                    return True
                if claimed.kind == "dir":
                    d_entry = self._dir_ledger.get(claimed.key)
                    if d_entry is not None and d_entry.latest_seq == claimed.claimed_seq:
                        d_entry.attempt = event.attempt + 1
                        d_entry.retry_after = self._clock() + max(0.0, float(delay_seconds))
                        d_entry.exhausted = False
                        self._notify()
                        return True
                    return True

            # Not currently in flight (e.g. direct unit test calling requeue_retry).
            retry_ev = replace(event, attempt=event.attempt + 1)
            retry_after = self._clock() + max(0.0, float(delay_seconds))
            if retry_ev.event_type == EventType.RECONCILE_FULL:
                self._enqueue_reconcile_full_locked(retry_ev, retry_after)
            elif retry_ev.event_type == EventType.RECONCILE_DIR:
                self._enqueue_reconcile_dir_locked(retry_ev, retry_after)
            elif retry_ev.event_type.is_directory_event:
                self._enqueue_directory_locked(retry_ev, retry_after)
            else:
                gen = self._effective_gen(retry_ev.root_generation)
                target = retry_ev.dest_path or retry_ev.path
                key = (gen, self._norm_key(target))
                if key not in self._ready_set:
                    self._enqueue_file_locked(retry_ev, retry_after)
            self._notify()
            return True

    def retry_failed(
        self,
        path: str | None = None,
        *,
        root_generation: int | None = None,
    ) -> int:
        """Re-queue exhausted/UNKNOWN entries without requiring a full scan."""
        requeued = 0
        with self._cond:
            if self._closed or self._paused_for_recovery:
                return 0
            target_key = (
                (self._effective_gen(root_generation), self._norm_key(path))
                if path is not None
                else None
            )
            for key, entry in self._file_ledger.items():
                if target_key is not None and key != target_key:
                    continue
                if root_generation is not None and key[0] != int(root_generation):
                    continue
                if entry.exhausted and entry.status != EntryStatus.PROCESSING:
                    entry.exhausted = False
                    entry.attempt = 0
                    entry.retry_after = None
                    entry.latest_seq = self._next_seq()
                    self._enqueue_file_key_locked(entry)
                    requeued += 1
            if requeued:
                self._notify()
        return requeued

    # ------------------------------------------------------------------
    # Inspection & lifecycle helpers
    # ------------------------------------------------------------------

    def get_entry(
        self,
        path: str,
        *,
        root_generation: int | None = None,
    ) -> LedgerEntry | None:
        with self._cond:
            gen = self._effective_gen(root_generation)
            entry = self._file_ledger.get((gen, self._norm_key(path)))
            return replace(entry) if entry is not None else None

    def get_dir_entry(
        self,
        path: str,
        *,
        root_generation: int | None = None,
    ) -> DirLedgerEntry | None:
        with self._cond:
            gen = self._effective_gen(root_generation)
            entry = self._dir_ledger.get((gen, self._norm_key(path)))
            return replace(entry) if entry is not None else None

    def _next_ready_delay_locked(self, now: float) -> float | None:
        if self._hold_live_dispatch:
            return None
        delays: list[float] = []
        for entry in self._control_pending.values():
            if entry.key in self._in_flight_keys:
                continue
            delays.append(0.0 if entry.retry_after is None else max(0.0, entry.retry_after - now))
        for dk in self._dir_ready_set:
            d_entry = self._dir_ledger.get(dk)
            if d_entry is None or d_entry.status == EntryStatus.PROCESSING or d_entry.exhausted:
                continue
            delays.append(0.0 if d_entry.retry_after is None else max(0.0, d_entry.retry_after - now))
        for fk in self._ready_set:
            entry = self._file_ledger.get(fk)
            if entry is None or entry.status == EntryStatus.PROCESSING or entry.exhausted:
                continue
            delays.append(0.0 if entry.retry_after is None else max(0.0, entry.retry_after - now))
        return min(delays) if delays else None

    def next_ready_delay(self) -> float | None:
        with self._cond:
            return self._next_ready_delay_locked(self._clock())

    def pending_count(self) -> int:
        with self._cond:
            return len(self._ready_set) + len(self._dir_ready_set) + len(self._control_pending)

    def ready_queue_count(self, key: tuple[int, str]) -> int:
        with self._cond:
            return sum(1 for k in self._ready_queue if k == key)

    def in_flight_count(self) -> int:
        with self._cond:
            return len(self._in_flight_by_event)

    def exhausted_entries(self) -> list[LedgerEntry]:
        with self._cond:
            return [replace(e) for e in self._file_ledger.values() if e.exhausted]

    def snapshot_pending(self) -> list[MonitorEvent]:
        with self._cond:
            events: list[MonitorEvent] = [e.event for e in self._control_pending.values()]
            for dk in self._dir_ready_set:
                d_entry = self._dir_ledger.get(dk)
                if d_entry is not None and not d_entry.exhausted:
                    events.append(d_entry.to_event())
            for fk in self._ready_set:
                entry = self._file_ledger.get(fk)
                if entry is not None and not entry.exhausted:
                    events.append(entry.to_event())
            return events

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._notify()

    def is_closed(self) -> bool:
        with self._cond:
            return self._closed
