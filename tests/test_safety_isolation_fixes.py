"""Comprehensive regression & failure-injection tests for recovery and search isolation fixes (A-F)."""

import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

from app.core.index_manager import IndexManager
from app.core.retrieval import retrive_docs
from app.core.search_engine import SearchEngine
from app.core.search_policy import (
    SearchUnavailableError,
    resolve_eligible_document_ids,
)
from app.monitoring.event_queue import CoalescingEventQueue
from app.monitoring.events import EventType, MonitorEvent
from app.monitoring.folder_store import (
    FolderStore,
    RECOVERY_ACTIVE,
    RECOVERY_CLEANING_OBSOLETE,
    RECOVERY_CROSS_VOLUME,
    RECOVERY_REQUIRED,
    RECOVERY_SAME_VOLUME,
)
from app.monitoring.monitor_manager import MonitorManager
from app.monitoring.path_validator import PathValidator
from app.monitoring.reconcile_queue import ReconciliationQueue
from app.monitoring.reconciler import Reconciler
from app.monitoring.worker import IndexingWorker
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch


class DeterministicEncoder:
    """Fast 384-D deterministic encoder with call counter for isolated tests."""

    def __init__(self, dim: int = 384):
        self.dim = dim
        self.calls = 0

    def encode(self, texts, **_kwargs):
        self.calls += 1
        items = [texts] if isinstance(texts, str) else list(texts)
        rows = []
        for item in items:
            low = item.lower()
            base = [
                1.0 if "alpha" in low else 0.1,
                1.0 if "beta" in low else 0.1,
                1.0 if "gamma" in low else 0.1,
                1.0 if "delta" in low else 0.1,
            ]
            if self.dim > 4:
                base.extend([0.0] * (self.dim - 4))
            rows.append(base[: self.dim])
        return np.asarray(rows, dtype=np.float32)


