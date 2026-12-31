"""Focused regression tests for Batch B storage, journal, LanceDB, and legacy-DB bug fixes."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from app.config import EMBEDDING_DIM
from app.core.index_builder import IndexBuild
from app.core.index_manager import (
    IndexManager,
    JOURNAL_ROLLED_BACK,
    JOURNAL_VECTORS_STAGED,
)
from app.core.search_engine import SearchEngine
from app.core.search_policy import resolve_doc_generation_column
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch


class _DetEncoder:
    def encode(self, texts, batch_size=8, show_progress_bar=False):
        if isinstance(texts, str):
            texts = [texts]
        out = []
        for t in texts:
            seed = sum(ord(c) for c in str(t)) % 61 + 1
            v = np.zeros(EMBEDDING_DIM, dtype=np.float32)
            v[seed % EMBEDDING_DIM] = 1.0
            out.append(v)
        return np.asarray(out, dtype=np.float32)


class _DummyProfiler:
    def checkpoint(self, *_args, **_kwargs):
        pass


class _RejectGuard:
    def __init__(self, allow: bool):
        self._allow = allow
        self.aborted = False

    def begin_commit(self) -> bool:
        return self._allow

    def abort_commit(self) -> None:
        self.aborted = True


class TestBatchBStorageAndLanceFixes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "docs"
        self.root.mkdir()
        self.db_path = self.base / "search.db"
        self.lance_dir = self.base / "lancedb"
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.bm25 = Bm25Search(conn=self.conn)
        self.sem = SemanticSearch(db_path=self.lance_dir, encoder=_DetEncoder())
        self.mgr = IndexManager(self.bm25, self.sem, conn=self.conn)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def test_empty_chunk_branch_respects_publication_guard_and_preserves_doc(self):
        p = self.root / "note.txt"
        p.write_text("Initial searchable content for publication guard test.", encoding="utf-8")
        res = self.mgr.index_file(p)
        self.assertEqual(res.status, "indexed")
        doc_before = self.mgr.get_document_by_path(p)
        self.assertIsNotNone(doc_before)

        # Truncate file and simulate stale sequence while extraction returned empty chunks.
        p.write_text("", encoding="utf-8")
        guard = _RejectGuard(allow=False)
        with patch.object(self.mgr, "_extract_and_chunk", return_value=[]):
            res2 = self.mgr.index_file(p, publication_guard=guard)
        self.assertEqual(res2.status, "stale_aborted")
        doc_after = self.mgr.get_document_by_path(p)
        self.assertIsNotNone(doc_after)
        self.assertEqual(doc_after.id, doc_before.id)

    def test_failed_staged_vector_cleanup_keeps_journal_non_terminal(self):
        p = self.root / "fail_cleanup.txt"
        p.write_text("Some content that stages vectors before abort.", encoding="utf-8")
        guard = _RejectGuard(allow=False)
        with patch.object(
            self.sem, "remove_document", side_effect=RuntimeError("lance locked")
        ):
            res = self.mgr.index_file(p, publication_guard=guard)
        self.assertEqual(res.status, "stale_aborted")

        active = self.mgr.get_active_journal_ops()
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["phase"], JOURNAL_VECTORS_STAGED)

        # Subsequent journal recovery cleans the orphan and marks ROLLED_BACK.
        stats = self.mgr.recover_operation_journal()
        self.assertEqual(stats["rolled_back"], 1)
        self.assertEqual(self.mgr.get_active_journal_ops(), [])
        hist = self.mgr.get_journal_history(limit=5)
        self.assertEqual(hist[0]["phase"], JOURNAL_ROLLED_BACK)

    def test_repair_consistency_removes_orphan_bm25_rows(self):
        self.bm25.add_document(999, 777, "orphan token alpha beta", commit=True)
        before_stats = self.conn.execute(
            "SELECT chunk_count FROM bm25_stats WHERE id = 1"
        ).fetchone()[0]
        self.assertEqual(before_stats, 1)

        self.mgr.repair_consistency()
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM bm25_chunk_stats WHERE document_id = 777"
            ).fetchone()[0],
            0,
        )
        after_stats = self.conn.execute(
            "SELECT chunk_count FROM bm25_stats WHERE id = 1"
        ).fetchone()[0]
        self.assertEqual(after_stats, 0)

    def test_semantic_read_only_blocks_writes_and_optimize_runs_on_empty_table(self):
        p = self.root / "vec.txt"
        p.write_text("Vector row to add and remove cleanly.", encoding="utf-8")
        self.mgr.index_file(p)
        doc = self.mgr.get_document_by_path(p)
        self.assertIsNotNone(doc)

        ro = SemanticSearch(db_path=self.lance_dir, encoder=_DetEncoder(), read_only=True)
        with self.assertRaises(RuntimeError):
            ro.remove_document(doc.id)
        with self.assertRaises(RuntimeError):
            ro.clear()
        with self.assertRaises(RuntimeError):
            ro.optimize()

        # Delete all rows, then verify optimize() still prunes versions instead of skipping.
        self.mgr.delete_file(p)
        self.assertEqual(self.sem.count(), 0)
        vers_before = len(self.sem.table.list_versions())
        self.sem.optimize(cleanup_older_than=timedelta(seconds=0))
        vers_after = len(self.sem.table.list_versions())
        self.assertLessEqual(vers_after, vers_before)
        self.assertEqual(vers_after, 1)

    def test_index_build_clear_orders_lance_first_and_next_chunk_id_avoids_orphans(self):
        p = self.root / "b.txt"
        p.write_text("Builder doc for HWM and clear ordering.", encoding="utf-8")
        self.mgr.index_file(p)
        builder = IndexBuild(self.bm25, self.sem, conn=self.conn)
        # Simulate failing LanceDB clear -> SQLite doc_info must remain intact!
        with patch.object(self.sem, "clear", side_effect=RuntimeError("lance error")):
            with self.assertRaises(RuntimeError):
                builder.clear_index()
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM doc_info").fetchone()[0], 1
        )

        # Orphan vector with chunk_id=5000 must push _next_chunk_id past 5000.
        vec = np.zeros(EMBEDDING_DIM, dtype=np.float32)
        vec[0] = 1.0
        self.sem.add_embeddings([5000], 9999, np.asarray([vec], dtype=np.float32))
        self.assertGreater(builder._next_chunk_id(), 5000)

    def test_legacy_db_without_search_generation_searches_via_root_generation(self):
        legacy_db = self.base / "legacy.db"
        legacy_lance = self.base / "legacy_lance"
        lconn = sqlite3.connect(legacy_db)
        try:
            lconn.execute(
                "CREATE TABLE monitoring_state (key TEXT PRIMARY KEY, value TEXT, updated_at REAL)"
            )
            lconn.executemany(
                "INSERT INTO monitoring_state VALUES (?, ?, 0.0)",
                [
                    ("selected_root", str(self.root)),
                    ("recovery_state", "ACTIVE"),
                    ("root_generation", "1"),
                    ("searchable_generation", "1"),
                ],
            )
            lconn.execute(
                """
                CREATE TABLE doc_info (
                    id INTEGER PRIMARY KEY, volume_id TEXT, file_id TEXT,
                    title TEXT, path TEXT, extension TEXT, size INTEGER,
                    modified_time REAL, first_chunk_id INTEGER,
                    root_generation INTEGER DEFAULT 0
                )
                """
            )
            lbm25 = Bm25Search(conn=lconn)
            lsem = SemanticSearch(db_path=legacy_lance, encoder=_DetEncoder())
            doc_path = self.root / "legacy.txt"
            lconn.execute(
                "INSERT INTO doc_info VALUES (1, NULL, NULL, 'legacy.txt', ?, '.txt', 12, 0.0, 1, 1)",
                (str(doc_path),),
            )
            lbm25.add_document(1, 1, "legacy fallback query token", commit=True)
            vec = _DetEncoder().encode(["legacy fallback query token"])
            lsem.add_embeddings([1], 1, vec)

            self.assertEqual(resolve_doc_generation_column(lconn), "root_generation")
            engine = SearchEngine(lbm25, lsem, _DummyProfiler())
            hits = engine.search("legacy fallback", LIMIT=5)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["title"], "legacy.txt")
        finally:
            lconn.close()


if __name__ == "__main__":
    unittest.main()
