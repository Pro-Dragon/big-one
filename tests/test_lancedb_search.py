"""Tests for LanceDB SemanticSearch, chunk-level Bm25Search without raw text,
IndexBuild, and hybrid SearchEngine retrieval.
"""
from datetime import timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest

import numpy as np

from app.core.index_builder import IndexBuild
from app.core.retrieval import retrive_docs
from app.core.search_engine import SearchEngine
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch


class FakeEncoder:
    """Deterministic 4-D unit-vector encoder for fast offline tests."""

    def _encode_one(self, text: str) -> np.ndarray:
        lower = text.lower()
        vec = np.array(
            [
                float("python" in lower or "code" in lower),
                float("resume" in lower or "experience" in lower),
                float("budget" in lower or "invoice" in lower),
                1.0 if not any(k in lower for k in ("python", "code", "resume", "experience", "budget", "invoice")) else 0.0,
            ],
            dtype=np.float32,
        )
        norm = np.linalg.norm(vec)
        return vec / norm if norm > 0 else vec

    def encode(self, text, show_progress_bar=False):
        if isinstance(text, list):
            return np.vstack([self._encode_one(t) for t in text])
        return self._encode_one(text)


class DummyProfiler:
    def checkpoint(self, _name: str):
        pass


class TestLanceDBSemanticSearch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lancedb_dir = Path(self.tmp.name) / "lancedb"
        self.semantic = SemanticSearch(
            db_path=self.lancedb_dir,
            embedding_dim=4,
            encoder=FakeEncoder(),
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_empty_search_returns_empty(self):
        self.assertEqual(self.semantic.count(), 0)
        self.assertEqual(self.semantic.semantic_search("python", 5), [])

    def test_add_batch_search_and_delete(self):
        self.semantic.add_batch([
            (1, 10, "Python code optimization guide."),
            (2, 10, "More python programming tips."),
            (3, 20, "Monthly invoice budget report."),
        ])
        self.semantic.flush_batch()

        self.assertEqual(self.semantic.count(), 3)

        hits = self.semantic.semantic_search("python code", 5)
        self.assertEqual(len(hits), 3)
        self.assertIn(hits[0][0], {1, 2})
        self.assertAlmostEqual(hits[0][1], 1.0, places=5)

        self.semantic.remove_chunk(1)
        self.assertEqual(self.semantic.count(), 2)

        self.semantic.remove_document(10)
        self.assertEqual(self.semantic.count(), 1)

        self.semantic.add_single(4, 30, "Resume and work experience.")
        self.assertEqual(self.semantic.count(), 2)

        self.semantic.clear()
        self.assertEqual(self.semantic.count(), 0)

    def test_optimize_compacts_fragments(self):
        self.semantic.add_single(1, 10, "Python code optimization guide.")
        self.semantic.add_single(2, 20, "Monthly budget forecast report.")
        data_dir = self.lancedb_dir / "file_vectors.lance" / "data"
        self.assertEqual(len(list(data_dir.glob("*.lance"))), 2)

        self.semantic.optimize(cleanup_older_than=timedelta(seconds=0))
        self.assertEqual(len(list(data_dir.glob("*.lance"))), 1)
        self.assertEqual(self.semantic.count(), 2)


class TestBm25NoRawChunks(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.bm25 = Bm25Search(conn=self.conn)

    def tearDown(self):
        self.conn.close()

    def test_zero_token_corpus_does_not_divide_by_zero(self):
        self.bm25.add_document(1, 10, "the and of")
        self.assertEqual(self.bm25.bm25_search("python", 5), [])

    def test_remove_document_updates_stats(self):
        self.bm25.add_document(1, 10, "python developer notes")
        self.bm25.add_document(2, 10, "python testing checklist")
        self.bm25.add_document(3, 20, "quarterly budget forecast")

        hits = self.bm25.bm25_search("python", 5)
        self.assertEqual({cid for cid, _ in hits}, {1, 2})

        self.bm25.remove_document(10)

        stats = self.conn.execute(
            "SELECT total_length, chunk_count FROM bm25_stats WHERE id = 1"
        ).fetchone()
        self.assertEqual(stats[1], 1)
        self.assertGreater(stats[0], 0)
        self.assertEqual(self.bm25.bm25_search("python", 5), [])

    def test_migrates_legacy_bm25_chunk_stats(self):
        legacy_conn = sqlite3.connect(":memory:")
        legacy_conn.execute(
            "CREATE TABLE bm25_chunk_stats (chunk_id INTEGER PRIMARY KEY, length INTEGER NOT NULL)"
        )
        legacy_conn.execute("INSERT INTO bm25_chunk_stats VALUES (1, 12)")
        legacy_conn.commit()

        Bm25Search(conn=legacy_conn)
        cols = {
            row[1]
            for row in legacy_conn.execute("PRAGMA table_info(bm25_chunk_stats)").fetchall()
        }
        self.assertIn("document_id", cols)
        legacy_conn.close()

    def test_postings_uses_without_rowid_and_migrates_legacy(self):
        table_sql = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='bm25_postings'"
        ).fetchone()[0]
        self.assertIn("WITHOUT ROWID", table_sql.upper())
        indexes = {
            row[0]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        self.assertIn("idx_bm25_postings_chunk", indexes)
        self.assertNotIn("idx_bm25_postings_term", indexes)

        legacy_conn = sqlite3.connect(":memory:")
        legacy_conn.execute(
            "CREATE TABLE bm25_postings (term TEXT NOT NULL, chunk_id INTEGER NOT NULL, frequency INTEGER NOT NULL, PRIMARY KEY (term, chunk_id))"
        )
        legacy_conn.execute("CREATE INDEX idx_bm25_postings_term ON bm25_postings(term)")
        legacy_conn.execute("INSERT INTO bm25_postings VALUES ('python', 1, 2)")
        legacy_conn.commit()

        migrated = Bm25Search(conn=legacy_conn)
        migrated_sql = legacy_conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='bm25_postings'"
        ).fetchone()[0]
        self.assertIn("WITHOUT ROWID", migrated_sql.upper())
        migrated_indexes = {
            row[0]
            for row in legacy_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        self.assertIn("idx_bm25_postings_chunk", migrated_indexes)
        self.assertNotIn("idx_bm25_postings_term", migrated_indexes)
        self.assertEqual(
            legacy_conn.execute("SELECT frequency FROM bm25_postings WHERE term='python'").fetchone()[0],
            2,
        )
        legacy_conn.close()

    def test_unicode_symbols_and_bullets_filtered_while_keeping_digits_and_letters(self):
        self.bm25.add_document(
            1,
            10,
            "• Python 2026 — │ 23P31A4251 \uf0b7 తెలుగు ✅",
        )
        terms = {
            row[0]
            for row in self.conn.execute("SELECT term FROM bm25_postings").fetchall()
        }
        self.assertIn("python", terms)
        self.assertIn("2026", terms)
        self.assertIn("23p31a4251", terms)
        self.assertIn("తెలుగు", terms)
        for noise in ("•", "—", "│", "\uf0b7", "✅"):
            self.assertNotIn(noise, terms)


class TestIndexBuildAndHybridRetrieval(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "docs"
        self.root.mkdir()
        self.lancedb_dir = Path(self.tmp.name) / "lancedb"
        self.db_path = Path(self.tmp.name) / "search.db"
        self.conn = sqlite3.connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_build_without_doc_chunk_data_and_search(self):
        (self.root / "python_notes.txt").write_text(
            "Python code indexing with LanceDB. Hybrid search uses BM25 and vectors.",
            encoding="utf-8",
        )
        (self.root / "budget_2026.md").write_text(
            "Annual budget and invoice summary for operations.",
            encoding="utf-8",
        )

        bm25 = Bm25Search(conn=self.conn)
        semantic = SemanticSearch(
            db_path=self.lancedb_dir,
            embedding_dim=4,
            encoder=FakeEncoder(),
        )
        builder = IndexBuild(bm25, semantic, conn=self.conn, root_folder=self.root)
        builder.build_files()

        # Verify no raw chunk table or SQLite chunk_embeddings table exists.
        tables = {
            row[0]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        self.assertNotIn("doc_chunk_data", tables)
        self.assertNotIn("chunk_embeddings", tables)

        bm25_count = self.conn.execute(
            "SELECT COUNT(*) FROM bm25_chunk_stats"
        ).fetchone()[0]
        self.assertEqual(bm25_count, 2)
        self.assertEqual(semantic.count(), 2)

        engine = SearchEngine(bm25, semantic, DummyProfiler())
        results = engine.search("python", LIMIT=5)
        self.assertGreaterEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "python_notes.txt")
        self.assertNotIn("chunk", results[0])
        self.assertIn("modified_time", results[0])

        # Verify chunk_id continues monotonically on a second IndexBuild instance.
        (self.root / "resume.txt").write_text(
            "Software engineering resume and project experience.",
            encoding="utf-8",
        )
        builder2 = IndexBuild(bm25, semantic, conn=self.conn, root_folder=self.root)
        self.assertEqual(builder2.chunk_id, 3)
        builder2.build_files()
        self.assertEqual(semantic.count(), 3)

    def test_migrates_legacy_doc_info_schema(self):
        self.conn.execute("""
            CREATE TABLE doc_info (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT,
                path TEXT UNIQUE,
                extension TEXT,
                size INTEGER,
                metadata REAL
            )
        """)
        self.conn.commit()

        bm25 = Bm25Search(conn=self.conn)
        semantic = SemanticSearch(
            db_path=self.lancedb_dir,
            embedding_dim=4,
            encoder=FakeEncoder(),
        )
        builder = IndexBuild(bm25, semantic, conn=self.conn, root_folder=self.root)

        cols = {
            row[1]
            for row in self.conn.execute("PRAGMA table_info(doc_info)").fetchall()
        }
        self.assertIn("file_id", cols)
        self.assertIn("modified_time", cols)
        doc_id = builder.build_doc_info("a.txt", "C:\\a.txt", ".txt", 10, 123.0)
        self.assertEqual(doc_id, 1)


if __name__ == "__main__":
    unittest.main()

