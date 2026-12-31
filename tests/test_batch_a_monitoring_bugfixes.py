"""Focused regression tests for Batch A monitoring, ledger, worker, and recovery bug fixes."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app.core.index_manager import IndexOperationResult
from app.monitoring.event_queue import (
    CoalescingEventQueue,
    DesiredState,
    EntryStatus,
)
from app.monitoring.events import EventType, MonitorEvent
from app.monitoring.folder_store import (
    FolderStore,
    RECOVERY_ACTIVE,
    RECOVERY_CROSS_VOLUME,
    RECOVERY_REQUIRED,
    RECOVERY_SAME_VOLUME,
    RECOVERY_TEMP_UNAVAILABLE,
)
from app.monitoring.path_validator import PathValidator, RootHealthResult
from app.monitoring.reconcile_queue import ReconciliationQueue
from app.monitoring.worker import IndexingWorker


class _StubIndexManager:
    def __init__(self, result: IndexOperationResult):
        self._result = result

    def index_file(self, *args, **kwargs):
        return self._result

    def delete_file(self, *args, **kwargs):
        return self._result

    def rename_or_move(self, *args, **kwargs):
        return self._result

    def rename_doc_by_id(self, *args, **kwargs):
        return self._result

    def maybe_optimize(self, *args, **kwargs):
        return False


class TestBatchAEventQueueFixes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "root"
        self.root.mkdir()
        self.validator = PathValidator(root_dir=self.root)
        self.queue = CoalescingEventQueue(
            validator=self.validator,
            debounce_seconds=0.0,
        )
        self.queue.set_active_generation(1)

    def tearDown(self):
        self.queue.close()
        self._tmp.cleanup()

    def _ev(self, etype: EventType, path: Path, dest: Path | None = None, source: str = "watchdog"):
        return MonitorEvent(
            event_type=etype,
            path=str(path),
            dest_path=str(dest) if dest is not None else None,
            is_directory=etype.is_directory_event,
            source=source,
            root_generation=1,
        )

    def _file_entry(self, path: Path):
        key = (1, self.validator.path_key(path))
        return self.queue._file_ledger[key]

    def _dir_entry(self, path: Path):
        key = (1, self.validator.path_key(path))
        return self.queue._dir_ledger[key]

    def test_unlink_move_dest_requeues_source_and_modify_preserves_link(self):
        a = self.root / "a.txt"
        b = self.root / "b.txt"
        self.queue.enqueue(self._ev(EventType.FILE_MOVED, a, b))
        self.assertEqual(self._file_entry(a).move_role, "src")
        self.assertFalse(self._file_entry(a).queued)

        # MODIFY on pending move destination must preserve the move link.
        self.queue.enqueue(self._ev(EventType.FILE_MODIFIED, b))
        self.assertEqual(self._file_entry(b).last_event_type, EventType.FILE_MOVED)
        self.assertEqual(self._file_entry(a).move_role, "src")
        self.assertEqual(self._file_entry(a).peer_key, self._file_entry(b).key)

        # CREATE replacing pending move destination must unlink AND re-enqueue source A as DELETED.
        self.queue.enqueue(self._ev(EventType.FILE_CREATED, b))
        a_entry = self._file_entry(a)
        self.assertIsNone(a_entry.move_id)
        self.assertEqual(a_entry.desired_state, DesiredState.DELETED)
        self.assertEqual(a_entry.status, EntryStatus.PENDING)
        self.assertTrue(a_entry.queued)

    def test_linked_move_peer_released_from_processing_on_stale_dir(self):
        d1 = self.root / "d1"
        d2 = self.root / "d2"
        d1.mkdir()
        d2.mkdir()
        src = d1 / "a.txt"
        dst = d2 / "a.txt"

        dir_seq = self.queue.enqueue(self._ev(EventType.DIR_MOVED, d1, d2))
        d2_key = (1, self.validator.path_key(d2))
        self.queue.enqueue(
            self._ev(EventType.FILE_MOVED, src, dst, source="dir_expand"),
            origin_dir_key=d2_key,
            origin_dir_seq=dir_seq,
        )

        # Drain the directory event first so claim_next claims the file move.
        claimed_dir = self.queue.claim_next()
        self.assertIsNotNone(claimed_dir)
        self.queue.complete_attempt(claimed_dir, succeeded=True)

        claimed_move = self.queue.claim_next()
        self.assertIsNotNone(claimed_move)
        self.assertEqual(self._file_entry(src).status, EntryStatus.PROCESSING)

        # Supersede d2 with a newer DIR_DELETED -> stale_dir=True during completion.
        self.queue.enqueue(self._ev(EventType.DIR_DELETED, d2))
        self.queue.complete_attempt(claimed_move, succeeded=True)

        src_entry = self._file_entry(src)
        self.assertNotEqual(src_entry.status, EntryStatus.PROCESSING)

        # Subsequent live event for src must be accepted and queued.
        self.queue.enqueue(self._ev(EventType.FILE_CREATED, src))
        self.assertTrue(self._file_entry(src).queued)

    def test_dir_deleted_matches_pending_dir_moved_by_dest_path(self):
        p = self.root / "P"
        p_sub = p / "sub"
        q = self.root / "Q"
        q_sub = q / "sub"

        # Case A: P\sub -> Q\sub (Q outside P), then DIR_DELETED(P): Q\sub move must stay pending.
        self.queue.enqueue(self._ev(EventType.DIR_MOVED, p_sub, q_sub))
        self.queue.enqueue(self._ev(EventType.DIR_DELETED, p))
        q_sub_entry = self._dir_entry(q_sub)
        self.assertEqual(q_sub_entry.event_type, EventType.DIR_MOVED)
        self.assertEqual(q_sub_entry.status, EntryStatus.PENDING)
        self.assertTrue(q_sub_entry.queued)

        # Case B: R\sub -> P2\sub (R outside P2), then DIR_DELETED(P2): P2\sub cancelled & R\sub deleted!
        p2 = self.root / "P2"
        p2_sub = p2 / "sub"
        r_sub = self.root / "R" / "sub"
        self.queue.enqueue(self._ev(EventType.DIR_MOVED, r_sub, p2_sub))
        self.queue.enqueue(self._ev(EventType.DIR_DELETED, p2))
        self.assertEqual(self._dir_entry(p2_sub).status, EntryStatus.CLEAN)
        r_sub_entry = self._dir_entry(r_sub)
        self.assertEqual(r_sub_entry.event_type, EventType.DIR_DELETED)
        self.assertEqual(r_sub_entry.status, EntryStatus.PENDING)
        self.assertTrue(r_sub_entry.queued)

    def test_stale_dir_expand_never_overwrites_newer_live_file_event(self):
        d1 = self.root / "D1"
        d2 = self.root / "D2"
        dir_seq = self.queue.enqueue(self._ev(EventType.DIR_MOVED, d1, d2))
        d2_key = (1, self.validator.path_key(d2))

        f_src = d1 / "x.txt"
        f_dst = d2 / "x.txt"
        # Live create arrives on f_src and live delete arrives on f_other AFTER dir_seq.
        f_other = d2 / "other.txt"
        self.queue.enqueue(self._ev(EventType.FILE_CREATED, f_src))
        self.queue.enqueue(self._ev(EventType.FILE_DELETED, f_other))

        # Stale dir_expand tries to overwrite f_other with FILE_CREATED -> ignored.
        self.queue.enqueue(
            self._ev(EventType.FILE_CREATED, f_other, source="dir_expand"),
            origin_dir_key=d2_key,
            origin_dir_seq=dir_seq,
        )
        self.assertEqual(self._file_entry(f_other).desired_state, DesiredState.DELETED)

        # Stale dir_expand FILE_MOVED(f_src -> f_dst) must preserve live f_src and index f_dst.
        self.queue.enqueue(
            self._ev(EventType.FILE_MOVED, f_src, f_dst, source="dir_expand"),
            origin_dir_key=d2_key,
            origin_dir_seq=dir_seq,
        )
        self.assertEqual(self._file_entry(f_src).desired_state, DesiredState.PRESENT)
        self.assertIsNone(self._file_entry(f_src).move_id)
        self.assertEqual(self._file_entry(f_dst).desired_state, DesiredState.PRESENT)
        self.assertEqual(self._file_entry(f_dst).last_event_type, EventType.FILE_CREATED)

    def test_retarget_on_dir_delete_clears_cross_dir_src_origin(self):
        d = self.root / "D"
        e = self.root / "E"
        dir_seq = self.queue.enqueue(self._ev(EventType.DIR_MOVED, d, e))
        e_key = (1, self.validator.path_key(e))
        src = d / "a.txt"
        dst = e / "a.txt"
        self.queue.enqueue(
            self._ev(EventType.FILE_MOVED, src, dst, source="dir_expand"),
            origin_dir_key=e_key,
            origin_dir_seq=dir_seq,
        )
        self.queue.enqueue(self._ev(EventType.DIR_DELETED, e))
        src_entry = self._file_entry(src)
        self.assertEqual(src_entry.desired_state, DesiredState.DELETED)
        self.assertIsNone(src_entry.origin_dir_key)
        self.assertIsNone(src_entry.origin_dir_seq)


class TestBatchARecoveryAndWorkerFixes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root_a = self.base / "RootA"
        self.root_b = self.base / "RootB"
        self.root_a.mkdir()
        self.root_b.mkdir()
        self.db_path = self.base / "search.db"
        self.validator = PathValidator(root_dir=self.root_a)
        self.store = FolderStore(db_path=self.db_path, validator=self.validator)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_mark_temporarily_unavailable_does_not_overwrite_recovering_state(self):
        self.store.configure_initial_root(self.root_a)
        self.store.initiate_recovery(reason="test")
        res = self.store.begin_root_recovery(self.root_b)
        self.assertIn(res.recovery_state, (RECOVERY_SAME_VOLUME, RECOVERY_CROSS_VOLUME))

        self.store.mark_temporarily_unavailable("volume_disconnected")
        self.assertEqual(self.store.get_recovery_state(), res.recovery_state)

        # Confirm abort_recovery_to_required restores previous root.
        self.store.abort_recovery_to_required("missing")
        self.assertEqual(self.store.get_recovery_state(), RECOVERY_REQUIRED)
        self.assertEqual(self.store.get_root(), self.root_a)

    def test_folder_store_ro_uri_handles_hash_character_in_path(self):
        hash_dir = self.base / "proj#1"
        hash_dir.mkdir()
        hash_db = hash_dir / "search.db"
        writer = FolderStore(db_path=hash_db, validator=self.validator)
        try:
            writer.configure_initial_root(self.root_a)
        finally:
            writer.close()

        reader = FolderStore(db_path=hash_db, validator=self.validator, read_only=True)
        try:
            self.assertEqual(reader.get_root(), self.root_a)
        finally:
            reader.close()
        # No truncated file created at base / "proj".
        self.assertFalse((self.base / "proj").exists())

    def test_worker_retries_and_protects_reconcile_unknown_inaccessible(self):
        self.store.configure_initial_root(self.root_a)
        rq = ReconciliationQueue()
        wq = CoalescingEventQueue(validator=self.validator, debounce_seconds=0.0)
        gen = self.store.get_root_generation()
        wq.set_active_generation(gen)
        target = self.root_a / "f.txt"
        idx = _StubIndexManager(
            IndexOperationResult(status="unknown_inaccessible", path=str(target))
        )
        worker = IndexingWorker(
            idx,
            self.store,
            rq,
            wq,
            retry_attempts=0,
            retry_delay=0.0,
        )
        ev = MonitorEvent(
            event_type=EventType.FILE_CREATED,
            path=str(target),
            source="reconciler",
            root_generation=gen,
        )
        cid = rq.begin_cycle(self.store.get_selection_version(), is_full=False, root_generation=gen)
        rq.enqueue(ev, cycle_id=cid)
        popped = rq.pop_ready()
        self.assertIsNotNone(popped)
        worker._handle_queue_event(popped, queue=rq, from_reconcile=True, claimed=None)
        self.assertEqual(worker.processed_count, 0)
        self.assertIn(os.path.normcase(os.path.normpath(str(target))), {
            os.path.normcase(os.path.normpath(p)) for p in self.store.list_failed_files()
        })
        self.assertTrue(
            any(
                os.path.normcase(os.path.normpath(p))
                == os.path.normcase(os.path.normpath(str(target)))
                for p in rq._cycle_protected_paths
            )
        )
        wq.close()

    def test_worker_shutdown_does_not_mark_failed_entry_clean(self):
        self.store.configure_initial_root(self.root_a)
        rq = ReconciliationQueue()
        wq = CoalescingEventQueue(validator=self.validator, debounce_seconds=0.0)
        gen = self.store.get_root_generation()
        wq.set_active_generation(gen)
        target = self.root_a / "locked.txt"
        wq.enqueue(
            MonitorEvent(
                event_type=EventType.FILE_MODIFIED,
                path=str(target),
                source="watchdog",
                root_generation=gen,
            )
        )
        claimed = wq.claim_next()
        self.assertIsNotNone(claimed)

        class _RaisingIdx(_StubIndexManager):
            def index_file(self, *args, **kwargs):
                worker._stop_event.set()
                raise PermissionError("shutdown mid-read")

        worker = IndexingWorker(
            _RaisingIdx(IndexOperationResult(status="indexed", path=str(target))),
            self.store,
            rq,
            wq,
            retry_attempts=1,
            retry_delay=0.0,
        )
        worker._handle_queue_event(
            claimed.event, queue=wq, from_reconcile=False, claimed=claimed
        )
        entry = wq._file_ledger[(gen, self.validator.path_key(target))]
        self.assertNotEqual(entry.status, EntryStatus.CLEAN)
        wq.close()

    def test_activate_watchdog_releases_held_dispatch_when_reconcile_idle(self):
        from app.monitoring.monitor_manager import MonitorManager

        mgr = MonitorManager(
            db_path=self.base / "mgr.db",
            lance_dir=self.base / "mgr_lance",
            root_dir=self.root_a,
        )
        try:
            mgr.folder_store.configure_initial_root(self.root_a)
            mgr.reconcile_queue.set_startup_mode(True)
            mgr.watchdog_queue.set_hold_live_dispatch(True)
            mgr._activate_watchdog_for_active_state_locked(
                mgr.folder_store.get_root_generation()
            )
            self.assertFalse(mgr.watchdog_queue.is_live_dispatch_held())
        finally:
            mgr.close()

    def test_reconciler_protects_transient_error_files_in_scan(self):
        from app.monitoring.reconciler import Reconciler
        from app.core.index_manager import IndexManager
        from app.search_methods.keyword_search import Bm25Search
        from app.search_methods.semantic_search import SemanticSearch

        self.store.configure_initial_root(self.root_a)
        doc_path = self.root_a / "busy.txt"
        doc_path.write_text("hello", encoding="utf-8")
        db_conn = sqlite3.connect(self.db_path, check_same_thread=False)
        try:
            bm25 = Bm25Search(conn=db_conn)
            sem = SemanticSearch(db_path=self.base / "lance_rec")
            idx = IndexManager(bm25, sem)
            rq = ReconciliationQueue()
            rec = Reconciler(self.store, idx, validator=self.validator, reconcile_queue=rq)
            orig_lstat = os.lstat

            def _flaky_lstat(p, *args, **kwargs):
                if Path(p) == doc_path:
                    raise OSError(32, "sharing violation")
                return orig_lstat(p, *args, **kwargs)

            with patch("app.monitoring.reconciler.os.lstat", side_effect=_flaky_lstat):
                report = rec.reconcile_all(apply_directly=False)
            self.assertGreaterEqual(report.skipped_errors, 1)
            self.assertTrue(
                any(
                    os.path.normcase(os.path.normpath(p))
                    == os.path.normcase(os.path.normpath(str(doc_path)))
                    for p in report.protected_paths
                )
            )
        finally:
            db_conn.close()


if __name__ == "__main__":
    unittest.main()
