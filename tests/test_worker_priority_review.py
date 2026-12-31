"""Tests for Decision 5: Separate ReconciliationQueue, Watchdog queue, and IndexingWorker priority."""

from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

from app.core.index_manager import FileLockedError, IndexManager
from app.monitoring.event_queue import CoalescingEventQueue
from app.monitoring.events import EventType, MonitorEvent
from app.monitoring.folder_store import FolderStore
from app.monitoring.path_validator import PathValidator
from app.monitoring.reconcile_queue import ReconciliationQueue
from app.monitoring.reconciler import Reconciler
from app.monitoring.watcher import WatchdogWatcher
from app.monitoring.worker import IndexingWorker
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch


class FakeEncoder:
    def _encode_one(self, text: str) -> np.ndarray:
        lower = text.lower()
        vec = np.array(
            [
                float("python" in lower),
                float("resume" in lower),
                float("budget" in lower),
                1.0 if not any(k in lower for k in ("python", "resume", "budget")) else 0.0,
            ],
            dtype=np.float32,
        )
        norm = np.linalg.norm(vec)
        return vec / norm if norm > 0 else vec

    def encode(self, text, batch_size=8, show_progress_bar=False):
        if isinstance(text, list):
            return np.vstack([self._encode_one(t) for t in text])
        return self._encode_one(text)


