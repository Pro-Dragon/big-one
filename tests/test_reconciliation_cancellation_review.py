from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

from app.config import EMBEDDING_DIM
from app.core.index_manager import FileLockedError, IndexManager
from app.core.search_engine import SearchEngine
from app.monitoring.event_queue import CoalescingEventQueue
from app.monitoring.events import EventType, MonitorEvent
from app.monitoring.folder_store import FolderStore
from app.monitoring.path_validator import PathValidator
from app.monitoring.reconcile_queue import ReconciliationQueue
from app.monitoring.reconciler import Reconciler
from app.monitoring.worker import IndexingWorker
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch


class _DeterministicEncoder:
    def __init__(self):
        self.calls = 0

    def encode(self, text, **kwargs):
        self.calls += 1
        items = [text] if isinstance(text, str) else list(text)
        vectors = []
        for item in items:
            low = item.lower()
            vec = np.zeros(EMBEDDING_DIM, dtype=np.float32)
            vec[0] = 1.0 if "python" in low else 0.1
            vec[1] = 1.0 if "secret" in low else 0.1
            vec[2] = 1.0 if "resume" in low else 0.1
            vec[3] = 1.0 if "budget" in low else 0.1
            norm = float(np.linalg.norm(vec))
            vectors.append(vec / norm)
        return np.asarray(vectors, dtype=np.float32)


