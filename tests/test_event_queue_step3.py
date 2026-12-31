"""Unit tests for Step 3: Provider-agnostic Events and CoalescingEventQueue."""

from pathlib import Path
import tempfile
import threading
import unittest

from app.monitoring.event_queue import CoalescingEventQueue
from app.monitoring.events import EventProvider, EventSink, EventType, MonitorEvent
from app.monitoring.path_validator import PathValidator


class FakeClock:
    def __init__(self, initial: float = 100.0):
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class DummyProvider:
    def __init__(self):
        self.running = False

    def start(self) -> None:
        self.running = True

    def stop(self) -> None:
        self.running = False

    def is_running(self) -> bool:
        return self.running


class TestCoalescingEventQueue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "home"
        self.docs = self.root / "Documents"
        self.work = self.docs / "Work"
        self.backup = self.root / "DocumentsBackup"
        for d in (self.docs, self.work, self.backup):
            d.mkdir(parents=True, exist_ok=True)

        self.clock = FakeClock(100.0)
        self.validator = PathValidator(root_dir=self.root)
        self.queue = CoalescingEventQueue(
            debounce_seconds=1.5,
            clock=self.clock,
            validator=self.validator,
        )

    def tearDown(self):
        self.queue.close()
        self.tmp.cleanup()

    def test_protocol_conformance(self):
        self.assertIsInstance(self.queue, EventSink)
        self.assertIsInstance(DummyProvider(), EventProvider)

    def test_debounces_and_deduplicates_rapid_modifications(self):
        # Zero ordinary fixed-time debounce: repeated MODIFY events collapse immediately
        # into a single pending ledger entry ready for processing.
        target = str(self.docs / "report.pdf")
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, target))
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, target.lower()))
        self.assertEqual(self.queue.pending_count(), 1)

        event = self.queue.pop_ready()
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.event_type, EventType.FILE_MODIFIED)
        self.assertEqual(self.queue.pending_count(), 0)
        self.queue.mark_done(event)

    def test_create_modify_delete_coalescing_rules(self):
        # CREATE + MODIFY -> CREATE
        f1 = str(self.docs / "new.txt")
        self.queue.enqueue(MonitorEvent(EventType.FILE_CREATED, f1))
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, f1))
        self.clock.advance(2.0)
        e1 = self.queue.pop_ready()
        assert e1 is not None
        self.assertEqual(e1.event_type, EventType.FILE_CREATED)
        self.queue.mark_done(e1)

        # CREATE + DELETE -> preserves DELETED in desired-state ledger
        f2 = str(self.docs / "temp.txt")
        self.queue.enqueue(MonitorEvent(EventType.FILE_CREATED, f2))
        self.queue.enqueue(MonitorEvent(EventType.FILE_DELETED, f2))
        self.assertEqual(self.queue.pending_count(), 1)
        e2 = self.queue.pop_ready()
        assert e2 is not None
        self.assertEqual(e2.event_type, EventType.FILE_DELETED)
        self.queue.mark_done(e2)

        # DELETE + CREATE (atomic editor save) -> MODIFIED
        f3 = str(self.docs / "saved.txt")
        self.queue.enqueue(MonitorEvent(EventType.FILE_DELETED, f3))
        self.queue.enqueue(MonitorEvent(EventType.FILE_CREATED, f3))
        self.clock.advance(2.0)
        e3 = self.queue.pop_ready()
        assert e3 is not None
        self.assertEqual(e3.event_type, EventType.FILE_MODIFIED)
        self.queue.mark_done(e3)

        # MODIFY + DELETE -> DELETE
        f4 = str(self.docs / "removed.txt")
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, f4))
        self.queue.enqueue(MonitorEvent(EventType.FILE_DELETED, f4))
        self.queue.enqueue(MonitorEvent(EventType.FILE_DELETED, f4))
        self.clock.advance(2.0)
        e4 = self.queue.pop_ready()
        assert e4 is not None
        self.assertEqual(e4.event_type, EventType.FILE_DELETED)
        self.queue.mark_done(e4)

    def test_move_coalescing_chains_and_deletes(self):
        # CREATE(a) + MOVE(a -> b) -> linked move driving b (a stays linked DELETED)
        a = str(self.docs / "a.txt")
        b = str(self.docs / "b.txt")
        c = str(self.docs / "c.txt")
        self.queue.enqueue(MonitorEvent(EventType.FILE_CREATED, a))
        self.queue.enqueue(MonitorEvent(EventType.FILE_MOVED, a, dest_path=b))
        e1 = self.queue.pop_ready()
        assert e1 is not None
        self.assertEqual(e1.event_type, EventType.FILE_MOVED)
        self.assertEqual(e1.path, a)
        self.assertEqual(e1.dest_path, b)
        self.queue.mark_done(e1)

        # MOVE(a -> b) + MOVE(b -> c) + MODIFY(c) -> MOVE(a -> c)
        self.queue.enqueue(MonitorEvent(EventType.FILE_MOVED, a, dest_path=b))
        self.queue.enqueue(MonitorEvent(EventType.FILE_MOVED, b, dest_path=c))
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, c))
        self.clock.advance(2.0)
        e2 = self.queue.pop_ready()
        assert e2 is not None
        self.assertEqual(e2.event_type, EventType.FILE_MOVED)
        self.assertEqual(e2.path, a)
        self.assertEqual(e2.dest_path, c)
        self.queue.mark_done(e2)

        # MOVE(a -> b) + DELETE(b) -> unlinks a and deletes both a and b safely
        self.queue.enqueue(MonitorEvent(EventType.FILE_MOVED, a, dest_path=b))
        self.queue.enqueue(MonitorEvent(EventType.FILE_DELETED, b))
        popped_del = []
        while True:
            ev = self.queue.pop_ready()
            if ev is None:
                break
            popped_del.append(ev)
            self.queue.mark_done(ev)
        self.assertIn((EventType.FILE_DELETED, a), {(e.event_type, e.path) for e in popped_del})
        self.assertIn((EventType.FILE_DELETED, b), {(e.event_type, e.path) for e in popped_del})

    def test_directory_events_and_reconcile_deduplication(self):
        doc_file = str(self.work / "inside.txt")
        backup_file = str(self.backup / "keep.txt")
        outside_src = str(self.backup / "moved_in.txt")
        moved_into_docs = str(self.docs / "moved_in.txt")

        self.queue.enqueue(MonitorEvent(EventType.FILE_CREATED, doc_file))
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, backup_file))
        self.queue.enqueue(
            MonitorEvent(EventType.FILE_MOVED, outside_src, dest_path=moved_into_docs)
        )
        # Deleting Documents must enqueue DIR_DELETED(Documents) and leave DocumentsBackup/keep.txt intact.
        self.queue.enqueue(
            MonitorEvent(EventType.DIR_DELETED, str(self.docs), is_directory=True)
        )

        popped = []
        while True:
            ev = self.queue.pop_ready()
            if ev is None:
                break
            popped.append(ev)
            self.queue.mark_done(ev)

        summary = {(ev.event_type, ev.path) for ev in popped}
        self.assertIn((EventType.DIR_DELETED, str(self.docs)), summary)
        self.assertIn((EventType.FILE_MODIFIED, backup_file), summary)
        self.assertIn((EventType.FILE_MOVED, outside_src), summary)

        # RECONCILE_DIR collapses child into parent, and RECONCILE_FULL subsumes all.
        self.queue.enqueue(
            MonitorEvent(EventType.RECONCILE_DIR, str(self.work), is_directory=True)
        )
        self.queue.enqueue(
            MonitorEvent(EventType.RECONCILE_DIR, str(self.docs), is_directory=True)
        )
        self.queue.enqueue(
            MonitorEvent(EventType.RECONCILE_DIR, str(self.work), is_directory=True)
        )
        self.assertEqual(self.queue.pending_count(), 1)
        pending = self.queue.snapshot_pending()
        self.assertEqual(pending[0].path, str(self.docs))

        self.queue.enqueue(
            MonitorEvent(EventType.RECONCILE_FULL, str(self.root), is_directory=True)
        )
        self.assertEqual(self.queue.pending_count(), 1)
        self.assertEqual(
            self.queue.snapshot_pending()[0].event_type, EventType.RECONCILE_FULL
        )

    def test_in_flight_prevents_overlapping_same_document_execution(self):
        target = str(self.docs / "busy.txt")
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, target))
        self.clock.advance(2.0)

        first = self.queue.pop_ready()
        assert first is not None
        self.assertEqual(self.queue.in_flight_count(), 1)

        # Another modification arrives while first is still running.
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, target))
        self.clock.advance(2.0)
        self.assertIsNone(self.queue.pop_ready())

        # Once mark_done is called, the queued follow-up can be popped.
        self.queue.mark_done(first)
        self.assertEqual(self.queue.in_flight_count(), 0)
        second = self.queue.pop_ready()
        assert second is not None
        self.assertEqual(second.path, target)
        self.queue.mark_done(second)

    def test_wait_and_pop_wakes_on_close_and_retry_scheduling(self):
        target = str(self.docs / "locked.txt")
        ev = MonitorEvent(EventType.FILE_MODIFIED, target)
        self.assertTrue(
            self.queue.requeue_retry(ev, delay_seconds=1.0, max_retries=2)
        )
        self.assertIsNone(self.queue.pop_ready())
        self.clock.advance(1.1)
        retried = self.queue.pop_ready()
        assert retried is not None
        self.assertEqual(retried.attempt, 1)
        self.queue.mark_done(retried)

        # Exhaust max_retries -> returns False.
        exhausted = MonitorEvent(EventType.FILE_MODIFIED, target, attempt=2)
        self.assertFalse(
            self.queue.requeue_retry(exhausted, delay_seconds=1.0, max_retries=2)
        )

        # Verify wait_and_pop exits cleanly on close().
        live_queue = CoalescingEventQueue(debounce_seconds=0.05)
        result = {}

        def consumer():
            result["event"] = live_queue.wait_and_pop(timeout=5.0)

        thread = threading.Thread(target=consumer)
        thread.start()
        live_queue.close()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(result["event"])


if __name__ == "__main__":
    unittest.main()