class _DummyProfiler:
    def checkpoint(self, _label: str) -> None:
        return None


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class TestSearchGenerationIsolation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.root_a = self.base / "RootA"
        self.root_b = self.base / "RootB"
        self.home.mkdir()
        self.root_a.mkdir()
        self.root_b.mkdir()
        self.db_path = self.base / "search.db"
        self.lance_dir = self.base / "lancedb"
        self.encoder = DeterministicEncoder()

    def tearDown(self):
        self.tmp.cleanup()

    def _new_manager(self, **kwargs) -> MonitorManager:
        defaults = dict(
            db_path=self.db_path,
            lance_dir=self.lance_dir,
            root_dir=self.home,
            debounce_seconds=0.02,
            periodic_poll_seconds=0.05,
            recovery_retry_interval=0.1,
            stability_wait=0.0,
            retry_attempts=2,
            retry_delay=0.01,
            encoder=self.encoder,
        )
        defaults.update(kwargs)
        return MonitorManager(**defaults)

    def test_cross_volume_search_isolation_and_top_n_and_no_duplicates(self):
        # Populate RootA (G_old) with shared terms and shared filenames.
        old_files = []
        for idx in range(5):
            p = self.root_a / f"shared_{idx}.txt"
            p.write_text(f"Alpha shared old volume doc {idx}. " * 3, encoding="utf-8")
            old_files.append(p)

        # Populate RootB (G_new) with new-volume docs (different content & shared filename).
        for idx in range(2):
            p = self.root_b / f"shared_{idx}.txt"
            p.write_text(f"Alpha beta gamma new volume doc {idx}.", encoding="utf-8")

        def fake_stat_vol(path):
            return "aaaa111122223333" if "RootA" in str(path) else "bbbb111122223333"

        mgr = self._new_manager()
        try:
            with patch(
                "app.monitoring.path_validator.stat_volume_id", side_effect=fake_stat_vol
            ), patch(
                "app.monitoring.folder_store.stat_volume_id", side_effect=fake_stat_vol
            ):
                self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
                mgr.reconciler.reconcile_all(apply_directly=True)
                self.assertEqual(mgr.folder_store.get_searchable_generation(), 1)

                # Active generation search returns only RootA docs.
                active_hits = mgr.search("alpha", limit=10)
                self.assertEqual(len(active_hits), 5)
                self.assertTrue(all("RootA" in h["path"] for h in active_hits))

                # Begin cross-volume recovery into RootB while recovery is INCOMPLETE.
                mgr.initiate_recovery("user_requested")
                res = mgr.recover_root(self.root_b, apply_directly=False)
                self.assertTrue(res.ok)
                self.assertEqual(res.recovery_state, RECOVERY_CROSS_VOLUME)
                new_gen = res.root_generation

                # Directly insert a partial G_new doc into RootB + simulate identical path doc.
                mgr.index_manager.index_file(
                    self.root_b / "shared_0.txt",
                    root_generation=new_gen,
                    search_generation=new_gen,
                )
                dup_new_only = self.root_a / "shared_0.txt"
                # Insert a G_new row with the SAME path as G_old (swapped drive scenario).
                mgr.index_manager.index_file(
                    dup_new_only,
                    force=True,
                    root_generation=new_gen,
                    search_generation=new_gen,
                )

                # During RECOVERING_CROSS_VOLUME, search is disabled by policy AND internal searchable_generation stays 1!
                with self.assertRaises(SearchUnavailableError):
                    mgr.search("alpha", limit=10)
                with self.assertRaises(SearchUnavailableError):
                    mgr.bm25.bm25_search("gamma", 10)
                elig, allowed_mid = resolve_eligible_document_ids(
                    mgr.index_manager.conn, require_available=False
                )
                self.assertFalse(elig.search_enabled)
                self.assertEqual(elig.searchable_generation, 1)
                self.assertEqual(
                    mgr.bm25.bm25_search("gamma", 10, searchable_generation=elig.searchable_generation),
                    [],
                )
                sem_ids = {
                    cid
                    for cid, _ in mgr.semantic.semantic_search(
                        "gamma", 10, allowed_doc_ids=allowed_mid
                    )
                }
                new_doc_b = mgr.index_manager.get_document_by_path(
                    self.root_b / "shared_0.txt", root_generation=new_gen
                )
                assert new_doc_b is not None
                b_chunks = {
                    int(r[0])
                    for r in mgr.index_manager.conn.execute(
                        "SELECT chunk_id FROM bm25_chunk_stats WHERE document_id = ?",
                        (new_doc_b.id,),
                    ).fetchall()
                }
                self.assertTrue(sem_ids.isdisjoint(b_chunks))

                # Even if recovery is cancelled back to RECOVERY_REQUIRED, search stays disabled & old stays intact.
                mgr.cancel_recovery("aborted")
                with self.assertRaises(SearchUnavailableError):
                    mgr.search("alpha", limit=10)
                self.assertEqual(mgr.status()["indexed_documents"], 5)

                # Now perform clean recovery pausing inside CLEANING_OBSOLETE before deletes finish.
                res2 = mgr.recover_root(self.root_b, apply_directly=False)
                self.assertTrue(res2.ok)
                with patch.object(
                    mgr.semantic, "remove_documents", side_effect=RuntimeError("pause cleanup")
                ):
                    mgr.reconciler.reconcile_all(apply_directly=True)
                self.assertEqual(
                    mgr.folder_store.get_recovery_state(), RECOVERY_CLEANING_OBSOLETE
                )

                # In CLEANING_OBSOLETE, search stays disabled while internal searchable_generation points ONLY to new RootB docs!
                with self.assertRaises(SearchUnavailableError):
                    mgr.search("alpha", limit=2)
                elig_clean, eligible_ids = resolve_eligible_document_ids(
                    mgr.index_manager.conn, require_available=False
                )
                self.assertFalse(elig_clean.search_enabled)
                root_b_ids = {
                    d.id
                    for d in mgr.index_manager.get_all_documents()
                    if "RootB" in d.path
                }
                self.assertEqual(set(eligible_ids), root_b_ids)
                self.assertEqual(
                    retrive_docs({c: 1.0 for c in b_chunks}, 5, conn=mgr.index_manager.conn, enforce_policy=False, searchable_generation=elig_clean.searchable_generation),
                    [],
                )

                # Completing cleanup restores ACTIVE and re-enables search with only RootB docs and no old top-N starvation!
                mgr.reconciler.drain_pending_cleanup()
                self.assertEqual(mgr.folder_store.get_recovery_state(), RECOVERY_ACTIVE)
                hits_restored = mgr.search("alpha", limit=2)
                self.assertEqual(len(hits_restored), 2)
                self.assertTrue(all("RootB" in h["path"] for h in hits_restored))
        finally:
            mgr.close()

    def test_same_volume_incremental_promotion_visibility_during_and_after_failure(self):
        stay = self.root_a / "stay_alpha.txt"
        move_src = self.root_a / "moved_beta.txt"
        stay.write_text("Alpha stable existing doc.", encoding="utf-8")
        move_src.write_text("Beta existing moved doc.", encoding="utf-8")

        mgr = self._new_manager()
        try:
            self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
            mgr.reconciler.reconcile_all(apply_directly=True)
            stay_doc = mgr.index_manager.get_document_by_path(stay)
            move_doc = mgr.index_manager.get_document_by_path(move_src)
            assert stay_doc is not None and move_doc is not None

            # Enter same-volume recovery into RootB (relocate move_src -> RootB, add brand new delta).
            mgr.initiate_recovery("user_requested")
            move_dst = self.root_b / "moved_beta.txt"
            move_src.rename(move_dst)
            brand_new = self.root_b / "brand_new_delta.txt"
            brand_new.write_text("Delta incomplete brand new doc.", encoding="utf-8")

            res = mgr.recover_root(self.root_b, apply_directly=False)
            self.assertTrue(res.ok)
            self.assertEqual(res.recovery_state, RECOVERY_SAME_VOLUME)
            new_gen = res.root_generation

            # Incrementally promote move_doc into new_gen (simulating in-progress same-volume recovery)
            # and index brand_new into new_gen while stay_doc stays unpromoted at old gen!
            mgr.index_manager.rename_or_move(
                move_src,
                move_dst,
                source_root_generation=None,
                target_root_generation=new_gen,
            )
            mgr.index_manager.index_file(
                brand_new,
                root_generation=new_gen,
                search_generation=new_gen,
            )

            # Search is rejected while RECOVERING_SAME_VOLUME, while internal policy tracks promoted moved doc & unpromoted old doc (brand new hidden)!
            with self.assertRaises(SearchUnavailableError):
                mgr.search("beta", limit=5)
            elig, allowed_ids = resolve_eligible_document_ids(
                mgr.index_manager.conn, require_available=False
            )
            self.assertFalse(elig.search_enabled)
            beta_bm25 = mgr.bm25.bm25_search(
                "beta", 5, searchable_generation=elig.searchable_generation
            )
            self.assertEqual(len(beta_bm25), 1)
            self.assertEqual(
                mgr.bm25.bm25_search("delta", 5, searchable_generation=elig.searchable_generation),
                [],
            )
            delta_sem = mgr.semantic.semantic_search(
                "delta",
                5,
                allowed_doc_ids=allowed_ids,
            )
            delta_doc = mgr.index_manager.get_document_by_path(brand_new, root_generation=new_gen)
            assert delta_doc is not None
            delta_chunk_ids = {
                int(r[0])
                for r in mgr.index_manager.conn.execute(
                    "SELECT chunk_id FROM bm25_chunk_stats WHERE document_id = ?",
                    (delta_doc.id,),
                ).fetchall()
            }
            self.assertTrue({cid for cid, _ in delta_sem}.isdisjoint(delta_chunk_ids))
        finally:
            mgr.close()


