"""Focused Stage 3 & Stage 4 tests: moves, batched dir expansion, origin_dir_seq invalidation,
startup baseline/dispatch gate, and cross-path reconciliation move matrix.
"""

from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

from app.config import EMBEDDING_DIM
from app.core.index_manager import IndexManager
from app.monitoring.event_queue import (
    CoalescingEventQueue,
    DesiredState,
    EntryStatus,
)
from app.monitoring.events import EventType, MonitorEvent
from app.monitoring.folder_store import FolderStore
from app.monitoring.monitor_manager import MonitorManager
from app.monitoring.path_validator import PathValidator
from app.monitoring.reconcile_queue import ReconciliationQueue
from app.monitoring.reconciler import Reconciler
from app.monitoring.worker import IndexingWorker
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch


class _DeterministicEncoder:
    def __init__(self):
        self.calls = 0

    def encode(self, texts, batch_size=8, show_progress_bar=False):
        self.calls += 1
        if isinstance(texts, str):
            texts = [texts]
        vecs = []
        for t in texts:
            seed = sum(ord(ch) for ch in str(t)) % 97 + 1
            v = np.zeros(EMBEDDING_DIM, dtype=np.float32)
            v[seed % EMBEDDING_DIM] = 1.0
            norm = np.linalg.norm(v)
            vecs.append(v / norm if norm else v)
        return np.asarray(vecs, dtype=np.float32)


class _FakeObserver:
    def __init__(self, on_start=None):
        self._alive = False
        self._on_start = on_start

    def schedule(self, handler, path, recursive=True):
        self.handler = handler
        self.path = path

    def start(self):
        self._alive = True
        if self._on_start is not None:
            self._on_start(self)

    def stop(self):
        self._alive = False

    def join(self, timeout=None):
        return None

    def is_alive(self):
        return self._alive