class TestReconciliationCancellationAndLifecycle(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name)
        self.home = self.base / "home"
        self.docs = self.home / "Documents"
        self.downloads = self.home / "Downloads"
        self.projects = self.home / "Projects"
        self.work = self.docs / "Work"
        self.locked_dir = self.docs / "LockedDir"
        for d in (
            self.docs,
            self.downloads,
            self.projects,
            self.work,
            self.locked_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

        self.db_path = self.base / "search.db"
        self.lance_dir = self.base / "lancedb"
        self.encoder = _DeterministicEncoder()
        self.bm25 = Bm25Search(sqlite3.connect(":memory:"))
        self.semantic = SemanticSearch(db_path=self.lance_dir, encoder=self.encoder)
        self.validator = PathValidator(root_dir=self.home)
        self.index_manager = IndexManager(
            bm25_obj=self.bm25,
            semantic_obj=self.semantic,
            db_path=self.db_path,
            validator=self.validator,
            stability_wait=0.0,
            retry_attempts=2,
            retry_delay=0.0,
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
        self.clock_value = 2000.0
        self.reconciler = Reconciler(
            folder_store=self.folder_store,
            index_manager=self.index_manager,
            validator=self.validator,
            reconcile_queue=self.reconcile_queue,
            clock=lambda: self.clock_value,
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
        self.temp_dir.cleanup()

    def _drain_reconcile(self, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while (
            self.reconcile_queue.is_active()
            or self.reconcile_queue.has_pending_completion()
        ) and time.monotonic() < deadline:
            if not self.worker.process_next():
                time.sleep(0.01)

    # ------------------------------------------------------------------
    # Part A: Selection-change cancellation (requirements 1–13)
    # ------------------------------------------------------------------

    def test_selection_change_cancels_mid_scan_discards_stale_and_restarts(self):
        self.folder_store.configure_initial_root("Downloads")
        d1 = self.docs / "doc1.txt"
        dl1 = self.downloads / "dl1.txt"
        p1 = self.projects / "proj1.txt"
        live = self.projects / "live_wd.txt"
        d1.write_text("Python document one.", encoding="utf-8")
        dl1.write_text("Resume download one.", encoding="utf-8")
        p1.write_text("Budget project one.", encoding="utf-8")
        live.write_text("Python live watchdog.", encoding="utf-8")

        scanned_dirs: list[tuple[int, str]] = []
        active_scopes = 0
        max_concurrent_scopes = 0
        scan_lock = threading.Lock()
        real_scandir = os.scandir
        real_reconcile_scope = self.reconciler._reconcile_scope
        first_scan_gate = threading.Event()
        first_scan_entered = threading.Event()

        def tracking_reconcile_scope(*args, **kwargs):
            nonlocal active_scopes, max_concurrent_scopes
            with scan_lock:
                active_scopes += 1
                max_concurrent_scopes = max(max_concurrent_scopes, active_scopes)
            try:
                return real_reconcile_scope(*args, **kwargs)
            finally:
                with scan_lock:
                    active_scopes -= 1

        def tracking_scandir(path):
            scanned_dirs.append((threading.get_ident(), Path(path).name))
            if Path(path) == self.downloads and not first_scan_entered.is_set():
                first_scan_entered.set()
                first_scan_gate.wait(timeout=3.0)
            return real_scandir(path)

        # Create a sibling sub-file under Downloads so we confirm subdirs are not scanned after cancel.
        dl_sub = self.downloads / "Sub"
        dl_sub.mkdir(exist_ok=True)
        (dl_sub / "sub.txt").write_text("Download subdir.", encoding="utf-8")

        # Enqueue a Watchdog event that must stay queued until AFTER replacement cycle finishes.
        self.watchdog_queue.enqueue(
            MonitorEvent(EventType.FILE_CREATED, str(live), source="watchdog")
        )

        # Also queue a stale directory follow-up that must be discarded upon selection change.
        with patch.object(
            self.reconciler, "_reconcile_scope", side_effect=tracking_reconcile_scope
        ):
            with patch("os.scandir", side_effect=tracking_scandir):
                t = threading.Thread(
                    target=self.reconciler.reconcile_all,
                    kwargs={"apply_directly": False},
                )
                t.start()
                scan_tid = t.ident
                self.assertTrue(first_scan_entered.wait(timeout=2.0))

                # Enqueue an obsolete dir follow-up, then change single root to Projects!
                r_dir = self.reconciler.reconcile_directory(
                    self.downloads, apply_directly=False
                )
                self.assertTrue(r_dir.deferred)

                self.folder_store.initiate_recovery("user_requested")
                self.folder_store.begin_root_recovery("Projects")
                self.assertTrue(self.reconcile_queue.is_cycle_cancelled())

                first_scan_gate.set()
                t.join(timeout=3.0)

            # Cancelled cycle did NOT update last_reconciled_at and must NOT leave stale ops.
            self.assertIsNone(self.reconciler.get_last_reconciled_at())
            self.assertEqual(self.reconcile_queue.pending_count(), 0)
            # Only the root Downloads was scanned on Cycle 1 before cancellation stopped Sub!
            cycle1_scans = [name for tid, name in scanned_dirs if tid == scan_tid]
            self.assertEqual(len(cycle1_scans), 1)
            self.assertNotIn("Sub", cycle1_scans)
            self.assertEqual(self.watchdog_queue.pending_count(), 1)

            # Start worker: replacement full reconciliation runs before Watchdog, then Watchdog resumes.
            self.worker.start()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if (
                    not self.reconcile_queue.is_active()
                    and not self.reconcile_queue.has_pending_completion()
                    and self.watchdog_queue.pending_count() == 0
                    and self.index_manager.get_document_by_path(live) is not None
                ):
                    break
                time.sleep(0.02)

        self.assertEqual(max_concurrent_scopes, 1)
        self.assertIsNone(self.index_manager.get_document_by_path(d1))
        self.assertIsNotNone(self.index_manager.get_document_by_path(p1))
        self.assertIsNotNone(self.index_manager.get_document_by_path(live))
        # Downloads was replaced by Projects -> dl1 was NOT indexed!
        self.assertIsNone(self.index_manager.get_document_by_path(dl1))
        self.assertIsNotNone(self.reconciler.get_last_reconciled_at())
        self.assertEqual(self.folder_store.list_failed_files(), [])

    def test_selection_change_during_drain_preserves_committed_and_discards_pending(self):
        self.folder_store.configure_initial_root("Documents")
        f_first = self.docs / "01_committed.txt"
        f_second = self.docs / "02_pending_discarded.txt"
        f_new_folder = self.downloads / "03_new_folder.txt"
        f_first.write_text("Python first committed.", encoding="utf-8")
        f_second.write_text("Python second pending.", encoding="utf-8")
        f_new_folder.write_text("Resume new folder.", encoding="utf-8")

        entered_first = threading.Event()
        release_first = threading.Event()
        executed_paths: list[str] = []
        real_index = self.index_manager.index_file

        def gated_index(path, **kwargs):
            p = Path(path)
            executed_paths.append(p.name)
            if p.name == "01_committed.txt" and not entered_first.is_set():
                entered_first.set()
                release_first.wait(timeout=3.0)
            return real_index(path, **kwargs)

        with patch.object(self.index_manager, "index_file", side_effect=gated_index):
            self.reconciler.reconcile_all(apply_directly=False)
            self.assertEqual(self.reconcile_queue.pending_count(), 2)

            self.worker.start()
            self.assertTrue(entered_first.wait(timeout=2.0))

            # While 01_committed.txt is executing in-flight and 02_pending_discarded.txt is pending:
            # User initiates recovery and switches to Downloads!
            self.folder_store.initiate_recovery("user_requested")
            self.folder_store.begin_root_recovery("Downloads")
            # 02_pending_discarded.txt must be immediately discarded from Cycle 1's pending queue.
            self.assertEqual(self.reconcile_queue.pending_count(), 0)
            self.assertTrue(self.reconcile_queue.is_cycle_cancelled())

            release_first.set()

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if (
                    not self.reconcile_queue.is_active()
                    and not self.reconcile_queue.has_pending_completion()
                    and self.index_manager.get_document_by_path(f_new_folder) is not None
                ):
                    break
                time.sleep(0.02)

        # Already-committed 01_committed.txt finished cleanly, then Cycle 2 pruned Documents and indexed Downloads!
        self.assertIn("01_committed.txt", executed_paths)
        self.assertNotIn("02_pending_discarded.txt", executed_paths)
        self.assertIsNone(self.index_manager.get_document_by_path(f_first))
        self.assertIsNone(self.index_manager.get_document_by_path(f_second))
        self.assertIsNotNone(self.index_manager.get_document_by_path(f_new_folder))
        self.assertIsNotNone(self.reconciler.get_last_reconciled_at())

    def test_builtin_exclusions_ignored_and_recovery_cancels_and_prunes(self):
        self.folder_store.configure_initial_root("Documents")
        allowed = self.docs / "allowed.txt"
        work_file = self.work / "child_work.txt"
        git_dir = self.docs / ".git"
        git_dir.mkdir(exist_ok=True)
        git_file = git_dir / "ignored_git.txt"
        node_dir = self.docs / "node_modules"
        node_dir.mkdir(exist_ok=True)
        node_file = node_dir / "ignored_node.txt"
        allowed.write_text("Python allowed doc.", encoding="utf-8")
        work_file.write_text("Python child work doc.", encoding="utf-8")
        git_file.write_text("Python internal git excluded.", encoding="utf-8")
        node_file.write_text("Python internal node excluded.", encoding="utf-8")

        self.reconciler.reconcile_all(apply_directly=True)
        self.assertIsNotNone(self.index_manager.get_document_by_path(allowed))
        self.assertIsNotNone(self.index_manager.get_document_by_path(work_file))
        self.assertIsNone(self.index_manager.get_document_by_path(git_file))
        self.assertIsNone(self.index_manager.get_document_by_path(node_file))

        scan_entered = threading.Event()
        scan_gate = threading.Event()
        real_scandir = os.scandir

        def gated_scandir(path):
            if Path(path) == self.docs and not scan_entered.is_set():
                scan_entered.set()
                scan_gate.wait(timeout=3.0)
            return real_scandir(path)

        with patch("os.scandir", side_effect=gated_scandir):
            t = threading.Thread(
                target=self.reconciler.reconcile_all,
                kwargs={"apply_directly": False},
            )
            t.start()
            self.assertTrue(scan_entered.wait(timeout=2.0))

            self.folder_store.initiate_recovery("user_requested")
            res = self.folder_store.begin_root_recovery("Downloads")
            self.assertTrue(res.ok)
            self.assertTrue(self.reconcile_queue.is_cycle_cancelled())

            scan_gate.set()
            t.join(timeout=3.0)

        self._drain_reconcile()
        self.assertIsNone(self.index_manager.get_document_by_path(allowed))
        self.assertIsNone(self.index_manager.get_document_by_path(work_file))

    def test_stale_cycle_enqueue_rejected_after_cancellation(self):
        self.folder_store.configure_initial_root("Documents")
        cycle_id = self.reconcile_queue.begin_cycle(is_full=True)
        assert cycle_id is not None
        self.folder_store.initiate_recovery("user_requested")
        self.folder_store.begin_root_recovery("Downloads")
        self.assertTrue(self.reconcile_queue.is_cycle_cancelled(cycle_id))

        stale_file = self.docs / "stale.txt"
        stale_file.write_text("Stale content.", encoding="utf-8")
        self.reconcile_queue.enqueue_batch(
            [MonitorEvent(EventType.FILE_CREATED, str(stale_file), source="reconciler")],
            cycle_id=cycle_id,
        )
        self.assertEqual(self.reconcile_queue.pending_count(), 0)
        self.reconcile_queue.finish_enqueueing(cycle_id, cancelled=True)

    # ------------------------------------------------------------------
    # Ordinary reconciliation requests must NOT cancel active cycles (14–17)
    # ------------------------------------------------------------------

    def test_ordinary_overflow_periodic_and_dir_requests_do_not_cancel(self):
        self.folder_store.configure_initial_root("Documents")
        d1 = self.docs / "active_doc.txt"
        d1.write_text("Python active cycle doc.", encoding="utf-8")

        cycle_id = self.reconcile_queue.begin_cycle(
            selection_version=self.folder_store.get_selection_version(),
            is_full=True,
        )
        assert cycle_id is not None
        self.reconcile_queue.enqueue(
            MonitorEvent(EventType.FILE_CREATED, str(d1), source="reconciler"),
            cycle_id=cycle_id,
        )
        self.reconcile_queue.finish_enqueueing(cycle_id, scan_succeeded=True)

        # Ordinary directory request (e.g., watchdog overflow / dir reconcile) and periodic full request
        # must coalesce as follow-up WITHOUT cancelling the active cycle or discarding d1!
        r_dir = self.reconciler.reconcile_directory(self.work, apply_directly=False)
        r_periodic = self.reconciler.reconcile_all(apply_directly=False)
        self.assertTrue(r_dir.deferred)
        self.assertTrue(r_periodic.deferred)
        self.assertFalse(self.reconcile_queue.is_cycle_cancelled(cycle_id))
        self.assertEqual(self.reconcile_queue.pending_count(), 1)

        self._drain_reconcile()
        self.assertIsNotNone(self.index_manager.get_document_by_path(d1))
        self.assertIsNotNone(self.reconciler.get_last_reconciled_at())

    # ------------------------------------------------------------------
    # Directory move queue-mode regression tests (18–21)
    # ------------------------------------------------------------------

    def test_reconcile_directory_move_queue_mode_success_failure_cancellation_and_recovery(self):
        self.folder_store.configure_initial_root("Documents")
        src_doc = self.work / "moved_notes.txt"
        src_doc.write_text("Python project notes inside work.", encoding="utf-8")
        self._drain_reconcile()
        # Index initial state directly first
        self.reconciler.reconcile_all(apply_directly=True)
        self.assertIsNotNone(self.index_manager.get_document_by_path(src_doc))

        # 1. Successful queue-mode directory move
        dest_dir = self.docs / "ArchiveWork"
        self.work.rename(dest_dir)
        dest_doc = dest_dir / "moved_notes.txt"
        wd_live = self.docs / "wd_after_dir_move.txt"
        wd_live.write_text("Resume after dir move.", encoding="utf-8")
        self.watchdog_queue.enqueue(
            MonitorEvent(EventType.FILE_CREATED, str(wd_live), source="watchdog")
        )

        r_move = self.reconciler.reconcile_directory_move(
            self.work, dest_dir, apply_directly=False
        )
        self.assertFalse(r_move.deferred)
        self.assertEqual(r_move.renamed, 1)
        # Active queue must finish enqueueing cleanly and process Watchdog after draining move!
        self._drain_reconcile()
        self.assertFalse(self.reconcile_queue.is_active())
        self.assertIsNotNone(self.index_manager.get_document_by_path(dest_doc))
        self.assertIsNone(self.index_manager.get_document_by_path(src_doc))
        # Now Watchdog runs!
        self.assertTrue(self.worker.process_next())
        self.assertIsNotNone(self.index_manager.get_document_by_path(wd_live))

        # 2. Failure during queue-mode directory move must release cycle
        with patch.object(
            self.reconciler,
            "_reconcile_scope",
            side_effect=RuntimeError("boom dir move"),
        ):
            with self.assertRaises(RuntimeError):
                self.reconciler.reconcile_directory_move(
                    dest_dir, self.docs / "Other", apply_directly=False
                )
        self.assertFalse(self.reconcile_queue.is_active())
        self.worker.process_next()  # consumes completion cleanly

        # 3. Cancellation during queue-mode directory move releases cycle & restarts full
        scan_entered = threading.Event()
        scan_gate = threading.Event()
        real_scandir = os.scandir

        def gated_scandir(path):
            if Path(path) == dest_dir and not scan_entered.is_set():
                scan_entered.set()
                scan_gate.wait(timeout=3.0)
            return real_scandir(path)

        with patch("os.scandir", side_effect=gated_scandir):
            t = threading.Thread(
                target=self.reconciler.reconcile_directory_move,
                args=(dest_dir, self.docs / "Other2"),
                kwargs={"apply_directly": False},
            )
            t.start()
            self.assertTrue(scan_entered.wait(timeout=2.0))
            self.folder_store.initiate_recovery("user_requested")
            self.folder_store.begin_root_recovery("Downloads")
            scan_gate.set()
            t.join(timeout=3.0)

        self._drain_reconcile()
        self.assertFalse(self.reconcile_queue.is_active())

        # 4. Subsequent reconciliation starts and completes normally
        r_after = self.reconciler.reconcile_all(apply_directly=False)
        self.assertFalse(r_after.deferred)
        self._drain_reconcile()
        self.assertIsNotNone(self.reconciler.get_last_reconciled_at())

    # ------------------------------------------------------------------
    # Privacy-first inaccessible file & inaccessible directory policy (22–28)
    # ------------------------------------------------------------------

    def test_inaccessible_indexed_file_removed_everywhere_while_inaccessible_dir_preserved(self):
        self.folder_store.configure_initial_root("Documents")
        secret_file = self.docs / "confidential_salary.txt"
        healthy_file = self.docs / "public_guide.txt"
        dir_doc = self.locked_dir / "protected_inside_dir.txt"
        secret_file.write_text("Secret salary confidential bonus 999.", encoding="utf-8")
        healthy_file.write_text("Python public guide notes.", encoding="utf-8")
        dir_doc.write_text("Resume inside locked directory.", encoding="utf-8")

        self.reconciler.reconcile_all(apply_directly=False)
        self._drain_reconcile()

        class _DummyProfiler:
            def checkpoint(self, _label: str) -> None:
                return None

        # Pre-check searchability before access denial
        secret_doc = self.index_manager.get_document_by_path(secret_file)
        assert secret_doc is not None
        secret_doc_id = secret_doc.id
        self.assertIn(secret_doc_id, self.semantic.document_chunk_counts())
        engine = SearchEngine(self.bm25, self.semantic, _DummyProfiler())
        pre_hits = engine.search("confidential", LIMIT=5)
        self.assertGreaterEqual(len(pre_hits), 1)
        self.assertEqual(pre_hits[0]["path"], str(secret_file))

        # Pre-seed failed_files entry for secret_file to verify cleanup removes it too
        self.folder_store.add_failed_file(secret_file)

        real_lstat = os.lstat
        real_scandir = os.scandir

        def guarded_lstat(path, *args, **kwargs):
            if os.path.normcase(os.path.abspath(str(path))) == os.path.normcase(
                str(secret_file)
            ):
                raise PermissionError("Access denied to individual file")
            return real_lstat(path, *args, **kwargs)

        def guarded_scandir(path):
            if os.path.normcase(os.path.abspath(str(path))) == os.path.normcase(
                str(self.locked_dir)
            ):
                raise PermissionError("Access denied to directory")
            return real_scandir(path)

        # Also add another new healthy file to confirm reconciliation keeps processing others
        extra = self.docs / "new_accessible.txt"
        extra.write_text("Budget newly accessible file.", encoding="utf-8")

        enqueued_events: list[MonitorEvent] = []
        orig_enqueue_batch = self.reconcile_queue.enqueue_batch

        def spy_enqueue_batch(events, *, cycle_id=None):
            batch = list(events)
            enqueued_events.extend(batch)
            return orig_enqueue_batch(batch, cycle_id=cycle_id)

        with patch.object(self.reconcile_queue, "enqueue_batch", side_effect=spy_enqueue_batch):
            with patch("os.lstat", side_effect=guarded_lstat), patch(
                "os.scandir", side_effect=guarded_scandir
            ):
                self.reconciler.reconcile_all(apply_directly=False)
            self._drain_reconcile()

        # No duplicate deletion operations for secret_file!
        delete_targets = [
            e.path for e in enqueued_events if e.event_type == EventType.FILE_DELETED
        ]
        self.assertEqual(
            [p for p in delete_targets if os.path.normcase(p) == os.path.normcase(str(secret_file))],
            [str(secret_file)],
        )

        # 22-25: Inaccessible indexed individual file completely gone from SQLite, LanceDB, failed_files, & search!
        self.assertIsNone(self.index_manager.get_document_by_path(secret_file))
        self.assertNotIn(secret_doc_id, self.semantic.document_chunk_counts())
        self.assertEqual(self.bm25.bm25_search("confidential", 5), [])
        self.assertFalse(
            any(
                r["path"] == str(secret_file)
                for r in engine.search("confidential", LIMIT=5)
            )
        )
        self.assertFalse(
            any(r["path"] == str(secret_file) for r in engine.search("salary", LIMIT=5))
        )
        self.assertNotIn(str(secret_file), self.folder_store.list_failed_files())

        # 26: Other accessible files reconciled normally
        self.assertIsNotNone(self.index_manager.get_document_by_path(healthy_file))
        self.assertIsNotNone(self.index_manager.get_document_by_path(extra))

        # 27: Inaccessible directory protected its descendant
        self.assertIsNotNone(self.index_manager.get_document_by_path(dir_doc))
        self.assertIn(str(self.locked_dir), self.folder_store.list_failed_files())

        # 28: Restored directory access removes directory from failed_files cleanly
        self.reconciler.reconcile_all(apply_directly=False)
        self._drain_reconcile()
        self.assertNotIn(str(self.locked_dir), self.folder_store.list_failed_files())
        self.assertIsNotNone(self.index_manager.get_document_by_path(dir_doc))

        # Also test SQLite/LanceDB resilience during privacy deletion (transient LanceDB remove error)
        self.index_manager.index_file(healthy_file)
        with patch.object(
            self.semantic, "remove_document", side_effect=RuntimeError("lance glitch")
        ):
            def deny_healthy(path, *a, **kw):
                if os.path.normcase(os.path.abspath(str(path))) == os.path.normcase(
                    str(healthy_file)
                ):
                    raise PermissionError("Denied")
                return real_lstat(path, *a, **kw)

            with patch("os.lstat", side_effect=deny_healthy):
                self.reconciler.reconcile_all(apply_directly=True)
        self.assertIsNone(self.index_manager.get_document_by_path(healthy_file))
        self.assertFalse(
            any(r["path"] == str(healthy_file) for r in engine.search("public", LIMIT=5))
        )
        self.assertNotIn(str(healthy_file), self.folder_store.list_failed_files())
        repaired = self.index_manager.repair_consistency()
        self.assertGreaterEqual(repaired["orphan_lancedb_docs_removed"], 1)

    def test_cleanup_failed_files_removes_deselected_path_even_on_lstat_error(self):
        self.folder_store.configure_initial_root("Downloads")
        bad_dl = self.downloads / "unreadable_in_removed_folder.pdf"
        self.folder_store.add_failed_file(bad_dl)
        self.folder_store.initiate_recovery("user_requested")
        self.folder_store.begin_root_recovery("Documents")

        real_lstat = os.lstat

        def deny_bad_dl(path, *a, **kw):
            if os.path.normcase(os.path.abspath(str(path))) == os.path.normcase(
                str(bad_dl)
            ):
                raise PermissionError("Cannot lstat")
            return real_lstat(path, *a, **kw)

        with patch("os.lstat", side_effect=deny_bad_dl):
            self.reconciler.reconcile_all(apply_directly=True)
        self.assertNotIn(str(bad_dl), self.folder_store.list_failed_files())

    # ------------------------------------------------------------------
    # Worker lifecycle & setup exception protection (29–32)
    # ------------------------------------------------------------------

    def test_setup_exceptions_and_followup_exception_keep_worker_alive(self):
        self.folder_store.configure_initial_root("Documents")

        # 29a: reconcile_all setup failure after begin_cycle releases cycle
        with patch.object(
            self.folder_store,
            "snapshot_effective_selection",
            side_effect=RuntimeError("snapshot boom"),
        ):
            with self.assertRaises(RuntimeError):
                self.reconciler.reconcile_all(apply_directly=False)
        self.assertFalse(self.reconcile_queue.is_active())
        self.worker.process_next()  # consumes aborted completion

        # 29b: reconcile_directory setup failure after begin_cycle releases cycle
        with patch.object(
            self.validator,
            "inspect_chain",
            side_effect=RuntimeError("inspect boom"),
        ):
            with self.assertRaises(RuntimeError):
                self.reconciler.reconcile_directory(self.docs, apply_directly=False)
        self.assertFalse(self.reconcile_queue.is_active())
        self.worker.process_next()

        # 30: Follow-up reconciliation failure inside worker thread does NOT kill worker!
        doc = self.docs / "survives.txt"
        doc.write_text("Python survives follow-up error.", encoding="utf-8")
        self.worker.start()

        cycle_id = self.reconcile_queue.begin_cycle(
            self.folder_store.get_selection_version(), is_full=True
        )
        assert cycle_id is not None
        # Request a follow-up full scan while Cycle 1 is active
        self.reconciler.reconcile_all(apply_directly=False)

        orig_reconcile_all = self.reconciler.reconcile_all
        calls = {"count": 0}
        failed_once = threading.Event()

        def fail_once_rescan(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                failed_once.set()
                raise RuntimeError("transient follow-up boom")
            return orig_reconcile_all(*args, **kwargs)

        with patch.object(self.reconciler, "reconcile_all", side_effect=fail_once_rescan):
            self.reconcile_queue.finish_enqueueing(cycle_id, scan_succeeded=True)
            self.assertTrue(failed_once.wait(timeout=2.0))
            time.sleep(0.05)

        # Worker is STILL alive, did not spin an infinite retry loop, and handles next request!
        self.assertTrue(self.worker.is_running())
        self.assertEqual(calls["count"], 1)
        self.assertFalse(self.reconcile_queue.is_active())

        self.watchdog_queue.enqueue(
            MonitorEvent(EventType.FILE_CREATED, str(doc), source="watchdog")
        )
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self.index_manager.get_document_by_path(doc) is not None:
                break
            time.sleep(0.02)
        self.assertIsNotNone(self.index_manager.get_document_by_path(doc))

    def test_shutdown_during_cancellation_and_fresh_apply_directly_timestamp(self):
        # 32: Fresh install apply_directly=True updates last_reconciled_at
        self.assertFalse(self.folder_store.has_configured_root())
        self.reconciler.reconcile_all(apply_directly=True)
        self.assertIsNotNone(self.reconciler.get_last_reconciled_at())

        # 31: Shutdown while a cancelled cycle's retryable op fails does not populate failed_files
        self.folder_store.configure_initial_root("Documents")
        doc = self.docs / "shutdown_cancel.txt"
        doc.write_text("Python shutdown cancel test.", encoding="utf-8")

        entered = threading.Event()
        gate = threading.Event()

        def lock_on_doc(path, **kwargs):
            entered.set()
            gate.wait(timeout=3.0)
            raise FileLockedError("Locked at shutdown")

        with patch.object(self.index_manager, "index_file", side_effect=lock_on_doc):
            self.reconciler.reconcile_all(apply_directly=False)
            self.worker.start()
            self.assertTrue(entered.wait(timeout=2.0))
            self.folder_store.initiate_recovery("user_requested")
            self.folder_store.begin_root_recovery("Downloads")
            self.worker._stop_event.set()
            self.reconcile_queue.close()
            gate.set()
            self.worker.stop(timeout=2.0)

        self.assertEqual(self.folder_store.list_failed_files(), [])

    def test_metadata_accessible_but_open_or_extract_permission_error_preserves_index(self):
        self.folder_store.configure_initial_root("Documents")
        doc_open = self.docs / "open_denied.txt"
        doc_extract = self.docs / "extract_denied.txt"
        doc_open.write_text("Python open denied baseline.", encoding="utf-8")
        doc_extract.write_text("Resume extract denied baseline.", encoding="utf-8")

        self.reconciler.reconcile_all(apply_directly=False)
        self._drain_reconcile()
        orig_open_row = self.index_manager.get_document_by_path(doc_open)
        orig_ext_row = self.index_manager.get_document_by_path(doc_extract)
        assert orig_open_row is not None and orig_ext_row is not None
        vectors_before = self.semantic.document_chunk_counts()

        # Modify timestamps/sizes so reconciliation attempts reindexing while lstat succeeds.
        doc_open.write_text("Python open denied updated content.", encoding="utf-8")
        doc_extract.write_text("Resume extract denied updated content.", encoding="utf-8")

        real_open = open

        def deny_open_rb(file, mode="r", *args, **kwargs):
            if (
                os.path.normcase(os.path.abspath(str(file)))
                == os.path.normcase(str(doc_open))
                and "rb" in mode
            ):
                raise PermissionError("Cannot open contents")
            return real_open(file, mode, *args, **kwargs)

        def deny_extract(path):
            if os.path.normcase(os.path.abspath(str(path))) == os.path.normcase(
                str(doc_extract)
            ):
                raise PermissionError("Cannot extract contents")
            return Path(path).read_text(encoding="utf-8")

        with patch("builtins.open", side_effect=deny_open_rb), patch(
            "app.core.index_manager.extraction", side_effect=deny_extract
        ):
            self.reconciler.reconcile_all(apply_directly=False)
            self._drain_reconcile()

        # Metadata was accessible: indexed SQLite rows & LanceDB vectors remain preserved!
        after_open = self.index_manager.get_document_by_path(doc_open)
        after_extract = self.index_manager.get_document_by_path(doc_extract)
        assert after_open is not None and after_extract is not None
        self.assertEqual(after_open.id, orig_open_row.id)
        self.assertEqual(after_extract.id, orig_ext_row.id)
        self.assertIn(orig_open_row.id, self.semantic.document_chunk_counts())
        self.assertIn(orig_ext_row.id, self.semantic.document_chunk_counts())
        self.assertEqual(
            self.semantic.document_chunk_counts()[orig_open_row.id],
            vectors_before[orig_open_row.id],
        )
        self.assertEqual(
            self.semantic.document_chunk_counts()[orig_ext_row.id],
            vectors_before[orig_ext_row.id],
        )

    def test_sharing_and_lock_violations_retry_and_preserve_index(self):
        self.folder_store.configure_initial_root("Documents")
        sharing_doc = self.docs / "sharing_retry.txt"
        lock_doc = self.docs / "lock_stat_violation.txt"
        sharing_doc.write_text("Python sharing violation test.", encoding="utf-8")
        lock_doc.write_text("Resume lock violation test.", encoding="utf-8")

        self.reconciler.reconcile_all(apply_directly=False)
        self._drain_reconcile()
        lock_row = self.index_manager.get_document_by_path(lock_doc)
        assert lock_row is not None

        # 1. Sharing violation (32) / Lock violation (33) during open() retries and succeeds
        sharing_doc.write_text("Python sharing updated after retry.", encoding="utf-8")
        real_open = open
        attempts = {"count": 0}

        def flaky_sharing_open(file, mode="r", *args, **kwargs):
            if (
                os.path.normcase(os.path.abspath(str(file)))
                == os.path.normcase(str(sharing_doc))
                and "rb" in mode
            ):
                attempts["count"] += 1
                err = OSError("Sharing or lock violation")
                if attempts["count"] == 1:
                    err.winerror = 32
                    raise err
                if attempts["count"] == 2:
                    err.winerror = 33
                    raise err
            return real_open(file, mode, *args, **kwargs)

        retry_mgr = IndexManager(
            bm25_obj=self.bm25,
            semantic_obj=self.semantic,
            db_path=self.db_path,
            validator=self.validator,
            stability_wait=0.0,
            retry_attempts=4,
            retry_delay=0.0,
        )
        try:
            with patch("builtins.open", side_effect=flaky_sharing_open):
                res = retry_mgr.index_file(sharing_doc)
            self.assertEqual(res.status, "updated")
            self.assertEqual(attempts["count"], 3)
        finally:
            retry_mgr.close()

        # 2. Sharing/lock violation (32/33) on os.lstat during scan preserves indexed data
        real_lstat = os.lstat

        def lock_lstat(path, *args, **kwargs):
            if os.path.normcase(os.path.abspath(str(path))) == os.path.normcase(
                str(lock_doc)
            ):
                err = PermissionError("Lock violation during stat")
                err.winerror = 33
                raise err
            return real_lstat(path, *args, **kwargs)

        with patch("os.lstat", side_effect=lock_lstat):
            self.reconciler.reconcile_all(apply_directly=False)
            self._drain_reconcile()

        self.assertIsNotNone(self.index_manager.get_document_by_path(lock_doc))
        self.assertIn(lock_row.id, self.semantic.document_chunk_counts())
        self.assertIn(str(lock_doc), self.folder_store.list_failed_files())


if __name__ == "__main__":
    unittest.main()

