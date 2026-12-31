"""Focused Stage 1 tests: operation_journal, ID high-water marks, bounded vector copy, and repair_consistency."""

from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from app.config import EMBEDDING_DIM, LANCE_OPTIMIZE_RETENTION_SECONDS
from app.core.index_manager import (
    IndexManager,
    JOURNAL_DONE,
    JOURNAL_PREPARED,
    JOURNAL_ROLLED_BACK,
    JOURNAL_SQLITE_COMMITTED,
    JOURNAL_VECTORS_STAGED,
)
from app.monitoring.path_validator import PathValidator
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch


class _DeterministicEncoder:
    def encode(self, texts, batch_size=8, show_progress_bar=False):
        if isinstance(texts, str):
            texts = [texts]
        vecs = []
        for t in texts:
            seed = sum(ord(ch) for ch in str(t)) % 97 + 1
            v = np.zeros(EMBEDDING_DIM, dtype=np.float32)
            v[seed % EMBEDDING_DIM] = 1.0
            v[(seed * 7) % EMBEDDING_DIM] = 0.5
            norm = np.linalg.norm(v)
            vecs.append(v / norm if norm else v)
        return np.asarray(vecs, dtype=np.float32)


class TestStage1JournalAndRepair(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "docs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = Path(self.tmp.name) / "search.db"
        self.lance_dir = Path(self.tmp.name) / "lancedb"
        self.encoder = _DeterministicEncoder()
        self.validator = PathValidator(root_dir=self.root)
        self.mgr = self._make_manager()

    def tearDown(self):
        if self.mgr is not None:
            self.mgr.close()
        self.tmp.cleanup()

    def _make_manager(self) -> IndexManager:
        placeholder = sqlite3.connect(":memory:")
        bm25 = Bm25Search(placeholder)
        semantic = SemanticSearch(db_path=self.lance_dir, encoder=self.encoder)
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

    def _reopen_fresh(self) -> IndexManager:
        self.mgr.close()
        self.mgr = self._make_manager()
        return self.mgr

    def _write_doc(self, name: str, text: str) -> Path:
        p = self.root / name
        p.write_text(text, encoding="utf-8")
        return p

    def test_sqlite_durability_pragmas_enforced(self):
        mode = self.mgr.conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
        sync = int(self.mgr.conn.execute("PRAGMA synchronous").fetchone()[0])
        self.assertEqual(mode, "wal")
        self.assertEqual(sync, 2)

    def test_chunk_and_doc_id_highwater_avoids_preexisting_lance_orphans(self):
        # Insert orphan LanceDB vector with high doc_id and chunk_id absent from SQLite.
        vec = np.ones((1, EMBEDDING_DIM), dtype=np.float32)
        self.mgr.semantic_obj.add_embeddings([9999], 500, vec)

        # Fresh process must see LanceDB high-water mark even before repair_consistency().
        fresh = self._reopen_fresh()
        f = self._write_doc("alpha.txt", "First sentence here. Second sentence follows.")
        res = fresh.index_file(f)
        self.assertEqual(res.status, "indexed")
        assert res.document_id is not None
        self.assertGreater(res.document_id, 500)
        new_cids = fresh.semantic_obj.document_chunk_ids()[res.document_id]
        self.assertTrue(all(cid > 9999 for cid in new_cids))

    def test_journal_recovery_prepared_and_vectors_staged_roll_back_idempotently(self):
        f = self._write_doc("report.txt", "Alpha beta gamma. Delta epsilon zeta.")
        orig = self.mgr.index_file(f)
        assert orig.document_id is not None
        orig_doc_id = orig.document_id

        # Simulate crash in PREPARED (with no LanceDB rows written).
        op1, staged1, _ = self.mgr._journal_prepare_locked(
            op_type="INDEX_REPLACE",
            target_path=f,
            num_chunks=2,
            allocate_doc_id=True,
            superseded_doc_ids=[orig_doc_id],
        )
        assert staged1 is not None

        # Simulate crash in VECTORS_STAGED (orphan LanceDB rows exist for staged2).
        op2, staged2, cids2 = self.mgr._journal_prepare_locked(
            op_type="INDEX_REPLACE",
            target_path=f,
            num_chunks=2,
            allocate_doc_id=True,
            superseded_doc_ids=[orig_doc_id],
        )
        assert staged2 is not None
        self.mgr.semantic_obj.add_embeddings(
            cids2, staged2, np.ones((2, EMBEDDING_DIM), dtype=np.float32)
        )
        self.mgr._journal_set_phase_locked(op2, JOURNAL_VECTORS_STAGED)

        # Fresh process runs recovery 3 times; must be idempotent and preserve orig_doc_id.
        fresh = self._reopen_fresh()
        r1 = fresh.recover_operation_journal()
        self.assertEqual(r1["rolled_back"], 2)
        self.assertEqual(r1["staged_vectors_removed"], 1)
        r2 = fresh.recover_operation_journal()
        r3 = fresh.recover_operation_journal()
        self.assertEqual(r2["rolled_back"], 0)
        self.assertEqual(r3["rolled_back"], 0)

        lance_ids = fresh.semantic_obj.document_chunk_ids()
        self.assertIn(orig_doc_id, lance_ids)
        self.assertNotIn(staged1, lance_ids)
        self.assertNotIn(staged2, lance_ids)
        self.assertEqual(fresh.get_active_journal_ops(), [])

        # Next allocated doc_id must never reuse staged1 or staged2.
        f2 = self._write_doc("beta.txt", "Fresh independent document content.")
        res2 = fresh.index_file(f2)
        assert res2.document_id is not None
        self.assertGreater(res2.document_id, max(staged1, staged2))

        # Terminal rows retained for diagnostics.
        hist = {h["op_id"]: h["phase"] for h in fresh.get_journal_history(limit=20)}
        self.assertEqual(hist[op1], JOURNAL_ROLLED_BACK)
        self.assertEqual(hist[op2], JOURNAL_ROLLED_BACK)

    def test_journal_recovery_sqlite_committed_rolls_forward_idempotently(self):
        f = self._write_doc("old.txt", "Original text line one. Original text line two.")
        old_res = self.mgr.index_file(f)
        assert old_res.document_id is not None
        old_id = old_res.document_id

        # Manually simulate crash after SQLITE_COMMITTED before LanceDB delete of old_id.
        op_id, new_id, new_cids = self.mgr._journal_prepare_locked(
            op_type="INDEX_REPLACE",
            target_path=f,
            num_chunks=1,
            allocate_doc_id=True,
            superseded_doc_ids=[old_id],
        )
        assert new_id is not None
        self.mgr.semantic_obj.add_embeddings(
            new_cids, new_id, np.ones((1, EMBEDDING_DIM), dtype=np.float32)
        )
        self.mgr._journal_set_phase_locked(op_id, JOURNAL_VECTORS_STAGED)
        with self.mgr._immediate_tx():
            self.mgr.bm25_obj.remove_document(old_id, commit=False)
            self.mgr.conn.execute("DELETE FROM doc_info WHERE id = ?", (old_id,))
            self.mgr.conn.execute(
                """
                INSERT INTO doc_info (id, title, path, extension, size, modified_time,
                                      first_chunk_id, root_generation, search_generation)
                VALUES (?, ?, ?, '.txt', 10, 1.0, ?, 0, 0)
                """,
                (new_id, f.name, str(f), new_cids[0]),
            )
            self.mgr.bm25_obj.add_document(new_cids[0], new_id, "updated text", commit=False)
            self.mgr._journal_set_phase_in_tx(
                op_id, JOURNAL_SQLITE_COMMITTED, superseded_doc_ids=[old_id]
            )

        fresh = self._reopen_fresh()
        r1 = fresh.recover_operation_journal()
        self.assertEqual(r1["rolled_forward"], 1)
        self.assertEqual(r1["superseded_vectors_removed"], 1)
        self.assertEqual(fresh.recover_operation_journal()["rolled_forward"], 0)

        lance_ids = fresh.semantic_obj.document_chunk_ids()
        self.assertIn(new_id, lance_ids)
        self.assertNotIn(old_id, lance_ids)
        hist = {h["op_id"]: h["phase"] for h in fresh.get_journal_history(limit=20)}
        self.assertEqual(hist[op_id], JOURNAL_DONE)

    def test_rename_first_chunk_uses_unique_staged_doc_id_and_batched_copy(self):
        # Create multi-chunk document (20+ sentences -> multiple chunks).
        body = " ".join(f"Sentence number {i} discusses project alpha." for i in range(1, 25))
        old_path = self._write_doc("draft_v1.txt", body)
        orig = self.mgr.index_file(old_path)
        assert orig.document_id is not None
        self.assertGreaterEqual(orig.chunk_count, 3)

        orig_lance_chunks = set(self.mgr.semantic_obj.document_chunk_ids()[orig.document_id])
        new_path = self.root / "final_report.txt"
        old_path.rename(new_path)

        encode_calls = []
        orig_gen = self.mgr.semantic_obj.generate_embedding

        def _spy_gen(texts):
            encode_calls.append(len(texts) if isinstance(texts, list) else 1)
            return orig_gen(texts)

        with (
            patch.object(self.mgr.semantic_obj, "generate_embedding", side_effect=_spy_gen),
            patch("app.core.index_manager.RENAME_VECTOR_COPY_BATCH_SIZE", 2),
        ):
            renamed = self.mgr.rename_or_move(old_path, new_path)

        self.assertEqual(renamed.status, "renamed")
        assert renamed.document_id is not None
        # Must use a brand-new unique document_id, never mutating orig.document_id.
        self.assertNotEqual(renamed.document_id, orig.document_id)
        # Only 1 new chunk embedding generated (chunk 0).
        self.assertEqual(encode_calls, [1])

        lance_map = self.mgr.semantic_obj.document_chunk_ids()
        self.assertNotIn(orig.document_id, lance_map)
        new_lance_chunks = lance_map[renamed.document_id]
        self.assertEqual(len(new_lance_chunks), orig.chunk_count)
        # Every chunk_id must be freshly allocated (zero overlap with old chunk IDs).
        self.assertTrue(orig_lance_chunks.isdisjoint(new_lance_chunks))
        self.assertEqual(
            self.mgr.repair_consistency(),
            {
                "orphan_lancedb_docs_removed": 0,
                "incomplete_docs_removed": 0,
                "extra_chunks_removed": 0,
            },
        )

    def test_rename_refuses_reuse_when_identity_missing_or_mismatched(self):
        old_path = self._write_doc("same.txt", "Original document content here.")
        orig = self.mgr.index_file(old_path)
        assert orig.document_id is not None
        # Clear file_id to simulate missing identity.
        with self.mgr._immediate_tx():
            self.mgr.conn.execute(
                "UPDATE doc_info SET file_id = NULL WHERE id = ?",
                (orig.document_id,),
            )
        new_path = self.root / "same_copy.txt"
        old_path.rename(new_path)

        res = self.mgr.rename_or_move(old_path, new_path)
        # Must fall back to full index_file (status="indexed"/"updated"), NOT "renamed".
        self.assertNotEqual(res.status, "renamed")
        self.assertIsNotNone(res.document_id)

    def test_repair_consistency_handles_extra_chunks_zero_chunks_and_active_staged(self):
        # 1. Valid stopword-only doc (0-length bm25_chunk_stats row) must be preserved.
        sw_path = self._write_doc("stopwords.txt", "the and of to a in is it")
        sw = self.mgr.index_file(sw_path)
        assert sw.document_id is not None

        # 2. Valid doc with an extra stale LanceDB chunk -> only extra chunk deleted, doc preserved.
        good_path = self._write_doc("good.txt", "Useful engineering knowledge base text.")
        good = self.mgr.index_file(good_path)
        assert good.document_id is not None
        self.mgr.semantic_obj.add_embeddings(
            [7777], good.document_id, np.ones((1, EMBEDDING_DIM), dtype=np.float32)
        )

        # 3. Corrupt doc_info row with empty BM25 chunks -> removed.
        with self.mgr._immediate_tx():
            self.mgr.conn.execute(
                """
                INSERT INTO doc_info (id, title, path, extension, size, modified_time,
                                      root_generation, search_generation)
                VALUES (600, 'empty.txt', ?, '.txt', 5, 1.0, 0, 0)
                """,
                (str(self.root / "empty.txt"),),
            )

        # 4. Active staged_doc_id in operation_journal -> MUST be skipped by repair_consistency().
        _op_id, staged_id, staged_cids = self.mgr._journal_prepare_locked(
            op_type="INDEX_REPLACE",
            target_path=self.root / "inprog.txt",
            num_chunks=1,
            allocate_doc_id=True,
        )
        assert staged_id is not None
        self.mgr.semantic_obj.add_embeddings(
            staged_cids, staged_id, np.ones((1, EMBEDDING_DIM), dtype=np.float32)
        )

        # 5. True orphan doc_id in LanceDB -> removed.
        self.mgr.semantic_obj.add_embeddings(
            [8888], 699, np.ones((1, EMBEDDING_DIM), dtype=np.float32)
        )

        repaired = self.mgr.repair_consistency()
        self.assertEqual(repaired["orphan_lancedb_docs_removed"], 1)
        self.assertEqual(repaired["incomplete_docs_removed"], 1)
        self.assertEqual(repaired["extra_chunks_removed"], 1)

        lance_map = self.mgr.semantic_obj.document_chunk_ids()
        self.assertIn(sw.document_id, lance_map)
        self.assertIn(good.document_id, lance_map)
        self.assertNotIn(7777, lance_map[good.document_id])
        self.assertIn(staged_id, lance_map)
        self.assertNotIn(699, lance_map)
        self.assertIsNone(
            self.mgr.conn.execute("SELECT 1 FROM doc_info WHERE id = 600").fetchone()
        )

    def test_journal_history_pruning_keeps_all_active_and_bounds_terminal(self):
        active_op, _, _ = self.mgr._journal_prepare_locked(
            op_type="DELETE", target_path=self.root / "active.txt"
        )
        for i in range(10):
            op, _, _ = self.mgr._journal_prepare_locked(
                op_type="DELETE", target_path=self.root / f"t_{i}.txt"
            )
            self.mgr._journal_set_phase_locked(op, JOURNAL_DONE)

        with self.mgr._immediate_tx():
            self.mgr._prune_operation_journal_in_tx(history_limit=3)

        active_ids = {r["op_id"] for r in self.mgr.get_active_journal_ops()}
        self.assertEqual(active_ids, {active_op})
        all_rows = self.mgr.get_journal_history(limit=50)
        terminal = [r for r in all_rows if r["phase"] in (JOURNAL_DONE, JOURNAL_ROLLED_BACK)]
        self.assertEqual(len(terminal), 3)

    def test_maybe_optimize_threshold_force_retention_and_error_handling(self):
        calls = []

        def _fake_optimize(cleanup_older_than=None):
            calls.append(cleanup_older_than)

        with patch.object(self.mgr.semantic_obj, "optimize", side_effect=_fake_optimize):
            # 0 writes -> never compacts even with force=True.
            self.assertFalse(self.mgr.maybe_optimize(force=True, min_writes=2))
            self.assertEqual(calls, [])

            # Mark 1 write DONE -> below threshold of 2.
            op1, _, _ = self.mgr._journal_prepare_locked(
                op_type="DELETE", target_path=self.root / "o1.txt"
            )
            self.mgr._journal_set_phase_locked(op1, JOURNAL_DONE)
            self.assertFalse(self.mgr.maybe_optimize(force=False, min_writes=2))
            self.assertEqual(calls, [])

            # Rolled-back op must NOT count as a completed write.
            op_rb, _, _ = self.mgr._journal_prepare_locked(
                op_type="DELETE", target_path=self.root / "rb.txt"
            )
            self.mgr._journal_set_phase_locked(op_rb, JOURNAL_ROLLED_BACK)
            self.assertFalse(self.mgr.maybe_optimize(force=False, min_writes=2))
            self.assertEqual(calls, [])

            # Second DONE write hits threshold -> compacts with default retention and resets.
            op2, _, _ = self.mgr._journal_prepare_locked(
                op_type="DELETE", target_path=self.root / "o2.txt"
            )
            self.mgr._journal_set_phase_locked(op2, JOURNAL_DONE)
            self.assertTrue(self.mgr.maybe_optimize(force=False, min_writes=2))
            self.assertEqual(calls, [timedelta(seconds=LANCE_OPTIMIZE_RETENTION_SECONDS)])
            self.assertEqual(self.mgr._writes_since_optimize, 0)

            # Force=True compacts below threshold when at least 1 write exists.
            op3, _, _ = self.mgr._journal_prepare_locked(
                op_type="DELETE", target_path=self.root / "o3.txt"
            )
            self.mgr._journal_set_phase_locked(op3, JOURNAL_DONE)
            self.assertTrue(self.mgr.maybe_optimize(force=True, min_writes=50))
            self.assertEqual(len(calls), 2)
            self.assertEqual(self.mgr._writes_since_optimize, 0)

        # Transient optimize() error is swallowed and preserves pending write count.
        op4, _, _ = self.mgr._journal_prepare_locked(
            op_type="DELETE", target_path=self.root / "o4.txt"
        )
        self.mgr._journal_set_phase_locked(op4, JOURNAL_DONE)
        with patch.object(
            self.mgr.semantic_obj, "optimize", side_effect=RuntimeError("busy")
        ):
            self.assertFalse(self.mgr.maybe_optimize(force=True))
        self.assertEqual(self.mgr._writes_since_optimize, 1)


if __name__ == "__main__":
    unittest.main()

