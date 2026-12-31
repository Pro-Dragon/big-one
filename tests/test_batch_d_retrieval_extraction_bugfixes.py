"""Focused regression tests for Batch D retrieval, chunking, and extraction bug fixes."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import unittest

from docx import Document

from app.Extractor.docx_extraction import extract_docx
from app.Extractor.text_extraction import extract_text
from app.chunking.sentence_chunking import chunking
from app.search_methods.hybrid_search import HybridSearch
from app.search_methods.keyword_search import Bm25Search, sentence_preprocessing, stop_words


class TestBatchDRetrievalAndExtraction(unittest.TestCase):
    def test_punctuation_separates_tokens_and_preserves_content_words(self):
        self.assertEqual(sentence_preprocessing("foo-bar"), ["foo", "bar"])
        self.assertEqual(sentence_preprocessing("my-report_v2.pdf"), ["report", "v2", "pdf"])
        self.assertEqual(sentence_preprocessing("user@example.com"), ["user", "exampl", "com"])
        # Unicode separator/zero-width char should split tokens instead of gluing.
        self.assertEqual(sentence_preprocessing("hello\u200bworld"), ["hello", "world"])
        self.assertEqual(sentence_preprocessing("line1•line2"), ["line1", "line2"])

        # Apostrophe contractions in stop_words must NOT swallow real words.
        for word in ("shell", "id", "ill", "well", "hell", "wed", "shed"):
            self.assertNotIn(word, stop_words)
        self.assertEqual(sentence_preprocessing("shell script"), ["shell", "script"])
        self.assertEqual(sentence_preprocessing("user id"), ["user", "id"])
        self.assertEqual(sentence_preprocessing("well done"), ["well", "done"])
        # Contractions still decompose into stopwords.
        self.assertEqual(sentence_preprocessing("she'll"), [])

    def test_fuzzy_bm25_filters_generation_and_caps_per_term(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                "CREATE TABLE monitoring_state (key TEXT PRIMARY KEY, value TEXT, updated_at REAL)"
            )
            conn.execute(
                """
                CREATE TABLE doc_info (
                    id INTEGER PRIMARY KEY, volume_id TEXT, file_id TEXT,
                    title TEXT, path TEXT, extension TEXT, size INTEGER,
                    modified_time REAL, first_chunk_id INTEGER,
                    root_generation INTEGER DEFAULT 0,
                    search_generation INTEGER DEFAULT 0
                )
                """
            )
            bm25 = Bm25Search(conn=conn)
            conn.execute(
                "INSERT INTO doc_info VALUES (1, NULL, NULL, 'live.txt', 'live.txt', '.txt', 10, 0.0, 1, 2, 2)"
            )
            conn.execute(
                "INSERT INTO doc_info VALUES (2, NULL, NULL, 'old.txt', 'old.txt', '.txt', 10, 0.0, 2, 1, 1)"
            )
            # Chunk 1 in active gen=2 has "report", plus 3 close variants in chunk 3.
            bm25.add_document(1, 1, "report", commit=False)
            bm25.add_document(3, 1, "repors repora reporb", commit=False)
            # Obsolete gen=1 has terms that must NOT steal fuzzy slots.
            bm25.add_document(2, 2, "repor1 repor2 repor3", commit=True)

            ranked_gen2, cov, qterms = bm25.bm25_search_with_coverage(
                "reportz", 10, searchable_generation=2, enable_fuzzy=True
            )
            self.assertEqual(qterms, 1)
            self.assertTrue(ranked_gen2)
            # Dead gen=1 chunk 2 must never appear, and fuzzy coverage stays 1 term.
            ids = {cid for cid, _ in ranked_gen2}
            self.assertNotIn(2, ids)
            self.assertIn(1, ids)
            for cid in ids:
                self.assertEqual(cov[cid], 1)

            # Repeated query term "report report" should match same score as single "report".
            single, _, _ = bm25.bm25_search_with_coverage("report", 5, searchable_generation=2)
            doubled, _, _ = bm25.bm25_search_with_coverage(
                "report report", 5, searchable_generation=2
            )
            self.assertEqual(single, doubled)
        finally:
            conn.close()

    def test_hybrid_rrf_deduplicates_and_guards_limits_and_zero_weights(self):
        hs = HybridSearch()
        # limit <= 0 returns {} instead of slicing with negative index.
        self.assertEqual(hs.rrf_search([(1, 1.0)], [(1, 0.9)], limit=0), {})
        self.assertEqual(hs.rrf_search([(1, 1.0)], [(1, 0.9)], limit=-1), {})
        self.assertEqual(
            hs.rrf_search_docs([(1, 1.0)], [(1, 0.9)], {1: 10}, limit=-1), {}
        )

        # Duplicate chunk_ids should keep first (best) occurrence only.
        res = hs.rrf_search([(1, 5.0), (2, 4.0), (1, 1.0)], [(2, 0.9), (2, 0.5)], limit=5)
        self.assertAlmostEqual(res[1], hs.rrf_score(1))
        self.assertAlmostEqual(res[2], hs.rrf_score(2) + hs.rrf_score(1))

        # Zero-weight branch must not emit 0.0-scored docs.
        res_docs = hs.rrf_search_docs(
            [(1, 5.0)],
            [(2, 0.9)],
            {1: 10, 2: 20},
            limit=5,
            bm25_weight=0.0,
            semantic_weight=1.0,
        )
        self.assertEqual(list(res_docs.keys()), [2])

    def test_chunking_boundary_and_validation(self):
        self.assertEqual(chunking([], chunk_size=3, overlap=1), [])
        self.assertEqual(chunking(["   ", ""], chunk_size=3, overlap=1), [])
        self.assertEqual(chunking(["a", "b"], chunk_size=4, overlap=1), ["a b"])
        with self.assertRaises(ValueError):
            chunking(["a"], chunk_size=0, overlap=0)
        with self.assertRaises(ValueError):
            chunking(["a"], chunk_size=2, overlap=2)
        with self.assertRaises(ValueError):
            chunking(["a"], chunk_size=2, overlap=-1)

    def test_extract_text_bom_utf16_and_cp1252_and_docx_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            p_bom = base / "bom.txt"
            p_bom.write_bytes("\ufeffHello BOM".encode("utf-8"))
            self.assertEqual(extract_text(str(p_bom)), "Hello BOM")

            p_u16 = base / "u16.txt"
            p_u16.write_bytes("Hello UTF16".encode("utf-16"))
            self.assertEqual(extract_text(str(p_u16)), "Hello UTF16")

            p_cp = base / "cp.txt"
            p_cp.write_bytes("café resume".encode("cp1252"))
            self.assertIn("café", extract_text(str(p_cp)))

            p_docx = base / "table.docx"
            doc = Document()
            doc.add_paragraph("Header paragraph")
            tbl = doc.add_table(rows=1, cols=2)
            tbl.cell(0, 0).text = "Salary"
            tbl.cell(0, 1).text = "120000"
            doc.save(str(p_docx))
            extracted = extract_docx(str(p_docx))
            self.assertIn("Header paragraph", extracted)
            self.assertIn("Salary", extracted)
            self.assertIn("120000", extracted)


if __name__ == "__main__":
    unittest.main()

