from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import time
from typing import Protocol, runtime_checkable


class EventType(str, Enum):
    """Normalized filesystem and reconciliation event types.

    Provider-agnostic so both V1 ``watchdog`` and a future V2 USN Journal
    provider can emit events into the same queue and indexing worker.
    """

    FILE_CREATED = "FILE_CREATED"
    FILE_MODIFIED = "FILE_MODIFIED"
    FILE_DELETED = "FILE_DELETED"
    FILE_MOVED = "FILE_MOVED"

    DIR_CREATED = "DIR_CREATED"
    DIR_DELETED = "DIR_DELETED"
    DIR_MOVED = "DIR_MOVED"

    RECONCILE_DIR = "RECONCILE_DIR"
    RECONCILE_FULL = "RECONCILE_FULL"

    @property
    def is_directory_event(self) -> bool:
        return self in {
            EventType.DIR_CREATED,
            EventType.DIR_DELETED,
            EventType.DIR_MOVED,
            EventType.RECONCILE_DIR,
            EventType.RECONCILE_FULL,
        }

    @property
    def is_file_event(self) -> bool:
        return not self.is_directory_event


@dataclass(frozen=True)
class MonitorEvent:
    """Normalized event handed from a filesystem provider to the event queue."""

    event_type: EventType
    path: str
    dest_path: str | None = None
    is_directory: bool = False
    timestamp: float = field(default_factory=time.monotonic)
    source: str = "watchdog"
    reason: str | None = None
    attempt: int = 0
    root_generation: int | None = None
    src_doc_id: int | None = None
    src_volume_id: str | None = None
    src_file_id: str | None = None
    baseline_seq: int | None = None


@runtime_checkable
class EventSink(Protocol):
    """Target that accepts normalized ``MonitorEvent`` instances."""

    def enqueue(self, event: MonitorEvent) -> None:
        ...


@runtime_checkable
class EventProvider(Protocol):
    """Abstraction for V1 (watchdog) and future V2 (USN Journal) providers."""

    def start(self) -> None:
        ...

    def stop(self) -> None:
        ...

    def is_running(self) -> bool:
        ...

