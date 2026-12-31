"""Unit and integration tests for Step 5: Startup, Recovery, and Periodic Reconciliation."""

import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from app.core.index_manager import IndexManager
from app.core.search_engine import SearchEngine
from app.monitoring.event_queue import CoalescingEventQueue
from app.monitoring.events import EventType
from app.monitoring.folder_store import FolderStore
from app.monitoring.path_validator import PathValidator
from app.monitoring.reconcile_queue import ReconciliationQueue
from app.monitoring.reconciler import Reconciler
from app.monitoring.worker import IndexingWorker
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch


class TrackingFakeEncoder:
    def __init__(self):
        self.calls = 0

    def _encode_one(self, text: str) -> np.ndarray:
        lower = text.lower()
        vec = np.array(
            [
                float("python" in lower or "code" in lower),
                float("resume" in lower or "experience" in lower),
                float("budget" in lower or "invoice" in lower),
                1.0
                if not any(
                    k in lower
                    for k in ("python", "code", "resume", "experience", "budget", "invoice")
                )
                else 0.0,
            ],
            dtype=np.float32,
        )
        norm = np.linalg.norm(vec)
        return vec / norm if norm > 0 else vec

    def encode(self, text, batch_size=8, show_progress_bar=False):
        self.calls += 1
        if isinstance(text, list):
            return np.vstack([self._encode_one(t) for t in text])
        return self._encode_one(text)


class DummyProfiler:
    def checkpoint(self, _name: str):
        pass


class FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestReconciler(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "home"
        self.docs = self.root / "Documents"
        self.work = self.docs / "Work"
        self.downloads = self.root / "Downloads"
        self.backup = self.root / "DocumentsBackup"
        self.appdata = self.root / "AppData"
        self.outside = Path(self.tmp.name) / "outside"
        for d in (
            self.docs,
            self.work,
            self.downloads,
            self.backup,
            self.appdata,
            self.outside,
        ):
            d.mkdir(parents=True, exist_ok=True)

        self.db_path = Path(self.tmp.name) / "search.db"
        self.lancedb_dir = Path(self.tmp.name) / "lancedb"
        self.validator = PathValidator(root_dir=self.root)
        self.encoder = TrackingFakeEncoder()
        self.clock = FakeClock(1000.0)

        self.bm25 = Bm25Search(conn=sqlite3.connect(":memory:"))
        self.semantic = SemanticSearch(
            db_path=self.lancedb_dir,
            embedding_dim=4,
            encoder=self.encoder,
        )
        self.index_manager = IndexManager(
            bm25_obj=self.bm25,
            semantic_obj=self.semantic,
            db_path=self.db_path,
            validator=self.validator,
            stability_wait=0.0,
            retry_attempts=2,
            retry_delay=0.01,
        )
        self.folder_store = FolderStore(
            conn=self.index_manager.conn,
            validator=self.validator,
        )
        self.reconciler = Reconciler(
            folder_store=self.folder_store,
            index_manager=self.index_manager,
            validator=self.validator,
            clock=self.clock,
        )
        self.engine = SearchEngine(self.bm25, self.semantic, DummyProfiler())

    def tearDown(self):
        self.index_manager.close()
        self.tmp.cleanup()

    def test_startup_reconciliation_new_modified_deleted_unchanged_and_backfill(self):
        self.folder_store.configure_initial_root("Documents")  # recursively monitors Documents\Work too

        keep = self.docs / "keep.txt"
        modify = self.work / "modify.txt"
        delete = self.docs / "delete.txt"
        ignored_unselected = self.downloads / "skip.txt"
        ignored_appdata = self.appdata / "secret.txt"
        ignored_ext = self.docs / "script.py"

        keep.write_text("Python unchanging notes.", encoding="utf-8")
        modify.write_text("Python original content.", encoding="utf-8")
        delete.write_text("Resume old content.", encoding="utf-8")
        ignored_unselected.write_text("Python in downloads.", encoding="utf-8")
        ignored_appdata.write_text("Python in appdata.", encoding="utf-8")
        ignored_ext.write_text("print('python')", encoding="utf-8")

        # Initial startup reconciliation indexes only the 3 supported files in Documents.
        r1 = self.reconciler.reconcile_all(apply_directly=True)
        self.assertEqual(r1.scanned_files, 3)
        self.assertEqual(r1.created, 3)
        self.assertEqual(r1.deleted, 0)
        self.assertEqual(self.semantic.count(), 3)

        # Simulate legacy NULL file_id on keep.txt to verify lazy backfill.
        keep_doc = self.index_manager.get_document_by_path(keep)
        assert keep_doc is not None
        self.index_manager.conn.execute(
            "UPDATE doc_info SET file_id = NULL WHERE id = ?", (keep_doc.id,)
        )
        self.index_manager.conn.commit()

        # Offline changes while Big-one was closed:
        # 1. keep.txt unchanged
        # 2. modify.txt modified
        # 3. delete.txt deleted
        # 4. new.md created
        modify.write_text("Budget updated content.", encoding="utf-8")
        st_mod = os.lstat(modify)
        os.utime(modify, (st_mod.st_mtime + 2.0, st_mod.st_mtime + 2.0))
        delete.unlink()
        added = self.work / "new.md"
        added.write_text("Resume new markdown file.", encoding="utf-8")

        calls_before = self.encoder.calls
        r2 = self.reconciler.reconcile_all(apply_directly=True)
        self.assertEqual(r2.scanned_files, 3)
        self.assertEqual(r2.unchanged, 1)
        self.assertEqual(r2.backfilled_file_ids, 1)
        self.assertEqual(r2.created, 1)
        self.assertEqual(r2.modified, 1)
        self.assertEqual(r2.deleted, 1)
        # Only new.md and modify.txt should invoke the encoder (2 calls, not keep.txt).
        self.assertEqual(self.encoder.calls - calls_before, 2)
        self.assertEqual(self.semantic.count(), 3)

        keep_doc_after = self.index_manager.get_document_by_path(keep)
        assert keep_doc_after is not None
        self.assertIsNotNone(keep_doc_after.file_id)
        self.assertIsNone(self.index_manager.get_document_by_path(delete))
        self.assertEqual(self.bm25.bm25_search("original", 5), [])
        self.assertEqual(len(self.bm25.bm25_search("budget", 5)), 1)

    def test_offline_rename_and_directory_move_skip_reembedding(self):
        self.folder_store.configure_initial_root("Documents")

        f1 = self.work / "alpha.txt"
        f2 = self.work / "beta.txt"
        f1.write_text("Python alpha guide.", encoding="utf-8")
        f2.write_text("Budget beta sheet.", encoding="utf-8")

        self.reconciler.reconcile_all(apply_directly=True)
        encode_before = self.encoder.calls

        # Offline rename changing stem updates only chunk 0 (1 encode call) and updates searchability.
        f1_renamed = self.work / "alpha_renamed.txt"
        f1.rename(f1_renamed)
        r_file = self.reconciler.reconcile_all(apply_directly=True)
        self.assertEqual(r_file.renamed, 1)
        self.assertEqual(r_file.created, 0)
        self.assertEqual(r_file.deleted, 0)
        self.assertEqual(self.encoder.calls, encode_before + 1)
        self.assertEqual(len(self.bm25.bm25_search("renamed", 5)), 1)

        # Entire folder moved to Documents/Projects (same filename stems -> 0 extra embeddings for moved files).
        encode_before_dir = self.encoder.calls
        moved_dir = self.docs / "Projects"
        self.work.rename(moved_dir)
        extra = moved_dir / "gamma.txt"
        extra.write_text("Resume gamma.", encoding="utf-8")

        r_dir = self.reconciler.reconcile_directory_move(
            self.work, moved_dir, apply_directly=True
        )
        self.assertEqual(r_dir.renamed, 2)
        self.assertEqual(r_dir.created, 1)
        self.assertEqual(r_dir.deleted, 0)
        # Encoder only called once for the 1 brand-new file gamma.txt.
        self.assertEqual(self.encoder.calls, encode_before_dir + 1)
        self.assertIsNotNone(
            self.index_manager.get_document_by_path(moved_dir / "alpha_renamed.txt")
        )
        self.assertIsNotNone(
            self.index_manager.get_document_by_path(moved_dir / "beta.txt")
        )
        self.assertIsNotNone(self.index_manager.get_document_by_path(extra))

    def test_missed_events_recovered_and_unselected_pruned(self):
        self.folder_store.configure_initial_root("Documents")

        doc_a = self.docs / "a.txt"
        doc_b = self.backup / "b.txt"
        doc_a.write_text("Python a.", encoding="utf-8")
        doc_b.write_text("Python backup.", encoding="utf-8")
        self.reconciler.reconcile_all(apply_directly=True)
        self.assertEqual(self.semantic.count(), 1)
        self.assertIsNone(self.index_manager.get_document_by_path(doc_b))

        # Simulate missed create + missed delete inside Documents (event-loss recovery).
        missed_new = self.work / "missed.txt"
        missed_new.write_text("Resume missed file.", encoding="utf-8")
        doc_a.unlink()

        r_sub = self.reconciler.reconcile_directory(self.docs, apply_directly=True)
        self.assertEqual(r_sub.created, 1)
        self.assertEqual(r_sub.deleted, 1)
        self.assertIsNotNone(self.index_manager.get_document_by_path(missed_new))

        # Recovering to DocumentsBackup indexes doc_b and prunes missed_new on completion.
        self.folder_store.initiate_recovery("user_requested")
        self.assertTrue(self.folder_store.begin_root_recovery("DocumentsBackup").ok)
        self.reconciler.reconcile_all(apply_directly=True)
        self.assertIsNotNone(self.index_manager.get_document_by_path(doc_b))
        self.assertIsNone(self.index_manager.get_document_by_path(missed_new))

        # Outside-home folder can also be selected via recovery and indexed recursively.
        out_nested = self.outside / "SubOutside"
        out_nested.mkdir(exist_ok=True)
        outside_doc = out_nested / "ext.txt"
        outside_doc.write_text("External recursive doc.", encoding="utf-8")
        self.folder_store.initiate_recovery("user_requested")
        self.assertTrue(self.folder_store.begin_root_recovery(self.outside).ok)
        self.reconciler.reconcile_all(apply_directly=True)
        self.assertIsNotNone(self.index_manager.get_document_by_path(outside_doc))
        self.assertIsNone(self.index_manager.get_document_by_path(doc_b))

    def test_reparse_point_skipped_and_inaccessible_dir_preserved(self):
        self.folder_store.configure_initial_root("Documents")

        valid_doc = self.work / "safe.txt"
        valid_doc.write_text("Python safe document.", encoding="utf-8")
        self.reconciler.reconcile_all(apply_directly=True)
        self.assertEqual(self.semantic.count(), 1)

        # Create a junction pointing outside root -> must never be scanned.
        junction = self.docs / "OutLink"
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(self.outside)],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0 and junction.exists():
            (self.outside / "leak.txt").write_text("Secret outside.", encoding="utf-8")

        # Simulate PermissionError on Documents\Work -> must NOT delete safe.txt!
        real_scandir = os.scandir

        def guarded_scandir(path):
            if os.path.normcase(str(path)) == os.path.normcase(str(self.work)):
                raise PermissionError("Access denied")
            return real_scandir(path)

        with patch("os.scandir", side_effect=guarded_scandir):
            r = self.reconciler.reconcile_all(apply_directly=True)

        self.assertGreaterEqual(r.skipped_errors, 1)
        self.assertEqual(r.deleted, 0)
        self.assertIsNotNone(self.index_manager.get_document_by_path(valid_doc))
        self.assertIsNone(
            self.index_manager.get_document_by_path(junction / "leak.txt")
        )
        # Inaccessible directory path is recorded in failed_files without enumerating children.
        self.assertIn(str(self.work), self.folder_store.list_failed_files())

        # Once accessible again, reconciliation clears it from failed_files.
        r_ok = self.reconciler.reconcile_all(apply_directly=True)
        self.assertNotIn(str(self.work), self.folder_store.list_failed_files())
        self.assertIsNotNone(self.reconciler.get_last_reconciled_at())
        _ = r_ok

    def test_handled_inaccessible_path_still_completes_cycle_and_updates_last_reconciled_at(self):
        self.folder_store.configure_initial_root("Documents")
        safe = self.docs / "safe.txt"
        safe.write_text("Python safe.", encoding="utf-8")

        reconcile_queue = ReconciliationQueue()
        watchdog_queue = CoalescingEventQueue(debounce_seconds=0.0, validator=self.validator)
        async_reconciler = Reconciler(
            folder_store=self.folder_store,
            index_manager=self.index_manager,
            validator=self.validator,
            reconcile_queue=reconcile_queue,
            clock=self.clock,
        )
        worker = IndexingWorker(
            index_manager=self.index_manager,
            folder_store=self.folder_store,
            reconcile_queue=reconcile_queue,
            watchdog_queue=watchdog_queue,
            reconciler=async_reconciler,
            retry_attempts=0,
            retry_delay=0.0,
        )
        try:
            real_scandir = os.scandir

            def guarded_scandir(path):
                if os.path.normcase(str(path)) == os.path.normcase(str(self.work)):
                    raise PermissionError("Access denied")
                return real_scandir(path)

            with patch("os.scandir", side_effect=guarded_scandir):
                report = async_reconciler.reconcile_all(apply_directly=False)
            self.assertGreaterEqual(report.skipped_errors, 1)
            self.assertIn(str(self.work), self.folder_store.list_failed_files())

            while reconcile_queue.is_active():
                worker.process_next()
            worker.process_next()  # allow completion check if needed

            self.assertIsNotNone(async_reconciler.get_last_reconciled_at())
            self.assertFalse(async_reconciler.is_periodic_due(interval_seconds=86400))
        finally:
            worker.stop()
            reconcile_queue.close()
            watchdog_queue.close()

    def test_fresh_unconfigured_preserves_index_while_completed_recovery_prunes(self):
        # Fresh installation (root never configured): pre-indexed doc stays intact.
        legacy = self.docs / "baseline.txt"
        legacy.write_text("Python baseline doc.", encoding="utf-8")
        self.index_manager.index_file(legacy)
        self.assertFalse(self.folder_store.has_configured_root())

        r_fresh = self.reconciler.reconcile_all(apply_directly=True)
        self.assertEqual(r_fresh.deleted, 0)
        self.assertIsNotNone(self.index_manager.get_document_by_path(legacy))

        # Initial setup -> initiating recovery preserves legacy until new root completes.
        self.folder_store.configure_initial_root("Documents")
        self.assertTrue(self.folder_store.has_configured_root())
        self.folder_store.initiate_recovery("user_requested")
        r_waiting = self.reconciler.reconcile_all(apply_directly=True)
        self.assertTrue(r_waiting.recovery_required)
        self.assertIsNotNone(self.index_manager.get_document_by_path(legacy))

        # Completing recovery to Downloads prunes obsolete Documents/baseline.txt!
        self.assertTrue(self.folder_store.begin_root_recovery("Downloads").ok)
        self.reconciler.reconcile_all(apply_directly=True)
        self.assertIsNone(self.index_manager.get_document_by_path(legacy))

    def test_overlapping_reconcile_requests_preserved_sequentially_without_overwriting(self):
        self.folder_store.configure_initial_root("Documents")
        f1 = self.docs / "one.txt"
        f1.write_text("Python one.", encoding="utf-8")

        reconcile_queue = ReconciliationQueue()
        watchdog_queue = CoalescingEventQueue(debounce_seconds=0.0, validator=self.validator)
        async_reconciler = Reconciler(
            folder_store=self.folder_store,
            index_manager=self.index_manager,
            validator=self.validator,
            reconcile_queue=reconcile_queue,
            clock=self.clock,
        )
        worker = IndexingWorker(
            index_manager=self.index_manager,
            folder_store=self.folder_store,
            reconcile_queue=reconcile_queue,
            watchdog_queue=watchdog_queue,
            reconciler=async_reconciler,
        )
        try:
            r1 = async_reconciler.reconcile_all(apply_directly=False)
            self.assertFalse(r1.deferred)
            self.assertTrue(reconcile_queue.is_active())

            # Full request followed by directory request while active:
            # active cycle state preserved and full follow-up is not lost by dir request!
            f2 = self.downloads / "two.txt"
            f2.write_text("Resume two.", encoding="utf-8")
            self.folder_store.initiate_recovery("user_requested")
            self.assertTrue(self.folder_store.begin_root_recovery(".").ok)

            r_full2 = async_reconciler.reconcile_all(apply_directly=False)
            self.assertTrue(r_full2.deferred)
            r_dir = async_reconciler.reconcile_directory(self.docs, apply_directly=False)
            self.assertTrue(r_dir.deferred)

            # Drain cycle 1 (cancelled on set_root) + replacement full cycle sequentially.
            while (
                reconcile_queue.is_active()
                or reconcile_queue.has_pending_completion()
                or reconcile_queue.pending_count() > 0
            ):
                worker.process_next()

            self.assertIsNotNone(self.index_manager.get_document_by_path(f1))
            self.assertIsNotNone(self.index_manager.get_document_by_path(f2))
        finally:
            worker.stop()
            reconcile_queue.close()
            watchdog_queue.close()

    def test_failed_file_removed_on_recovery_and_on_confirmed_deletion(self):
        self.folder_store.configure_initial_root("Documents")
        locked = self.docs / "locked_offer.txt"
        locked.write_text("Python offer letter.", encoding="utf-8")

        # Simulate PermissionError during index_file -> recorded in failed_files.
        with patch.object(
            self.index_manager, "index_file", side_effect=PermissionError("Locked")
        ):
            r1 = self.reconciler.reconcile_all(apply_directly=True)
        self.assertEqual(r1.skipped_errors, 1)
        self.assertIn(str(locked), self.folder_store.list_failed_files())

        # Recovery when readable clears failed_files.
        r2 = self.reconciler.reconcile_all(apply_directly=True)
        self.assertEqual(r2.skipped_errors, 0)
        self.assertEqual(self.folder_store.list_failed_files(), [])

        # Confirm deletion removes stale entry from failed_files.
        ghost = self.docs / "ghost_locked.txt"
        self.folder_store.add_failed_file(ghost)
        self.reconciler.reconcile_all(apply_directly=True)
        self.assertEqual(self.folder_store.list_failed_files(), [])

    def test_folder_selection_changes_during_reconciliation_use_snapshot_safely(self):
        self.folder_store.configure_initial_root("Documents")
        doc_a = self.docs / "a.txt"
        dl_b = self.downloads / "b.txt"
        backup_c = self.backup / "c.txt"
        doc_a.write_text("Python in Documents.", encoding="utf-8")
        dl_b.write_text("Resume in Downloads.", encoding="utf-8")
        backup_c.write_text("Budget in Backup.", encoding="utf-8")

        # Pre-index Downloads/b.txt as if it existed, then transition root mid-scan.
        self.index_manager.index_file(dl_b)

        real_scandir = os.scandir

        def switch_to_parent_mid_scan(path):
            if os.path.normcase(str(path)) == os.path.normcase(str(self.docs)):
                self.folder_store.initiate_recovery("user_requested")
                self.folder_store.begin_root_recovery(".")
            return real_scandir(path)

        # Changing root mid-scan cancels r1 promptly without corrupting snapshot
        # or falsely deleting Downloads/b.txt; last_reconciled_at is not updated yet.
        with patch("os.scandir", side_effect=switch_to_parent_mid_scan):
            r1 = self.reconciler.reconcile_all(apply_directly=True)
        self.assertTrue(r1.selection_changed)
        self.assertTrue(r1.cancelled)
        self.assertEqual(r1.deleted, 0)
        self.assertIsNone(self.reconciler.get_last_reconciled_at())
        self.assertIsNotNone(self.index_manager.get_document_by_path(dl_b))

        # Subsequent reconciliation uses updated parent root and indexes DocumentsBackup too.
        r2 = self.reconciler.reconcile_all(apply_directly=True)
        self.assertFalse(r2.selection_changed)
        self.assertFalse(r2.cancelled)
        self.assertIsNotNone(self.index_manager.get_document_by_path(doc_a))
        self.assertIsNotNone(self.index_manager.get_document_by_path(dl_b))
        self.assertIsNotNone(self.index_manager.get_document_by_path(backup_c))
        self.assertIsNotNone(self.reconciler.get_last_reconciled_at())

        # Switching to Documents mid-scan cancels r3 before deleting Backup/Downloads.
        switched = {"done": False}

        def switch_to_docs_mid_scan(path):
            if (
                not switched["done"]
                and os.path.normcase(str(path)) == os.path.normcase(str(self.docs))
            ):
                switched["done"] = True
                self.folder_store.initiate_recovery("user_requested")
                self.folder_store.begin_root_recovery("Documents")
            return real_scandir(path)

        with patch("os.scandir", side_effect=switch_to_docs_mid_scan):
            r3 = self.reconciler.reconcile_all(apply_directly=True)
        self.assertTrue(r3.selection_changed)
        self.assertTrue(r3.cancelled)
        self.assertIsNotNone(self.index_manager.get_document_by_path(backup_c))

        # Next reconciliation prunes Downloads and DocumentsBackup cleanly.
        r4 = self.reconciler.reconcile_all(apply_directly=True)
        self.assertFalse(r4.selection_changed)
        self.assertIsNone(self.index_manager.get_document_by_path(dl_b))
        self.assertIsNone(self.index_manager.get_document_by_path(backup_c))
        self.assertIsNotNone(self.index_manager.get_document_by_path(doc_a))

    def test_queue_dispatch_and_periodic_schedule_separate_from_last_usn(self):
        self.folder_store.configure_initial_root("Documents")
        note = self.docs / "queued.txt"
        note.write_text("Python queued reconciliation.", encoding="utf-8")

        # Verify legacy app_checkpoint.last_usn stays untouched.
        self.index_manager.conn.execute(
            "UPDATE app_checkpoint SET last_usn = 999 WHERE id = 1"
        )
        self.index_manager.conn.commit()

        reconcile_queue = ReconciliationQueue()
        watchdog_queue = CoalescingEventQueue(
            debounce_seconds=1.5, validator=self.validator
        )
        async_reconciler = Reconciler(
            folder_store=self.folder_store,
            index_manager=self.index_manager,
            validator=self.validator,
            reconcile_queue=reconcile_queue,
            clock=self.clock,
        )
        worker = IndexingWorker(
            index_manager=self.index_manager,
            folder_store=self.folder_store,
            reconcile_queue=reconcile_queue,
            watchdog_queue=watchdog_queue,
            reconciler=async_reconciler,
            retry_attempts=1,
            retry_delay=0.01,
        )
        try:
            self.assertTrue(async_reconciler.is_periodic_due(interval_seconds=86400))
            report = async_reconciler.reconcile_all(apply_directly=False)
            self.assertEqual(report.created, 1)
            # Not marked reconciled until worker finishes processing the queue.
            self.assertIsNone(async_reconciler.get_last_reconciled_at())
            self.assertEqual(watchdog_queue.pending_count(), 0)
            self.assertEqual(self.semantic.count(), 0)

            self.assertTrue(worker.process_next())
            self.assertEqual(self.semantic.count(), 1)
            self.assertIsNotNone(async_reconciler.get_last_reconciled_at())

            # Periodic interval check with fake clock.
            self.assertFalse(async_reconciler.is_periodic_due(interval_seconds=86400))
            self.clock.advance(86401)
            self.assertTrue(async_reconciler.is_periodic_due(interval_seconds=86400))

            last_usn = self.index_manager.conn.execute(
                "SELECT last_usn FROM app_checkpoint WHERE id = 1"
            ).fetchone()[0]
            self.assertEqual(last_usn, 999)
        finally:
            worker.stop()
            reconcile_queue.close()
            watchdog_queue.close()


if __name__ == "__main__":
    unittest.main()