class TestRecoveryIsolationAndEvents(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.root_a = self.base / "RootA"
        self.root_b = self.base / "RootB"
        self.home.mkdir()
        self.root_a.mkdir()
        self.root_b.mkdir()
        self.db_path = self.base / "search.db"
        self.lance_dir = self.base / "lancedb"
        self.encoder = DeterministicEncoder()

    def tearDown(self):
        self.tmp.cleanup()

    def _new_manager(self, **kwargs) -> MonitorManager:
        defaults = dict(
            db_path=self.db_path,
            lance_dir=self.lance_dir,
            root_dir=self.home,
            debounce_seconds=0.02,
            periodic_poll_seconds=0.05,
            recovery_retry_interval=0.1,
            stability_wait=0.0,
            retry_attempts=2,
            retry_delay=0.01,
            encoder=self.encoder,
        )
        defaults.update(kwargs)
        return MonitorManager(**defaults)

    def test_directory_events_and_reconcile_blocked_during_recovery_and_periodic_retries(self):
        sub = self.root_a / "Sub"
        sub.mkdir()
        old_doc = sub / "important.txt"
        old_doc.write_text("Alpha preserved sub document.", encoding="utf-8")

        b_locked = self.root_b / "LockedSub"
        b_locked.mkdir()
        (b_locked / "later.txt").write_text("Beta becomes accessible.", encoding="utf-8")

        def fake_stat_vol(path):
            return "aaaa111122223333" if "RootA" in str(path) else "bbbb111122223333"

        # Keep RECOVERING_CROSS_VOLUME unfinished via transient root unavailability (e.g. disconnected drive), then restore.
        unavail = {"on": True}
        real_classify = None

        mgr = self._new_manager()
        try:
            real_classify = mgr.validator.classify_root_health

            def fake_classify(path, expected_volume_id=None):
                if unavail["on"] and "RootB" in str(path):
                    from app.monitoring.path_validator import RootHealthResult
                    return RootHealthResult(
                        status="temporarily_unavailable",
                        resolved_path=Path(path),
                        reason="volume_disconnected",
                    )
                return real_classify(path, expected_volume_id=expected_volume_id)

            with patch(
                "app.monitoring.path_validator.stat_volume_id", side_effect=fake_stat_vol
            ), patch(
                "app.monitoring.folder_store.stat_volume_id", side_effect=fake_stat_vol
            ), patch.object(
                mgr.validator, "classify_root_health", side_effect=fake_classify
            ):
                self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
                mgr.start(reconcile_on_start=True)
                self.assertTrue(mgr.wait_until_idle(timeout=4.0))

                mgr.initiate_recovery("user_requested")
                unavail["on"] = False
                # Inject fatal error during first scan so state remains RECOVERING_CROSS_VOLUME cleanly:
                with patch.object(mgr.reconciler, "finalize_recovery_cleanup", return_value=False):
                    res = mgr.recover_root(self.root_b)
                    self.assertTrue(res.ok)
                    self.assertTrue(mgr.wait_until_idle(timeout=4.0))
                self.assertEqual(
                    mgr.folder_store.get_recovery_state(), RECOVERY_CROSS_VOLUME
                )
                cur_gen = mgr.folder_store.get_root_generation()

                # Incomplete recovery: preserved old_doc MUST remain intact!
                self.assertIsNotNone(mgr.index_manager.get_document_by_path(old_doc))

                # Attempt directory reconciliation, dir move, dir delete, dir created, retries during RECOVERING_CROSS_VOLUME:
                r_dir = mgr.reconciler.reconcile_directory(sub, apply_directly=True)
                self.assertFalse(r_dir.clean_scan)
                self.assertGreater(r_dir.skipped_errors, 0)

                r_move = mgr.reconciler.reconcile_directory_move(
                    sub, self.root_b / "SubMoved", apply_directly=True
                )
                self.assertFalse(r_move.clean_scan)
                self.assertGreater(r_move.skipped_errors, 0)

                for evt in (
                    MonitorEvent(EventType.DIR_DELETED, str(sub), is_directory=True, root_generation=cur_gen),
                    MonitorEvent(EventType.DIR_CREATED, str(self.root_b / "NewDir"), is_directory=True, root_generation=cur_gen),
                    MonitorEvent(EventType.DIR_MOVED, str(sub), dest_path=str(self.root_b / "NewDir"), is_directory=True, root_generation=cur_gen),
                    MonitorEvent(EventType.RECONCILE_DIR, str(sub), is_directory=True, root_generation=cur_gen),
                ):
                    mgr.worker._execute_event(evt, from_reconcile=False)

                # Preserved old_doc must STILL be untouched!
                self.assertIsNotNone(mgr.index_manager.get_document_by_path(old_doc))
                self.assertEqual(
                    mgr.folder_store.get_recovery_state(), RECOVERY_CROSS_VOLUME
                )

                # Reconcile retry during recovery fails safely without promoting to ACTIVE.
                stale_rec_evt = MonitorEvent(
                    EventType.FILE_CREATED,
                    str(b_locked / "later.txt"),
                    source="reconciler",
                    root_generation=cur_gen - 1,
                )
                self.assertFalse(
                    mgr.reconcile_queue.requeue_retry(
                        stale_rec_evt, delay_seconds=0.0, max_retries=2
                    )
                )

                # Periodic recovery retry finishes recovery & cleans RootA!
                self.assertTrue(
                    _wait_until(
                        lambda: mgr.folder_store.get_recovery_state() == RECOVERY_ACTIVE
                        and mgr.wait_until_idle(timeout=0.5),
                        timeout=5.0,
                    )
                )
                self.assertIsNone(mgr.index_manager.get_document_by_path(old_doc))
                self.assertIsNotNone(
                    mgr.index_manager.get_document_by_path(b_locked / "later.txt")
                )
        finally:
            mgr.close()

    def test_same_volume_dir_delete_blocked_and_event_generation_isolation(self):
        doc_a = self.root_a / "Sub" / "keep.txt"
        doc_a.parent.mkdir()
        doc_a.write_text("Alpha keep file.", encoding="utf-8")
        b_locked = self.root_b / "LockedSub"
        b_locked.mkdir()
        (b_locked / "wait.txt").write_text("Beta locked.", encoding="utf-8")
        real_scandir = os.scandir

        def deny_b_locked(path):
            if os.path.normcase(str(path)) == os.path.normcase(str(b_locked)):
                raise PermissionError("Locked subdir keeps recovery incomplete")
            return real_scandir(path)

        mgr = self._new_manager()
        try:
            self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
            mgr.start(reconcile_on_start=True)
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))
            gen1 = mgr.folder_store.get_root_generation()

            # Enter RECOVERING_SAME_VOLUME without finishing cleanup yet:
            mgr.initiate_recovery("user_requested")
            with patch.object(mgr.reconciler, "finalize_recovery_cleanup", return_value=False):
                res = mgr.recover_root(self.root_b, apply_directly=False)
                self.assertTrue(res.ok)
                self.assertTrue(mgr.wait_until_idle(timeout=4.0))
            self.assertEqual(mgr.folder_store.get_recovery_state(), RECOVERY_SAME_VOLUME)

            # Missing generation (None) and stale generation rejected on enqueue, retry, & worker execute!
            cur_gen = mgr.folder_store.get_root_generation()
            for bad_gen in (None, gen1, cur_gen + 99):
                for etype in (
                    EventType.FILE_CREATED,
                    EventType.FILE_DELETED,
                    EventType.DIR_DELETED,
                    EventType.DIR_CREATED,
                    EventType.DIR_MOVED,
                    EventType.RECONCILE_DIR,
                ):
                    evt = MonitorEvent(
                        etype,
                        str(doc_a.parent if etype.is_directory_event else doc_a),
                        dest_path=str(self.root_b / "moved") if "MOVED" in etype.name else None,
                        is_directory=etype.is_directory_event,
                        source="watchdog",
                        root_generation=bad_gen,
                    )
                    mgr.watchdog_queue.enqueue(evt, delay_override=0.0)
                    self.assertEqual(mgr.watchdog_queue.pending_count(), 0)
                    self.assertFalse(
                        mgr.watchdog_queue.requeue_retry(evt, delay_seconds=0.0, max_retries=3)
                    )
                    mgr.worker._execute_event(evt, from_reconcile=False)

            self.assertIsNotNone(mgr.index_manager.get_document_by_path(doc_a))

            # Queued Watchdog event from before root switch cannot execute after transition.
            mgr2 = mgr
            self.assertTrue(mgr2.folder_store.get_root_generation() >= cur_gen)
            pre_switch_retry = MonitorEvent(
                EventType.FILE_DELETED,
                str(doc_a),
                source="watchdog",
                root_generation=gen1,
                attempt=0,
            )
            self.assertFalse(
                mgr2.watchdog_queue.requeue_retry(
                    pre_switch_retry, delay_seconds=0.0, max_retries=3
                )
            )
            mgr2.worker._execute_event(pre_switch_retry, from_reconcile=False)
            self.assertIsNotNone(mgr2.index_manager.get_document_by_path(doc_a))

            # Also verify ReconciliationQueue enforces non-None and matching generation when cycle is scoped:
            cid = mgr2.reconcile_queue.begin_cycle(
                selection_version=mgr2.folder_store.get_selection_version(),
                is_full=True,
                root_generation=cur_gen,
            )
            assert cid is not None
            try:
                mgr2.reconcile_queue.enqueue(
                    MonitorEvent(EventType.FILE_CREATED, str(doc_a), source="reconciler", root_generation=None),
                    cycle_id=cid,
                )
                mgr2.reconcile_queue.enqueue_batch(
                    [MonitorEvent(EventType.FILE_CREATED, str(doc_a), source="reconciler", root_generation=gen1)],
                    cycle_id=cid,
                )
                self.assertEqual(mgr2.reconcile_queue.pending_count(), 0)
            finally:
                mgr2.reconcile_queue.abort_cycle(cid)
        finally:
            mgr.close()

    def test_active_missing_and_stale_generation_events_rejected_while_current_accepted(self):
        doc = self.root_a / "live.txt"
        doc.write_text("Alpha initial.", encoding="utf-8")

        mgr = self._new_manager()
        try:
            self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
            mgr.start(reconcile_on_start=True)
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))
            cur_gen = mgr.folder_store.get_root_generation()

            # Missing generation (None) and stale generation (0) rejected even in ACTIVE state.
            missing_evt = MonitorEvent(
                EventType.FILE_DELETED, str(doc), source="watchdog", root_generation=None
            )
            stale_evt = MonitorEvent(
                EventType.FILE_DELETED, str(doc), source="watchdog", root_generation=0
            )
            mgr.watchdog_queue.enqueue(missing_evt, delay_override=0.0)
            mgr.watchdog_queue.enqueue(stale_evt, delay_override=0.0)
            self.assertEqual(mgr.watchdog_queue.pending_count(), 0)
            mgr.worker._execute_event(missing_evt, from_reconcile=False)
            mgr.worker._execute_event(stale_evt, from_reconcile=False)
            self.assertIsNotNone(mgr.index_manager.get_document_by_path(doc))

            # Current generation event accepted and processed normally.
            doc2 = self.root_a / "valid_new.txt"
            doc2.write_text("Beta valid new file.", encoding="utf-8")
            valid_evt = MonitorEvent(
                EventType.FILE_CREATED, str(doc2), source="watchdog", root_generation=cur_gen
            )
            mgr.watchdog_queue.enqueue(valid_evt, delay_override=0.0)
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))
            self.assertIsNotNone(mgr.index_manager.get_document_by_path(doc2))
        finally:
            mgr.close()