class TestStage3MovesAndDirectoryExpansion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "docs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = Path(self.tmp.name) / "search.db"
        self.lance_dir = Path(self.tmp.name) / "lancedb"
        self.encoder = _DeterministicEncoder()
        self.validator = PathValidator(root_dir=self.root)
        placeholder = sqlite3.connect(":memory:")
        bm25 = Bm25Search(placeholder)
        semantic = SemanticSearch(db_path=self.lance_dir, encoder=self.encoder)
        self.index_manager = IndexManager(
            bm25_obj=bm25,
            semantic_obj=semantic,
            db_path=self.db_path,
            validator=self.validator,
            stability_wait=0.0,
        )
        if bm25.conn is not placeholder:
            placeholder.close()
        self.folder_store = FolderStore(conn=self.index_manager.conn, validator=self.validator)
        self.folder_store.configure_initial_root(self.root)
        self.gen = self.folder_store.get_root_generation()
        self.reconcile_queue = ReconciliationQueue()
        self.ledger = CoalescingEventQueue(validator=self.validator)
        self.ledger.set_active_generation(self.gen)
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
            watchdog_queue=self.ledger,
            reconciler=self.reconciler,
            retry_attempts=2,
            retry_delay=0.0,
        )

    def tearDown(self):
        self.worker.stop()
        self.ledger.close()
        self.reconcile_queue.close()
        self.folder_store.close()
        self.index_manager.close()
        self.tmp.cleanup()

    def _drain_worker(self, limit: int = 50):
        for _ in range(limit):
            if not self.worker.process_next():
                break

    def test_rapid_move_chains_delete_and_source_recreate(self):
        a = self.root / "a.txt"
        b = self.root / "b.txt"
        c = self.root / "c.txt"
        a.write_text("Original alpha content.", encoding="utf-8")
        self.index_manager.index_file(a, root_generation=self.gen)

        # A -> B -> C collapses cleanly to move(A -> C).
        self.ledger.enqueue(MonitorEvent(EventType.FILE_MOVED, str(a), dest_path=str(b), root_generation=self.gen))
        self.ledger.enqueue(MonitorEvent(EventType.FILE_MOVED, str(b), dest_path=str(c), root_generation=self.gen))
        a.rename(c)
        self._drain_worker()
        self.assertIsNone(self.index_manager.get_document_by_path(a, root_generation=self.gen))
        self.assertIsNone(self.index_manager.get_document_by_path(b, root_generation=self.gen))
        self.assertIsNotNone(self.index_manager.get_document_by_path(c, root_generation=self.gen))

        # C -> B then DELETE B must delete C cleanly.
        self.ledger.enqueue(MonitorEvent(EventType.FILE_MOVED, str(c), dest_path=str(b), root_generation=self.gen))
        self.ledger.enqueue(MonitorEvent(EventType.FILE_DELETED, str(b), root_generation=self.gen))
        c.unlink()
        self._drain_worker()
        self.assertIsNone(self.index_manager.get_document_by_path(c, root_generation=self.gen))
        self.assertIsNone(self.index_manager.get_document_by_path(b, root_generation=self.gen))

        # Create A, move A -> B, then immediately recreate unrelated A: neither doc lost!
        a.write_text("First A content.", encoding="utf-8")
        self.index_manager.index_file(a, root_generation=self.gen)
        a.rename(b)
        a.write_text("Brand new unrelated A content.", encoding="utf-8")
        self.ledger.enqueue(MonitorEvent(EventType.FILE_MOVED, str(a), dest_path=str(b), root_generation=self.gen))
        self.ledger.enqueue(MonitorEvent(EventType.FILE_CREATED, str(a), root_generation=self.gen))
        self._drain_worker()
        self.assertIsNotNone(self.index_manager.get_document_by_path(a, root_generation=self.gen))
        self.assertIsNotNone(self.index_manager.get_document_by_path(b, root_generation=self.gen))

    def test_directory_move_superseded_mid_expansion_invalidates_already_enqueued_children(self):
        reports = self.root / "Reports"
        archives = self.root / "Archives"
        reports.mkdir()
        for name in ("r1.txt", "r2.txt", "r3.txt", "r4.txt"):
            f = reports / name
            f.write_text(f"Report document {name} content.", encoding="utf-8")
            self.index_manager.index_file(f, root_generation=self.gen)

        # Rename Reports -> Archives and enqueue DIR_MOVED.
        reports.rename(archives)
        dir_seq = self.ledger.enqueue(
            MonitorEvent(
                EventType.DIR_MOVED,
                str(reports),
                dest_path=str(archives),
                is_directory=True,
                root_generation=self.gen,
            )
        )
        assert dir_seq is not None
        dir_key = (self.gen, self.validator.path_key(archives))

        # Expand batch 1 (only first 2 items enqueued before superseding event arrives).
        self.reconciler.expand_directory_move(
            reports,
            archives,
            ledger=self.ledger,
            dir_key=dir_key,
            dir_seq=dir_seq,
            root_generation=self.gen,
            batch_size=2,
        )
        # Worker claims first child (Archives/r1.txt) while DIR_DELETED(Archives) arrives!
        claimed_child = self.ledger.claim_next()
        # Drain dir item first if it popped.
        if claimed_child is not None and claimed_child.kind == "dir":
            self.ledger.complete_attempt(claimed_child, succeeded=True)
            claimed_child = self.ledger.claim_next()
        assert claimed_child is not None and claimed_child.kind == "file"
        guard = self.ledger.make_publication_guard(claimed_child)

        # Supersede with DIR_DELETED(Archives) BEFORE commit!
        self.ledger.enqueue(
            MonitorEvent(
                EventType.DIR_DELETED,
                str(archives),
                is_directory=True,
                root_generation=self.gen,
            )
        )

        # Already-claimed child's begin_commit MUST fail (origin_dir_seq invalidated)!
        self.assertFalse(guard.begin_commit())
        self.ledger.complete_attempt(claimed_child, succeeded=True)

        # Subsequent batch expansion with old dir_seq MUST abort immediately.
        res_stale = self.reconciler.expand_directory_move(
            reports,
            archives,
            ledger=self.ledger,
            dir_key=dir_key,
            dir_seq=dir_seq,
            root_generation=self.gen,
            batch_size=2,
        )
        self.assertEqual(res_stale["aborted"], 1)

        # Now let worker drain DIR_DELETED(Archives) (which also expands orig_src_dir Reports).
        self._drain_worker()
        self.assertEqual(self.index_manager.get_all_documents(root_generation=self.gen), [])

    def test_directory_move_chained_reports_archives_docs_preserves_orig_src(self):
        reports = self.root / "Reports"
        archives = self.root / "Archives"
        docs = self.root / "Docs"
        reports.mkdir()
        (reports / "q1.txt").write_text("Quarterly summary text.", encoding="utf-8")
        self.index_manager.index_file(reports / "q1.txt", root_generation=self.gen)

        reports.rename(archives)
        archives.rename(docs)
        self.ledger.enqueue(
            MonitorEvent(
                EventType.DIR_MOVED,
                str(reports),
                dest_path=str(archives),
                is_directory=True,
                root_generation=self.gen,
            )
        )
        self.ledger.enqueue(
            MonitorEvent(
                EventType.DIR_MOVED,
                str(archives),
                dest_path=str(docs),
                is_directory=True,
                root_generation=self.gen,
            )
        )
        self._drain_worker()
        self.assertIsNone(self.index_manager.get_document_by_path(reports / "q1.txt", root_generation=self.gen))
        self.assertIsNone(self.index_manager.get_document_by_path(archives / "q1.txt", root_generation=self.gen))
        self.assertIsNotNone(self.index_manager.get_document_by_path(docs / "q1.txt", root_generation=self.gen))

    def test_incomplete_directory_move_preserves_uncertain_docs(self):
        reports = self.root / "Reports"
        archives = self.root / "Archives"
        reports.mkdir()
        f = reports / "keep.txt"
        f.write_text("Must preserve if destination unreadable.", encoding="utf-8")
        self.index_manager.index_file(f, root_generation=self.gen)
        reports.rename(archives)

        seq = self.ledger.enqueue(
            MonitorEvent(
                EventType.DIR_MOVED,
                str(reports),
                dest_path=str(archives),
                is_directory=True,
                root_generation=self.gen,
            )
        )
        assert seq is not None
        dir_key = (self.gen, self.validator.path_key(archives))

        # Simulate PermissionError while traversing destination.
        with patch("app.monitoring.reconciler.os.scandir", side_effect=PermissionError("denied")):
            self.reconciler.expand_directory_move(
                reports,
                archives,
                ledger=self.ledger,
                dir_key=dir_key,
                dir_seq=seq,
                root_generation=self.gen,
            )
        # Original indexed doc must still exist (no destructive delete queued!).
        self.assertIsNotNone(self.index_manager.get_document_by_path(f, root_generation=self.gen))

    def test_live_file_edit_clears_origin_dir_seq(self):
        reports = self.root / "Reports"
        reports.mkdir()
        f = reports / "note.txt"
        f.write_text("Original note.", encoding="utf-8")
        dseq = self.ledger.enqueue(
            MonitorEvent(EventType.DIR_CREATED, str(reports), is_directory=True, root_generation=self.gen)
        )
        assert dseq is not None
        dkey = (self.gen, self.validator.path_key(reports))
        self.ledger.enqueue(
            MonitorEvent(EventType.FILE_CREATED, str(f), source="dir_expand", root_generation=self.gen),
            origin_dir_key=dkey,
            origin_dir_seq=dseq,
        )
        # Direct live user edit promotes the entry (clears origin_dir_seq).
        self.ledger.enqueue(
            MonitorEvent(EventType.FILE_MODIFIED, str(f), source="watchdog", root_generation=self.gen)
        )
        entry = self.ledger.get_entry(str(f), root_generation=self.gen)
        assert entry is not None
        self.assertIsNone(entry.origin_dir_key)
        self.assertIsNone(entry.origin_dir_seq)

    def test_cross_path_reconciliation_move_matrix(self):
        # Row 2: A live CREATE (new unrelated file) while B still holds original moved file!
        a = self.root / "a.txt"
        b = self.root / "b.txt"
        a.write_text("Original moved content alpha beta.", encoding="utf-8")
        orig = self.index_manager.index_file(a, root_generation=self.gen)
        assert orig.document_id is not None
        orig_doc = self.index_manager.get_document_by_id(orig.document_id)
        assert orig_doc is not None

        # Simulate offline move A -> B, then Watchdog captures brand-new unrelated A during startup.
        a.rename(b)
        a.write_text("Completely new unrelated file at A.", encoding="utf-8")
        baseline = self.ledger.capture_baseline_seq()
        self.ledger.set_hold_live_dispatch(True)
        self.ledger.enqueue(
            MonitorEvent(EventType.FILE_CREATED, str(a), source="watchdog", root_generation=self.gen)
        )

        cid = self.reconcile_queue.begin_cycle(
            selection_version=self.folder_store.get_selection_version(),
            is_full=True,
            root_generation=self.gen,
            baseline_seq=baseline,
        )
        self.reconcile_queue.enqueue(
            MonitorEvent(
                EventType.FILE_MOVED,
                str(a),
                dest_path=str(b),
                source="reconciler",
                root_generation=self.gen,
                src_doc_id=orig_doc.id,
                src_volume_id=orig_doc.volume_id,
                src_file_id=orig_doc.file_id,
                baseline_seq=baseline,
            ),
            cycle_id=cid,
        )
        self.reconcile_queue.finish_enqueueing(cid, scan_succeeded=True, clean_scan=True)

        # Drain reconcile (gate held while reconcile runs, then released when complete).
        self._drain_worker()
        # Gate must now be OPEN and live A must execute!
        self.assertFalse(self.ledger.is_live_dispatch_held())
        self._drain_worker()

        doc_a = self.index_manager.get_document_by_path(a, root_generation=self.gen)
        doc_b = self.index_manager.get_document_by_path(b, root_generation=self.gen)
        self.assertIsNotNone(doc_a)
        self.assertIsNotNone(doc_b)
        assert doc_a is not None and doc_b is not None
        self.assertNotEqual(doc_a.id, doc_b.id)
        # B kept original moved file identity (not overwritten by unrelated A).
        self.assertEqual(doc_b.file_id, orig_doc.file_id)
        self.assertNotEqual(doc_a.file_id, doc_b.file_id)