class TestDualQueuePriorityWorker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "home"
        self.docs = self.root / "Documents"
        self.downloads = self.root / "Downloads"
        self.docs.mkdir(parents=True)
        self.downloads.mkdir(parents=True)

        self.db_path = Path(self.tmp.name) / "search.db"
        self.lancedb_dir = Path(self.tmp.name) / "lancedb"
        self.validator = PathValidator(root_dir=self.root)

        self.bm25 = Bm25Search(conn=sqlite3.connect(":memory:"))
        self.semantic = SemanticSearch(
            db_path=self.lancedb_dir,
            embedding_dim=4,
            encoder=FakeEncoder(),
        )
        self.index_manager = IndexManager(
            bm25_obj=self.bm25,
            semantic_obj=self.semantic,
            db_path=self.db_path,
            validator=self.validator,
            stability_wait=0.0,
            retry_attempts=1,
            retry_delay=0.01,
        )
        self.folder_store = FolderStore(
            conn=self.index_manager.conn,
            validator=self.validator,
        )
        self.reconcile_queue = ReconciliationQueue()
        self.watchdog_queue = CoalescingEventQueue(
            debounce_seconds=0.0,
            validator=self.validator,
        )
        self.reconciler = Reconciler(
            folder_store=self.folder_store,
            index_manager=self.index_manager,
            validator=self.validator,
            reconcile_queue=self.reconcile_queue,
        )
        self.worker = IndexingWorker(
            index_manager=self.index_manager,
            folder_store=self.folder_store,
            reconcile_queue=self.reconcile_queue,
            watchdog_queue=self.watchdog_queue,
            reconciler=self.reconciler,
            retry_attempts=1,
            retry_delay=0.02,
        )

    def tearDown(self):
        self.worker.stop()
        self.reconcile_queue.close()
        self.watchdog_queue.close()
        self.index_manager.close()
        self.tmp.cleanup()

    def test_reconciliation_priority_and_watchdog_accumulation_and_resume(self):
        self.folder_store.configure_initial_root("Documents")
        rec1 = self.docs / "rec1.txt"
        rec2 = self.docs / "rec2.txt"
        rec1.write_text("Python reconciliation one.", encoding="utf-8")
        rec2.write_text("Python reconciliation two.", encoding="utf-8")

        live_file = self.docs / "live_during_reconcile.txt"
        live_file.write_text("Resume live event.", encoding="utf-8")

        order: list[str] = []
        real_index = self.index_manager.index_file

        def tracked_index(path, **kwargs):
            order.append(Path(path).name)
            return real_index(path, **kwargs)

        with patch.object(self.index_manager, "index_file", side_effect=tracked_index):
            # Begin reconciliation cycle, and also push a Watchdog event while active.
            cycle_id = self.reconcile_queue.begin_cycle(
                self.folder_store.get_selection_version(), is_full=True
            )
            self.reconcile_queue.enqueue(
                MonitorEvent(EventType.FILE_CREATED, str(rec1), source="reconciler")
            )
            self.watchdog_queue.enqueue(
                MonitorEvent(EventType.FILE_CREATED, str(live_file), source="watchdog")
            )

            # Even though watchdog_queue has a ready item, worker must process rec1 first.
            self.assertTrue(self.worker.process_next())
            self.assertEqual(order, ["rec1.txt"])
            self.assertEqual(self.watchdog_queue.pending_count(), 1)

            # Scanning still active with 0 items ready -> worker must NOT process watchdog yet!
            self.assertFalse(self.worker.process_next())
            self.assertEqual(self.watchdog_queue.pending_count(), 1)

            # Enqueue second reconciliation item, finish scanning.
            self.reconcile_queue.enqueue(
                MonitorEvent(EventType.FILE_CREATED, str(rec2), source="reconciler")
            )
            self.reconcile_queue.finish_enqueueing(cycle_id, scan_succeeded=True)

            self.assertTrue(self.worker.process_next())
            self.assertEqual(order, ["rec1.txt", "rec2.txt"])
            self.assertFalse(self.reconcile_queue.is_active())

            # Now Watchdog processing resumes and processes the event accumulated earlier.
            self.assertTrue(self.worker.process_next())
            self.assertEqual(
                order, ["rec1.txt", "rec2.txt", "live_during_reconcile.txt"]
            )
            self.assertEqual(self.watchdog_queue.pending_count(), 0)

    def test_persistent_failure_recorded_without_blocking_other_reconcile_items(self):
        self.folder_store.configure_initial_root("Documents")
        locked = self.docs / "always_locked.txt"
        healthy = self.docs / "healthy.txt"
        live = self.docs / "live_after.txt"
        locked.write_text("Locked content.", encoding="utf-8")
        healthy.write_text("Python healthy content.", encoding="utf-8")
        live.write_text("Budget live content.", encoding="utf-8")

        real_index = self.index_manager.index_file

        def index_with_lock(path, **kwargs):
            if Path(path) == locked:
                raise FileLockedError("Locked")
            return real_index(path, **kwargs)

        with patch.object(self.index_manager, "index_file", side_effect=index_with_lock):
            self.reconciler.reconcile_all(apply_directly=False)
            self.watchdog_queue.enqueue(
                MonitorEvent(EventType.FILE_CREATED, str(live), source="watchdog")
            )

            # Drain reconciliation (locked retries once after 0.02s, healthy finishes immediately).
            deadline = time.monotonic() + 2.0
            while self.reconcile_queue.is_active() and time.monotonic() < deadline:
                if not self.worker.process_next():
                    time.sleep(0.01)

            self.assertFalse(self.reconcile_queue.is_active())
            self.assertIn(str(locked), self.folder_store.list_failed_files())
            self.assertIsNotNone(self.index_manager.get_document_by_path(healthy))

            # Watchdog event was NOT blocked permanently and now processes.
            self.assertTrue(self.worker.process_next())
            self.assertIsNotNone(self.index_manager.get_document_by_path(live))

    def test_reconciliation_scan_exception_does_not_permanently_block_watchdog(self):
        self.folder_store.configure_initial_root("Documents")
        live = self.docs / "after_crash.txt"
        live.write_text("Python after scan crash.", encoding="utf-8")
        self.watchdog_queue.enqueue(
            MonitorEvent(EventType.FILE_CREATED, str(live), source="watchdog")
        )

        with patch.object(
            self.reconciler,
            "_reconcile_scope",
            side_effect=RuntimeError("Unexpected scan failure"),
        ):
            with self.assertRaises(RuntimeError):
                self.reconciler.reconcile_all(apply_directly=False)

        # abort_cycle cleared active state so Watchdog queue still runs!
        self.assertFalse(self.reconcile_queue.is_active())
        self.assertTrue(self.worker.process_next())
        self.assertIsNotNone(self.index_manager.get_document_by_path(live))

    def test_live_watchdog_accumulates_during_reconcile_and_selection_change_rescans(self):
        self.folder_store.configure_initial_root("Documents")
        initial = self.docs / "initial.txt"
        initial.write_text("Python initial file.", encoding="utf-8")
        dl_file = self.downloads / "dl.txt"
        dl_file.write_text("Resume in Downloads.", encoding="utf-8")

        live_queue = CoalescingEventQueue(
            debounce_seconds=0.05, validator=self.validator
        )
        watcher = WatchdogWatcher(
            folder_store=self.folder_store,
            event_sink=live_queue,
            validator=self.validator,
        )
        worker = IndexingWorker(
            index_manager=self.index_manager,
            folder_store=self.folder_store,
            reconcile_queue=self.reconcile_queue,
            watchdog_queue=live_queue,
            reconciler=self.reconciler,
            retry_attempts=1,
            retry_delay=0.02,
        )

        real_scandir = __import__("os").scandir
        scan_gate = threading.Event()
        scan_entered = threading.Event()

        def gated_scandir(path):
            if Path(path) == self.docs and not scan_entered.is_set():
                scan_entered.set()
                scan_gate.wait(timeout=3.0)
            return real_scandir(path)

        try:
            watcher.start()
            worker.start()

            # Start async reconciliation in a thread, pausing mid-scan so Watchdog fires
            # AND user adds Downloads while reconciliation is running.
            t = threading.Thread(
                target=self.reconciler.reconcile_all,
                kwargs={"apply_directly": False},
            )
            with patch("os.scandir", side_effect=gated_scandir):
                t.start()
                self.assertTrue(scan_entered.wait(timeout=2.0))

                # Watchdog continues running during reconciliation.
                live_created = self.docs / "created_mid_reconcile.txt"
                live_created.write_text("Python live mid reconcile.", encoding="utf-8")

                # User initiates recovery and switches root to shared parent while reconciliation runs.
                self.folder_store.initiate_recovery("user_requested")
                self.folder_store.begin_root_recovery(".")

                scan_gate.set()
                t.join(timeout=3.0)

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if (
                    self.index_manager.get_document_by_path(initial) is not None
                    and self.index_manager.get_document_by_path(live_created) is not None
                    and self.index_manager.get_document_by_path(dl_file) is not None
                ):
                    break
                time.sleep(0.05)

            self.assertIsNotNone(self.index_manager.get_document_by_path(initial))
            self.assertIsNotNone(self.index_manager.get_document_by_path(live_created))
            self.assertIsNotNone(self.index_manager.get_document_by_path(dl_file))
        finally:
            scan_gate.set()
            worker.stop()
            watcher.stop()
            live_queue.close()

    def test_reconciliation_waits_for_active_watchdog_and_blocks_new_watchdog_until_done(self):
        self.folder_store.configure_initial_root("Documents")
        wd_a = self.docs / "wd_a.txt"
        wd_b = self.docs / "wd_b.txt"
        rec_file = self.docs / "rec_only.txt"
        wd_a.write_text("Python watchdog A.", encoding="utf-8")
        wd_b.write_text("Python watchdog B.", encoding="utf-8")

        wd_a_entered = threading.Event()
        wd_a_release = threading.Event()
        events_order: list[str] = []
        real_index = self.index_manager.index_file

        def gated_index(path, **kwargs):
            name = Path(path).name
            events_order.append(f"start:{name}")
            if name == "wd_a.txt":
                wd_a_entered.set()
                wd_a_release.wait(timeout=3.0)
            res = real_index(path, **kwargs)
            events_order.append(f"end:{name}")
            return res

        self.watchdog_queue.enqueue(
            MonitorEvent(EventType.FILE_CREATED, str(wd_a), source="watchdog")
        )
        self.watchdog_queue.enqueue(
            MonitorEvent(EventType.FILE_CREATED, str(wd_b), source="watchdog")
        )

        with patch.object(self.index_manager, "index_file", side_effect=gated_index):
            self.worker.start()
            self.assertTrue(wd_a_entered.wait(timeout=2.0))

            # Create rec_only.txt on disk and request reconciliation while wd_a is active.
            rec_file.write_text("Resume reconciliation file.", encoding="utf-8")
            rec_done = threading.Event()

            def run_rec():
                self.reconciler.reconcile_all(apply_directly=False)
                rec_done.set()

            rec_thread = threading.Thread(target=run_rec)
            rec_thread.start()

            # Reconciliation must wait while wd_a is running (neither interrupted nor started).
            time.sleep(0.08)
            self.assertFalse(rec_done.is_set())
            self.assertTrue(self.reconcile_queue.is_active())

            # Release wd_a: wd_a finishes, wd_b MUST NOT start before reconciliation finishes!
            wd_a_release.set()
            rec_thread.join(timeout=3.0)
            self.assertTrue(rec_done.is_set())

            # Also add wd_c while reconciliation is active/completing.
            wd_c = self.docs / "wd_c.txt"
            wd_c.write_text("Budget watchdog C.", encoding="utf-8")
            self.watchdog_queue.enqueue(
                MonitorEvent(EventType.FILE_CREATED, str(wd_c), source="watchdog")
            )

            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if (
                    self.index_manager.get_document_by_path(wd_a) is not None
                    and self.index_manager.get_document_by_path(wd_b) is not None
                    and self.index_manager.get_document_by_path(wd_c) is not None
                    and self.index_manager.get_document_by_path(rec_file) is not None
                ):
                    break
                time.sleep(0.02)

        self.worker.stop()
        # wd_a finished completely before rec_only started; rec_only finished before wd_b started!
        self.assertLess(events_order.index("end:wd_a.txt"), events_order.index("start:rec_only.txt"))
        self.assertLess(events_order.index("end:rec_only.txt"), events_order.index("start:wd_b.txt"))
        self.assertIn("end:wd_c.txt", events_order)

    def test_shutdown_interrupted_retry_does_not_mark_failed_or_delete_index(self):
        self.folder_store.configure_initial_root("Documents")
        doc = self.docs / "existing.txt"
        doc.write_text("Python original indexed text.", encoding="utf-8")
        self.index_manager.index_file(doc)
        doc_before = self.index_manager.get_document_by_path(doc)
        assert doc_before is not None

        in_exec = threading.Event()
        allow_fail = threading.Event()

        def locked_during_shutdown(path, **kwargs):
            in_exec.set()
            allow_fail.wait(timeout=3.0)
            raise FileLockedError("Locked during shutdown")

        self.watchdog_queue.enqueue(
            MonitorEvent(EventType.FILE_MODIFIED, str(doc), source="watchdog")
        )
        with patch.object(self.index_manager, "index_file", side_effect=locked_during_shutdown):
            self.worker.start()
            self.assertTrue(in_exec.wait(timeout=2.0))

            # Trigger shutdown while operation is active, then let FileLockedError surface.
            stop_thread = threading.Thread(target=self.worker.stop)
            stop_thread.start()
            self.reconcile_queue.close()
            self.watchdog_queue.close()
            allow_fail.set()
            stop_thread.join(timeout=3.0)

        # Shutdown-interrupted retry must NOT pollute failed_files or delete indexed doc.
        self.assertEqual(self.folder_store.list_failed_files(), [])
        self.assertIsNotNone(self.index_manager.get_document_by_path(doc))


if __name__ == "__main__":
    unittest.main()