class TestLifecycleSerialization(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.root_a = self.base / "RootA"
        self.root_b = self.base / "RootB"
        self.root_c = self.base / "RootC"
        self.home.mkdir()
        self.root_a.mkdir()
        self.root_b.mkdir()
        self.root_c.mkdir()
        self.db_path = self.base / "search.db"
        self.lance_dir = self.base / "lancedb"
        self.encoder = DeterministicEncoder()

    def tearDown(self):
        self.tmp.cleanup()

    def _new_manager(self, **kwargs) -> MonitorManager:
        defaults = dict(
            db_path=self.db_path,
            lance_dir=self.lance_dir,
            root_dir=self.home,
            debounce_seconds=0.02,
            periodic_poll_seconds=0.05,
            recovery_retry_interval=0.1,
            stability_wait=0.0,
            retry_attempts=2,
            retry_delay=0.01,
            encoder=self.encoder,
        )
        defaults.update(kwargs)
        return MonitorManager(**defaults)

    def test_in_flight_timeout_blocks_root_switch_and_cancel_and_external_sync(self):
        doc_a = self.root_a / "slow.txt"
        doc_a.write_text("Alpha slow document.", encoding="utf-8")

        mgr = self._new_manager()
        try:
            self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
            mgr.reconciler.reconcile_all(apply_directly=True)
            gen1 = mgr.folder_store.get_root_generation()
            mgr.initiate_recovery("user_requested")
            gen_req = mgr.folder_store.get_root_generation()

            # Simulate an active Watchdog/reconcile slot that never drains within short timeout.
            mgr.watchdog_queue.enqueue(
                MonitorEvent(EventType.FILE_MODIFIED, str(doc_a), root_generation=gen_req),
                delay_override=0.0,
            )
            with mgr.reconcile_queue._cond:
                mgr.reconcile_queue._watchdog_active = True
            try:
                res = mgr.recover_root(self.root_b, timeout=0.05)
                self.assertFalse(res.ok)
                self.assertEqual(res.reason, "in_flight_timeout")
                # Must NOT switch selected root or start recovery!
                self.assertEqual(mgr.get_root(), self.root_a)
                self.assertEqual(mgr.folder_store.get_recovery_state(), RECOVERY_REQUIRED)

                with self.assertRaises(TimeoutError):
                    mgr.cancel_recovery(timeout=0.05)
                self.assertEqual(mgr.folder_store.get_root_generation(), gen_req)

                # Simulate CLI external write while worker is still blocked -> _sync_external_state_changes refuses to advance!
                mgr.folder_store.begin_root_recovery(self.root_b)
                ext_gen = mgr.folder_store.get_root_generation()
                mgr._sync_external_state_changes(timeout=0.05)
                self.assertNotEqual(mgr._last_seen_generation, ext_gen)
            finally:
                with mgr.reconcile_queue._cond:
                    mgr.reconcile_queue._watchdog_active = False
                    mgr.reconcile_queue._cond.notify_all()
        finally:
            mgr.close()

    def test_begin_cycle_aborts_when_cancelled_while_waiting_on_watchdog(self):
        rq = ReconciliationQueue()
        wq = CoalescingEventQueue(debounce_seconds=0.0)
        try:
            wq.enqueue(MonitorEvent(EventType.FILE_CREATED, "C:\\a.txt", root_generation=1))
            evt = rq.try_acquire_watchdog_event(wq)
            self.assertIsNotNone(evt)
            self.assertTrue(rq.is_watchdog_active())

            results: list[int | None] = []
            entered_wait = threading.Event()
            orig_wait = rq._cond.wait

            def spy_wait(timeout=None):
                entered_wait.set()
                return orig_wait(timeout=timeout)

            with patch.object(rq._cond, "wait", side_effect=spy_wait):
                t = threading.Thread(
                    target=lambda: results.append(
                        rq.begin_cycle(selection_version=1, is_full=True, root_generation=1)
                    )
                )
                t.start()
                self.assertTrue(entered_wait.wait(timeout=2.0))

            # Cancel for recovery -> new generation 5 while begin_cycle was waiting!
            rq.cancel_for_recovery(new_generation=5)
            wq.mark_done(evt)
            rq.release_watchdog_slot()
            t.join(timeout=2.0)

            self.assertEqual(results, [None])
            # Must NOT overwrite _root_generation back to stale 1!
            self.assertEqual(rq._root_generation, 5)
        finally:
            rq.close()
            wq.close()

    def test_concurrent_recoveries_and_health_check_and_cleanup_race_with_periodic(self):
        (self.root_a / "a.txt").write_text("Alpha file A.", encoding="utf-8")
        (self.root_b / "b.txt").write_text("Beta file B.", encoding="utf-8")
        (self.root_c / "c.txt").write_text("Gamma file C.", encoding="utf-8")

        mgr = self._new_manager()
        try:
            self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
            mgr.start(reconcile_on_start=True)
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))

            mgr.initiate_recovery("user_requested")
            outcomes = []
            barrier = threading.Barrier(3)

            def run_rec(target):
                barrier.wait(timeout=2.0)
                outcomes.append(mgr.recover_root(target, apply_directly=False).ok)

            def run_health():
                barrier.wait(timeout=2.0)
                mgr.check_root_health(reconcile_if_recovered=True)

            t1 = threading.Thread(target=run_rec, args=(self.root_b,))
            t2 = threading.Thread(target=run_rec, args=(self.root_c,))
            t3 = threading.Thread(target=run_health)
            t1.start(); t2.start(); t3.start()
            t1.join(timeout=5.0); t2.join(timeout=5.0); t3.join(timeout=5.0)

            self.assertTrue(all(outcomes))
            self.assertTrue(mgr.wait_until_idle(timeout=5.0))
            self.assertEqual(mgr.folder_store.get_recovery_state(), RECOVERY_ACTIVE)
            final_root = mgr.get_root()
            self.assertIn(final_root, (self.root_b, self.root_c))
            # Only final root's documents survive in active generation.
            docs = mgr.index_manager.get_all_documents(
                search_generation=mgr.folder_store.get_searchable_generation()
            )
            self.assertEqual(len(docs), 1)
            self.assertTrue(Path(docs[0].path).parent == final_root)
        finally:
            mgr.close()