class TestStage4StartupGateAndOverflow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "docs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = Path(self.tmp.name) / "search.db"
        self.lance_dir = Path(self.tmp.name) / "lancedb"
        self.encoder = _DeterministicEncoder()

    def tearDown(self):
        self.tmp.cleanup()

    def test_startup_ordering_captures_baseline_before_watchdog_and_holds_until_applied(self):
        order: list[str] = []
        created_path = self.root / "live_mid_scan.txt"
        existing_path = self.root / "offline.txt"
        existing_path.write_text("Offline file awaiting startup scan.", encoding="utf-8")

        def _on_obs_start(obs):
            order.append("watcher_started")
            # Emit a live Watchdog event IMMEDIATELY on start (testing the baseline race!).
            created_path.write_text("Created right when Watchdog started.", encoding="utf-8")
            obs.handler.on_created(
                type("Ev", (), {"src_path": str(created_path), "is_directory": False})()
            )

        mgr = MonitorManager(
            db_path=self.db_path,
            lance_dir=self.lance_dir,
            root_dir=self.root,
            encoder=self.encoder,
            observer_factory=lambda _on_err: _FakeObserver(on_start=_on_obs_start),
        )
        try:
            mgr.configure_initial_root(self.root)
            mgr.watcher.stop()
            orig_recover = mgr.index_manager.recover_operation_journal
            orig_repair = mgr.index_manager.repair_consistency
            orig_capture = mgr.watchdog_queue.capture_baseline_seq

            def _spy_recover():
                order.append("recover_journal")
                return orig_recover()

            def _spy_repair():
                order.append("repair_consistency")
                return orig_repair()

            def _spy_capture():
                order.append("capture_baseline")
                val = orig_capture()
                # Baseline MUST be 0 (captured BEFORE Watchdog delivered any event!).
                self.assertEqual(val, 0)
                return val

            with (
                patch.object(mgr.index_manager, "recover_operation_journal", side_effect=_spy_recover),
                patch.object(mgr.index_manager, "repair_consistency", side_effect=_spy_repair),
                patch.object(mgr.watchdog_queue, "capture_baseline_seq", side_effect=_spy_capture),
            ):
                mgr.start(reconcile_on_start=True)

            self.assertEqual(
                order[:4],
                ["recover_journal", "repair_consistency", "capture_baseline", "watcher_started"],
            )
            self.assertTrue(mgr.wait_until_idle(timeout=10.0))
            self.assertFalse(mgr.watchdog_queue.is_live_dispatch_held())
            self.assertIsNotNone(mgr.index_manager.get_document_by_path(existing_path))
            self.assertIsNotNone(mgr.index_manager.get_document_by_path(created_path))
            # Exactly one worker thread exists.
            worker_threads = [
                t for t in threading.enumerate() if t.name == "BigOneIndexingWorker"
            ]
            self.assertEqual(len(worker_threads), 1)
        finally:
            mgr.close()

    def test_buffer_overflow_during_startup_reconcile_reruns_before_releasing_gate(self):
        f = self.root / "doc.txt"
        f.write_text("Initial doc.", encoding="utf-8")
        mgr = MonitorManager(
            db_path=self.db_path,
            lance_dir=self.lance_dir,
            root_dir=self.root,
            encoder=self.encoder,
            observer_factory=lambda _on_err: _FakeObserver(),
        )
        try:
            mgr.configure_initial_root(self.root)
            mgr.reconcile_queue.set_startup_mode(True)
            mgr.watchdog_queue.set_hold_live_dispatch(True)
            b0 = mgr.watchdog_queue.capture_baseline_seq()

            scan_calls = {"n": 0}
            orig_reconcile_all = mgr.reconciler.reconcile_all

            def _spy_reconcile(**kwargs):
                scan_calls["n"] += 1
                res = orig_reconcile_all(**kwargs)
                if scan_calls["n"] == 1:
                    # Overflow occurs mid-startup-reconcile -> gate must remain HELD!
                    mgr._on_watcher_root_error(str(self.root), "buffer_overflow")
                return res

            with patch.object(mgr.reconciler, "reconcile_all", side_effect=_spy_reconcile):
                mgr.reconciler.reconcile_all(apply_directly=False, baseline_seq=b0)
                while mgr.reconcile_queue.is_active() or mgr.reconcile_queue.has_pending_completion():
                    mgr.worker.process_next()
                    if scan_calls["n"] == 1:
                        # Gate must STILL be held until follow-up clean cycle finishes!
                        self.assertTrue(mgr.watchdog_queue.is_live_dispatch_held())

            self.assertGreaterEqual(scan_calls["n"], 2)
            self.assertFalse(mgr.watchdog_queue.is_live_dispatch_held())
        finally:
            mgr.close()


if __name__ == "__main__":
    unittest.main()

