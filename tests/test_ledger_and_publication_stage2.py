"""Focused Stage 2 tests: desired-state ledger, zero debounce, TOCTOU publication fence, and UNKNOWN/exhausted recovery."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

import numpy as np

from app.config import EMBEDDING_DIM
from app.core.index_manager import IndexManager, JOURNAL_ROLLED_BACK
from app.monitoring.event_queue import (
    CoalescingEventQueue,
    DesiredState,
    EntryStatus,
)
from app.monitoring.events import EventType, MonitorEvent
from app.monitoring.path_validator import PathValidator
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch


class _DeterministicEncoder:
    def __init__(self, on_encode=None):
        self._on_encode = on_encode

    def encode(self, texts, batch_size=8, show_progress_bar=False):
        if self._on_encode is not None:
            self._on_encode(texts)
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


class TestStage2LedgerAndPublication(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "docs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = Path(self.tmp.name) / "search.db"
        self.lance_dir = Path(self.tmp.name) / "lancedb"
        self.validator = PathValidator(root_dir=self.root)
        self.queue = CoalescingEventQueue(validator=self.validator)
        self.queue.set_active_generation(1)

    def tearDown(self):
        self.queue.close()
        self.tmp.cleanup()

    def _make_index_manager(self, encoder=None) -> IndexManager:
        placeholder = sqlite3.connect(":memory:")
        bm25 = Bm25Search(placeholder)
        semantic = SemanticSearch(
            db_path=self.lance_dir,
            encoder=encoder or _DeterministicEncoder(),
        )
        mgr = IndexManager(
            bm25_obj=bm25,
            semantic_obj=semantic,
            db_path=self.db_path,
            validator=self.validator,
            stability_wait=0.0,
        )
        if bm25.conn is not placeholder:
            placeholder.close()
        return mgr

    def test_zero_debounce_deduplication_and_single_queue_entry_invariant(self):
        p = str(self.root / "report.pdf")
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, p, root_generation=1))
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, p.lower(), root_generation=1))
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, p, root_generation=1))

        # Immediately ready (zero fixed-time debounce) and strictly 1 entry queued.
        self.assertEqual(self.queue.pending_count(), 1)
        entry = self.queue.get_entry(p, root_generation=1)
        assert entry is not None
        self.assertEqual(self.queue.ready_queue_count(entry.key), 1)
        self.assertEqual(entry.desired_state, DesiredState.PRESENT)
        self.assertEqual(entry.status, EntryStatus.PENDING)

        claimed = self.queue.claim_next()
        assert claimed is not None
        self.assertEqual(self.queue.pending_count(), 0)
        self.assertEqual(self.queue.in_flight_count(), 1)

        # While PROCESSING, incoming MODIFY updates latest_seq without queuing a duplicate.
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, p, root_generation=1))
        self.assertEqual(self.queue.pending_count(), 0)
        self.assertEqual(self.queue.ready_queue_count(entry.key), 0)
        during = self.queue.get_entry(p, root_generation=1)
        assert during is not None
        self.assertEqual(during.status, EntryStatus.PROCESSING)
        self.assertGreater(during.latest_seq, claimed.claimed_seq)

        # Cannot claim the same path concurrently.
        self.assertIsNone(self.queue.claim_next())

        # Completing old attempt sees newer latest_seq -> NEVER marks CLEAN, re-queues once.
        self.queue.complete_attempt(claimed, succeeded=True)
        after = self.queue.get_entry(p, root_generation=1)
        assert after is not None
        self.assertEqual(after.status, EntryStatus.PENDING)
        self.assertTrue(after.queued)
        self.assertEqual(self.queue.ready_queue_count(entry.key), 1)

        claimed2 = self.queue.claim_next()
        assert claimed2 is not None
        self.queue.complete_attempt(claimed2, succeeded=True)
        final = self.queue.get_entry(p, root_generation=1)
        assert final is not None
        self.assertEqual(final.status, EntryStatus.CLEAN)
        self.assertEqual(self.queue.pending_count(), 0)

    def test_create_delete_preserves_deleted_and_delete_create_supersedes(self):
        p1 = str(self.root / "temp.txt")
        self.queue.enqueue(MonitorEvent(EventType.FILE_CREATED, p1, root_generation=1))
        self.queue.enqueue(MonitorEvent(EventType.FILE_DELETED, p1, root_generation=1))
        self.assertEqual(self.queue.pending_count(), 1)
        e1 = self.queue.get_entry(p1, root_generation=1)
        assert e1 is not None
        self.assertEqual(e1.desired_state, DesiredState.DELETED)
        c1 = self.queue.claim_next()
        assert c1 is not None
        self.assertEqual(c1.event.event_type, EventType.FILE_DELETED)
        self.queue.complete_attempt(c1, succeeded=True)

        p2 = str(self.root / "recreated.txt")
        self.queue.enqueue(MonitorEvent(EventType.FILE_DELETED, p2, root_generation=1))
        self.queue.enqueue(MonitorEvent(EventType.FILE_CREATED, p2, root_generation=1))
        e2 = self.queue.get_entry(p2, root_generation=1)
        assert e2 is not None
        self.assertEqual(e2.desired_state, DesiredState.PRESENT)
        c2 = self.queue.claim_next()
        assert c2 is not None
        self.assertIn(c2.event.event_type, (EventType.FILE_CREATED, EventType.FILE_MODIFIED))
        self.queue.complete_attempt(c2, succeeded=True)

    def test_toctou_case_a_stale_event_before_begin_commit_aborts_and_rolls_back(self):
        entered_encode = threading.Event()
        release_encode = threading.Event()

        def _hook(_texts):
            entered_encode.set()
            release_encode.wait(timeout=5.0)

        mgr = self._make_index_manager(encoder=_DeterministicEncoder(on_encode=_hook))
        try:
            f = self.root / "doc.txt"
            f.write_text("Initial version one content.", encoding="utf-8")
            initial = mgr.index_file(f, root_generation=1)
            assert initial.document_id is not None

            # Update file and enqueue MODIFY (seq 1).
            f.write_text("Version two content superseded mid-flight.", encoding="utf-8")
            self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, str(f), root_generation=1))
            claimed1 = self.queue.claim_next()
            assert claimed1 is not None
            guard1 = self.queue.make_publication_guard(claimed1)

            result_holder: dict[str, object] = {}

            def _worker():
                result_holder["res"] = mgr.index_file(
                    f, root_generation=1, publication_guard=guard1
                )

            t = threading.Thread(target=_worker)
            t.start()
            self.assertTrue(entered_encode.wait(timeout=5.0))

            # Watchdog MUST be able to enqueue DELETE (seq 2) while worker is blocked in encode!
            self.queue.enqueue(MonitorEvent(EventType.FILE_DELETED, str(f), root_generation=1))
            release_encode.set()
            t.join(timeout=5.0)

            res = result_holder["res"]
            self.assertEqual(res.status, "stale_aborted")
            # Original doc still intact in SQLite & LanceDB; staged vectors rolled back.
            self.assertIsNotNone(mgr.get_document_by_path(f, root_generation=1))
            self.assertEqual(set(mgr.semantic_obj.document_chunk_ids().keys()), {initial.document_id})
            hist = mgr.get_journal_history(limit=5)
            self.assertEqual(hist[0]["phase"], JOURNAL_ROLLED_BACK)

            # Completing stale attempt leaves DELETE queued for immediate execution.
            self.queue.complete_attempt(claimed1, succeeded=True)
            claimed2 = self.queue.claim_next()
            assert claimed2 is not None
            self.assertEqual(claimed2.desired_state, DesiredState.DELETED)
            self.assertEqual(mgr.delete_file(f, root_generation=1).status, "deleted")
            self.queue.complete_attempt(claimed2, succeeded=True)
            self.assertIsNone(mgr.get_document_by_path(f, root_generation=1))
        finally:
            mgr.close()

    def test_toctou_case_b_event_during_sqlite_commit_never_lost_or_marked_clean(self):
        p = str(self.root / "linear.txt")
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, p, root_generation=1))
        claimed1 = self.queue.claim_next()
        assert claimed1 is not None
        guard1 = self.queue.make_publication_guard(claimed1)

        # Worker passes commit gate (committing=True).
        self.assertTrue(guard1.begin_commit())
        mid = self.queue.get_entry(p, root_generation=1)
        assert mid is not None
        self.assertTrue(mid.committing)

        # Watchdog delivers DELETE while SQLite commit is in progress (does NOT block).
        self.queue.enqueue(MonitorEvent(EventType.FILE_DELETED, p, root_generation=1))
        self.queue.complete_attempt(claimed1, succeeded=True)

        after = self.queue.get_entry(p, root_generation=1)
        assert after is not None
        self.assertFalse(after.committing)
        self.assertEqual(after.status, EntryStatus.PENDING)
        self.assertEqual(after.desired_state, DesiredState.DELETED)
        self.assertTrue(after.queued)

        claimed2 = self.queue.claim_next()
        assert claimed2 is not None
        self.assertEqual(claimed2.desired_state, DesiredState.DELETED)

    def test_final_metadata_mismatch_aborts_and_rolls_back_staged_vectors(self):
        mgr = self._make_index_manager()
        try:
            f = self.root / "racy.txt"
            f.write_text("First content.", encoding="utf-8")
            initial = mgr.index_file(f, root_generation=1)
            assert initial.document_id is not None
            f.write_text("Second content being replaced.", encoding="utf-8")

            orig_stat = mgr.stat_metadata_snapshot
            calls = {"n": 0}

            def _changing_stat(path):
                snap, st = orig_stat(path)
                calls["n"] += 1
                if calls["n"] >= 2 and snap is not None:
                    # Simulate external modification detected via st_mtime_ns (even same size!).
                    return type(snap)(size=snap.size, mtime_ns=snap.mtime_ns + 100), st
                return snap, st

            with patch.object(mgr, "stat_metadata_snapshot", side_effect=_changing_stat):
                res = mgr.index_file(f, root_generation=1)

            self.assertEqual(res.status, "stale_modified")
            self.assertEqual(
                set(mgr.semantic_obj.document_chunk_ids().keys()),
                {initial.document_id},
            )
            self.assertEqual(mgr.get_journal_history(limit=1)[0]["phase"], JOURNAL_ROLLED_BACK)
        finally:
            mgr.close()

    def test_exhausted_unknown_never_marked_clean_and_recovers_via_retry_and_live_event(self):
        p = str(self.root / "locked.pdf")
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, p, root_generation=1))
        c1 = self.queue.claim_next()
        assert c1 is not None
        exhausted = self.queue.complete_attempt(
            c1,
            succeeded=False,
            retryable=False,
            uncertain=True,
            error="PermissionError: access denied",
        )
        self.assertTrue(exhausted)
        entry = self.queue.get_entry(p, root_generation=1)
        assert entry is not None
        self.assertEqual(entry.status, EntryStatus.PENDING)
        self.assertFalse(entry.queued)
        self.assertTrue(entry.exhausted)
        self.assertEqual(entry.desired_state, DesiredState.UNKNOWN)
        self.assertIsNone(self.queue.claim_next())

        # Recovery path 1: explicit retry_failed().
        self.assertEqual(self.queue.retry_failed(p, root_generation=1), 1)
        c2 = self.queue.claim_next()
        assert c2 is not None
        self.queue.complete_attempt(c2, succeeded=True)
        self.assertEqual(self.queue.get_entry(p, root_generation=1).status, EntryStatus.CLEAN)

        # Recovery path 2: new live Watchdog event clears exhausted state.
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, p, root_generation=1))
        c3 = self.queue.claim_next()
        assert c3 is not None
        self.queue.complete_attempt(c3, succeeded=False, retryable=False, uncertain=True, error="err")
        self.queue.enqueue(MonitorEvent(EventType.FILE_MODIFIED, p, root_generation=1))
        e_live = self.queue.get_entry(p, root_generation=1)
        assert e_live is not None
        self.assertFalse(e_live.exhausted)
        self.assertTrue(e_live.queued)
        self.assertEqual(e_live.desired_state, DesiredState.PRESENT)


if __name__ == "__main__":
    unittest.main()