class TestPrepareBeforeDeleteAndCorrectnessFixes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.docs = self.home / "Docs"
        self.other = self.home / "Other"
        self.docs.mkdir(parents=True)
        self.other.mkdir(parents=True)
        self.db_path = self.base / "search.db"
        self.lance_dir = self.base / "lancedb"
        self.encoder = DeterministicEncoder()
        self.validator = PathValidator(root_dir=self.home)
        self.bm25 = Bm25Search(__import__("sqlite3").connect(":memory:"))
        self.semantic = SemanticSearch(db_path=self.lance_dir, encoder=self.encoder)
        self.idx = IndexManager(
            bm25_obj=self.bm25,
            semantic_obj=self.semantic,
            db_path=self.db_path,
            validator=self.validator,
            stability_wait=0.0,
            retry_attempts=2,
            retry_delay=0.01,
        )
        self.store = FolderStore(conn=self.idx.conn, validator=self.validator)

    def tearDown(self):
        self.store.close()
        self.idx.close()
        self.bm25.close()
        self.tmp.cleanup()

    def test_rename_or_move_preserves_old_doc_when_replacement_indexing_fails(self):
        self.store.configure_initial_root(self.docs)
        old_p = self.docs / "report.txt"
        old_p.write_text("Alpha original report content.", encoding="utf-8")
        res_init = self.idx.index_file(old_p)
        old_id = res_init.document_id
        assert old_id is not None

        new_p = self.other / "changed.md"
        old_p.rename(new_p)
        new_p.write_text("Beta replaced markdown content.", encoding="utf-8")

        engine = SearchEngine(self.idx.bm25_obj, self.semantic, _DummyProfiler())

        # Failure during extraction -> old_doc MUST remain intact and searchable!
        with patch.object(self.idx, "_extract_and_chunk", side_effect=PermissionError("locked")):
            with self.assertRaises(PermissionError):
                self.idx.rename_or_move(old_p, new_p, is_dest_monitored=True)
        self.assertIsNotNone(self.idx.get_document_by_path(old_p))
        self.assertIn(old_id, self.semantic.document_chunk_counts())
        hits_after_fail = engine.search("original", LIMIT=5)
        self.assertEqual([h["path"] for h in hits_after_fail], [str(old_p)])

        # Failure during LanceDB delete AFTER SQLite swap -> replacement commits cleanly; old doc not searchable; repair cleans orphan.
        with patch.object(
            self.semantic, "remove_documents", side_effect=RuntimeError("lance delete fail")
        ):
            res_ok = self.idx.rename_or_move(old_p, new_p, is_dest_monitored=True)
        self.assertEqual(res_ok.status, "indexed")
        self.assertIsNone(self.idx.get_document_by_path(old_p))
        self.assertIsNotNone(self.idx.get_document_by_path(new_p))
        self.assertEqual(self.idx.bm25_obj.bm25_search("original", 5), [])
        new_hits = engine.search("replaced", LIMIT=5)
        self.assertEqual([h["path"] for h in new_hits], [str(new_p)])
        self.assertTrue(all(h["document_id"] != old_id for h in engine.search("original", LIMIT=5)))
        # Repair cleans orphan LanceDB vector of old_id without touching new_p.
        rep = self.idx.repair_consistency()
        self.assertEqual(rep["orphan_lancedb_docs_removed"], 1)
        self.assertNotIn(old_id, self.semantic.document_chunk_counts())
        self.assertIn(res_ok.document_id, self.semantic.document_chunk_counts())

    def test_recovery_time_modified_replacement_failure_preserves_old_and_success_replaces(self):
        self.store.configure_initial_root(self.docs)
        src = self.docs / "notes.txt"
        src.write_text("Alpha original recovery notes.", encoding="utf-8")
        self.idx.index_file(src)

        self.store.initiate_recovery("user_requested")
        dst_dir = self.home / "DocsMoved"
        dst_dir.mkdir()
        dst = dst_dir / "notes.md"
        src.rename(dst)
        dst.write_text("Beta updated recovery notes!", encoding="utf-8")

        tr = self.store.begin_root_recovery(dst_dir)
        self.assertTrue(tr.ok)
        gen = tr.root_generation

        with patch.object(self.semantic, "generate_embedding", side_effect=RuntimeError("embed fail")):
            with self.assertRaises(RuntimeError):
                self.idx.rename_or_move(
                    src, dst, source_root_generation=None, target_root_generation=gen
                )
        self.assertIsNotNone(self.idx.get_document_by_path(src))

        res = self.idx.rename_or_move(
            src, dst, source_root_generation=None, target_root_generation=gen
        )
        self.assertEqual(res.status, "indexed")
        self.assertIsNone(self.idx.get_document_by_path(src))
        self.assertIsNotNone(self.idx.get_document_by_path(dst, root_generation=gen))

    def test_f1_same_volume_exact_path_requires_matching_identity_and_f2_permission_error(self):
        # F1: Exact-path overlap with mismatched file_id / NULL file_id reindexes instead of reusing.
        self.store.configure_initial_root(self.docs)
        f1 = self.docs / "samepath.txt"
        f2 = self.docs / "nullpath.txt"
        f1.write_text("Alpha exact one.", encoding="utf-8")
        f2.write_text("Beta exact two.", encoding="utf-8")

        reconciler = Reconciler(self.store, self.idx, self.validator)
        reconciler.reconcile_all(apply_directly=True)
        d1 = self.idx.get_document_by_path(f1)
        d2 = self.idx.get_document_by_path(f2)
        assert d1 is not None and d2 is not None
        # Force d1 mismatched file_id and d2 NULL file_id, matching size & mtime on disk!
        self.idx.conn.execute(
            "UPDATE doc_info SET file_id = '9999999999999999' WHERE id = ?", (d1.id,)
        )
        self.idx.conn.execute("UPDATE doc_info SET file_id = NULL WHERE id = ?", (d2.id,))
        self.idx.conn.commit()

        self.store.initiate_recovery("user_requested")
        self.assertTrue(self.store.begin_root_recovery(self.docs).ok)
        calls_before = self.encoder.calls
        reconciler.reconcile_all(apply_directly=True)
        # Both MUST be reindexed rather than reused purely by path+size+mtime!
        self.assertGreater(self.encoder.calls, calls_before)
        d1_new = self.idx.get_document_by_path(f1)
        d2_new = self.idx.get_document_by_path(f2)
        assert d1_new is not None and d2_new is not None
        self.assertNotEqual(d1_new.id, d1.id)
        self.assertNotEqual(d2_new.id, d2.id)

        # F2: PermissionError on os.lstat must NOT treat existing file as deleted.
        real_lstat = os.lstat

        def deny_f1(path, *a, **kw):
            if os.path.normcase(str(path)) == os.path.normcase(str(f1)):
                raise PermissionError("access denied")
            return real_lstat(path, *a, **kw)

        with patch("os.lstat", side_effect=deny_f1):
            del_res = self.idx.delete_file(f1, only_if_missing=True)
            self.assertEqual(del_res.status, "skipped_exists")
            # Hardlink collision must NOT clear file_id when owner raises PermissionError!
            vol, fid = self.idx._resolve_insert_identity(
                d1_new.volume_id, d1_new.file_id, str(self.docs / "other_hl.txt"), d1_new.root_generation
            )
            self.assertIsNone(fid)
            reloaded = self.idx.get_document_by_path(f1)
            assert reloaded is not None
            self.assertIsNotNone(reloaded.file_id)

    def test_f3_deterministic_newest_generation_and_f5_large_batch_delete(self):
        # F3: Multiple uncleaned old generations sharing (volume_id, file_id) select newest gen deterministically.
        self.store.configure_initial_root(self.docs)
        new_p = self.other / "relocated.txt"
        new_p.write_text("Alpha relocated content.", encoding="utf-8")
        ident = self.idx.stat_identity(new_p)
        assert ident is not None

        with self.idx.conn:
            self.idx.conn.execute(
                """
                INSERT INTO doc_info (id, volume_id, file_id, title, path, extension, size, modified_time, root_generation, search_generation)
                VALUES (501, ?, ?, 'old0.txt', ?, '.txt', ?, ?, 0, 0),
                       (502, ?, ?, 'old1.txt', ?, '.txt', ?, ?, 1, 1)
                """,
                (
                    ident.volume_id, ident.file_id, str(self.docs / "old0.txt"), ident.size, ident.modified_time,
                    ident.volume_id, ident.file_id, str(self.docs / "old1.txt"), ident.size, ident.modified_time,
                ),
            )
        reconciler = Reconciler(self.store, self.idx, self.validator)
        old0 = self.idx.get_document_by_path(self.docs / "old0.txt")
        old1 = self.idx.get_document_by_path(self.docs / "old1.txt")
        assert old0 is not None and old1 is not None
        missing = {
            os.path.normcase(old0.path): old0,
            os.path.normcase(old1.path): old1,
        }
        new_files = {os.path.normcase(str(new_p)): (new_p, ident)}
        matched = reconciler._match_offline_renames(
            missing, new_files, selected_root=self.other, allow_outside_existing=True
        )
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0][0].id, 502)

        # F5: Batching > 900 IDs cleanly in delete_documents_by_ids, mark_cleanup_docs_removed, and repair_consistency.
        big_ids = list(range(1000, 2050))
        with self.idx.conn:
            self.idx.conn.executemany(
                "INSERT INTO doc_info (id, title, path, extension, size, modified_time, root_generation, search_generation) VALUES (?, 'b', ?, '.txt', 1, 1.0, 0, 0)",
                [(did, str(self.docs / f"b_{did}.txt")) for did in big_ids],
            )
        self.store.begin_obsolete_cleanup(big_ids)
        self.assertEqual(len(self.store.get_pending_cleanup_doc_ids()), 1050)
        deleted_via_api = self.idx.delete_documents_by_ids(big_ids)
        self.assertEqual(len(deleted_via_api), 1050)
        self.store.mark_cleanup_docs_removed(big_ids)
        self.assertEqual(self.store.get_pending_cleanup_doc_ids(), [])
        # Also exercise >900 incomplete docs in repair_consistency() directly:
        with self.idx.conn:
            self.idx.conn.executemany(
                "INSERT INTO doc_info (id, title, path, extension, size, modified_time, root_generation, search_generation) VALUES (?, 'b2', ?, '.txt', 1, 1.0, 0, 0)",
                [(did + 2000, str(self.docs / f"b2_{did}.txt")) for did in big_ids],
            )
        rep = self.idx.repair_consistency()
        self.assertGreaterEqual(rep["incomplete_docs_removed"], 1050)

    def test_f4_f6_startup_cleanup_failure_retries_and_resumes_watchdog_immediately(self):
        # Test startup drain_pending_cleanup returning False AND repair exception retaining CLEANING_OBSOLETE.
        doc_a = self.docs / "a.txt"
        doc_a.write_text("Alpha doc A.", encoding="utf-8")
        doc_b = self.other / "b.txt"
        doc_b.write_text("Beta doc B.", encoding="utf-8")

        def fake_stat_vol(path):
            return "aaaa111122223333" if "Docs" in str(path) else "bbbb111122223333"

        self.store.close()
        self.idx.close()
        self.bm25.close()

        mgr1 = MonitorManager(
            db_path=self.db_path,
            lance_dir=self.lance_dir,
            root_dir=self.home,
            periodic_poll_seconds=0.05,
            stability_wait=0.0,
            encoder=self.encoder,
        )
        try:
            with patch(
                "app.monitoring.path_validator.stat_volume_id", side_effect=fake_stat_vol
            ), patch(
                "app.monitoring.folder_store.stat_volume_id", side_effect=fake_stat_vol
            ):
                mgr1.configure_initial_root(self.docs)
                mgr1.reconciler.reconcile_all(apply_directly=True)
                mgr1.initiate_recovery("user_requested")
                mgr1.recover_root(self.other, apply_directly=False)
                real_repair_1 = mgr1.index_manager.repair_consistency
                call_count = {"n": 0}

                def fail_second_repair():
                    call_count["n"] += 1
                    if call_count["n"] >= 2:
                        raise RuntimeError("repair fail")
                    return real_repair_1()

                with patch.object(
                    mgr1.index_manager, "repair_consistency", side_effect=fail_second_repair
                ):
                    mgr1.reconciler.reconcile_all(apply_directly=True)
                self.assertEqual(
                    mgr1.folder_store.get_recovery_state(), RECOVERY_CLEANING_OBSOLETE
                )
        finally:
            mgr1.close()

        # Startup fails first time inside drain_pending_cleanup, then succeeds in _periodic_loop and immediately starts Watchdog!
        fail_flag = {"on": True}
        mgr2 = MonitorManager(
            db_path=self.db_path,
            lance_dir=self.lance_dir,
            root_dir=self.home,
            periodic_poll_seconds=0.05,
            stability_wait=0.0,
            encoder=self.encoder,
        )
        real_repair = mgr2.index_manager.repair_consistency

        def flaky_repair():
            if fail_flag["on"]:
                raise RuntimeError("transient repair boom")
            return real_repair()

        try:
            with patch(
                "app.monitoring.path_validator.stat_volume_id", side_effect=fake_stat_vol
            ), patch(
                "app.monitoring.folder_store.stat_volume_id", side_effect=fake_stat_vol
            ), patch.object(
                mgr2.index_manager, "repair_consistency", side_effect=flaky_repair
            ):
                mgr2.start(reconcile_on_start=True)
                self.assertEqual(
                    mgr2.folder_store.get_recovery_state(), RECOVERY_CLEANING_OBSOLETE
                )
                self.assertFalse(mgr2.watcher.is_running())

                fail_flag["on"] = False
                self.assertTrue(
                    _wait_until(
                        lambda: mgr2.folder_store.get_recovery_state() == RECOVERY_ACTIVE
                        and mgr2.watcher.is_running()
                        and not mgr2.watchdog_queue.is_paused_for_recovery(),
                        timeout=4.0,
                    )
                )
        finally:
            mgr2.close()


if __name__ == "__main__":
    unittest.main()
