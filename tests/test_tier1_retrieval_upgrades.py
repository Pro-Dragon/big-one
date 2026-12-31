from __future__ import annotations

import sqlite3
import unittest

from app.core.index_builder import IndexBuild
from app.core.search_engine import (
    SearchEngine,
    _score_filename_bm25f,
    _split_path_field_tokens,
)
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch


class _NullProfiler:
    def checkpoint(self, _label: str) -> None:
        return None


class _FakeSemantic:
    def __init__(self, responses: dict[str, list[tuple[int, float]]] | None = None):
        self.responses = responses or {}
        self.calls: list[str] = []

    def semantic_search(self, query: str, limit: int, *, allowed_doc_ids=None):
        self.calls.append(query)
        return list(self.responses.get(query, []))[:limit]


class TestTier1RetrievalUpgrades(unittest.TestCase):
    def _make_db(self) -> tuple[sqlite3.Connection, Bm25Search]:
        conn = sqlite3.connect(":memory:")
        bm25 = Bm25Search(conn=conn)
        IndexBuild(bm25, SemanticSearch(db_path=":unused:", read_only=True), conn=conn)
        return conn, bm25

    def test_camelcase_split_preserves_alphanumeric_ids(self) -> None:
        camel = _split_path_field_tokens(r"C:\Users\demo\QuarterlyProjectReport.pdf")
        self.assertIn("quarterli", camel)
        self.assertIn("project", camel)
        self.assertIn("report", camel)

        code_id = _split_path_field_tokens(r"C:\Users\demo\AB12C3456.pdf")
        self.assertIn("ab12c3456", code_id)
        self.assertNotIn("ab12", code_id)

        err_id = _split_path_field_tokens(r"C:\docs\ERR5032.txt")
        self.assertIn("err5032", err_id)

    def test_bm25f_respects_search_generation_isolation(self) -> None:
        conn, bm25 = self._make_db()
        try:
            conn.execute(
                """
                INSERT INTO doc_info (id, title, path, extension, size, modified_time, root_generation, search_generation)
                VALUES
                    (1, 'OracleSqlNotes.pdf', 'C:\\gen1\\OracleSqlNotes.pdf', '.pdf', 10, 1.0, 1, 1),
                    (2, 'OracleSqlNotes.pdf', 'C:\\gen2\\OracleSqlNotes.pdf', '.pdf', 10, 1.0, 2, 2)
                """
            )
            conn.commit()
            scores_g1 = _score_filename_bm25f(conn, "oracle sql", searchable_generation=1)
            self.assertEqual(set(scores_g1.keys()), {1})
            scores_g2 = _score_filename_bm25f(conn, "oracle sql", searchable_generation=2)
            self.assertEqual(set(scores_g2.keys()), {2})
        finally:
            conn.close()

    def test_filename_only_match_enters_results_without_body_hits(self) -> None:
        conn, bm25 = self._make_db()
        try:
            conn.execute(
                """
                INSERT INTO doc_info (id, title, path, extension, size, modified_time, first_chunk_id, root_generation, search_generation)
                VALUES (7, 'TaxFilingSummary2026.pdf', 'C:\\docs\\TaxFilingSummary2026.pdf', '.pdf', 50, 1.0, 99, 0, 0)
                """
            )
            conn.commit()
            engine = SearchEngine(bm25, _FakeSemantic(), _NullProfiler())
            hits = engine.search("tax filing", LIMIT=5)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["document_id"], 7)
            self.assertEqual(hits[0]["chunk_id"], 99)
        finally:
            conn.close()

    def test_fuzzy_rewrite_skips_exact_and_ligatures_and_respects_gen(self) -> None:
        conn, bm25 = self._make_db()
        try:
            conn.execute(
                """
                INSERT INTO doc_info (id, title, path, extension, size, modified_time, root_generation, search_generation)
                VALUES
                    (1, 'mongo.pdf', 'C:\\g1\\mongo.pdf', '.pdf', 10, 1.0, 1, 1),
                    (2, 'other.pdf', 'C:\\g2\\other.pdf', '.pdf', 10, 1.0, 2, 2)
                """
            )
            bm25.add_document(10, 1, "mongodb certiﬁc database", commit=False)
            bm25.add_document(11, 2, "certificate database", commit=False)
            conn.commit()

            # Exact term stays unchanged
            self.assertEqual(
                bm25.fuzzy_rewrite_query("mongodb", searchable_generation=1),
                "mongodb",
            )
            # Typo rewrites to ASCII term inside the requested generation only
            self.assertEqual(
                bm25.fuzzy_rewrite_query("monogdb", searchable_generation=1),
                "mongodb",
            )
            self.assertEqual(
                bm25.fuzzy_rewrite_query("monogdb", searchable_generation=2),
                "monogdb",
            )
            # Non-ASCII ligature candidate must be ignored
            self.assertNotIn(
                "ﬁ",
                bm25.fuzzy_rewrite_query("certifc", searchable_generation=1),
            )
        finally:
            conn.close()

    def test_search_engine_propagates_fuzzy_rewrite_to_semantic(self) -> None:
        conn, bm25 = self._make_db()
        try:
            conn.execute(
                """
                INSERT INTO doc_info (id, title, path, extension, size, modified_time, root_generation, search_generation)
                VALUES
                    (1, 'MongoGuide.pdf', 'C:\\g1\\MongoGuide.pdf', '.pdf', 10, 1.0, 0, 0),
                    (2, 'RandomNote.pdf', 'C:\\g1\\RandomNote.pdf', '.pdf', 10, 1.0, 0, 0)
                """
            )
            bm25.add_document(10, 1, "mongodb atlas tutorial", commit=False)
            bm25.add_document(20, 2, "unrelated content", commit=False)
            conn.commit()

            fake_sem = _FakeSemantic(
                responses={
                    "mongodb": [(10, 0.72)],
                    "monogdb": [(20, 0.40)],
                }
            )
            engine = SearchEngine(bm25, fake_sem, _NullProfiler(), field_weight=0.0)
            hits = engine.search("monogdb", LIMIT=5)
            self.assertEqual(fake_sem.calls, ["mongodb", "monogdb"])
            self.assertEqual(hits[0]["document_id"], 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

