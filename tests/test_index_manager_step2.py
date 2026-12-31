"""Unit and integration tests for Step 2: Document Identity & IndexManager."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from app.core.index_manager import FileLockedError, IndexManager
from app.core.search_engine import SearchEngine
from app.monitoring.folder_store import FolderStore
from app.monitoring.path_validator import PathValidator
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch


class TrackingFakeEncoder:
    """Deterministic 4-D encoder that counts encode calls."""

    def __init__(self):
        self.calls = 0
        self.encoded_batches: list[list[str]] = []
        self.fail_next = False

    def _encode_one(self, text: str) -> np.ndarray:
        lower = text.lower()
        vec = np.array(
            [
                float("python" in lower or "code" in lower),
                float("resume" in lower or "experience" in lower),
                float("budget" in lower or "invoice" in lower),
                1.0
                if not any(
                    k in lower
                    for k in ("python", "code", "resume", "experience", "budget", "invoice")
                )
                else 0.0,
            ],
            dtype=np.float32,
        )
        norm = np.linalg.norm(vec)
        return vec / norm if norm > 0 else vec

    def encode(self, text, batch_size=8, show_progress_bar=False):
        self.calls += 1
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("Simulated embedding failure")
        if isinstance(text, list):
            self.encoded_batches.append(list(text))
            return np.vstack([self._encode_one(t) for t in text])
        self.encoded_batches.append([text])
        return self._encode_one(text)


class DummyProfiler:
    def checkpoint(self, _name: str):
        pass


class TestIndexManager(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "home"
        self.docs = self.root / "Documents"
        self.backup = self.root / "DocumentsBackup"
        self.outside = Path(self.tmp.name) / "outside"
        for d in (self.docs, self.backup, self.outside):
            d.mkdir(parents=True, exist_ok=True)

        self.db_path = Path(self.tmp.name) / "search.db"
        self.lancedb_dir = Path(self.tmp.name) / "lancedb"
        self.encoder = TrackingFakeEncoder()
        self.validator = PathValidator(root_dir=self.root)

        self.bm25 = Bm25Search(conn=sqlite3.connect(":memory:"))
        self.semantic = SemanticSearch(
            db_path=self.lancedb_dir,
            embedding_dim=4,
            encoder=self.encoder,
        )
        self.manager = IndexManager(
            bm25_obj=self.bm25,
            semantic_obj=self.semantic,
            db_path=self.db_path,
            validator=self.validator,
            stability_wait=0.0,
            retry_attempts=3,
            retry_delay=0.01,
        )
        self.engine = SearchEngine(self.bm25, self.semantic, DummyProfiler())

    def tearDown(self):
        self.manager.close()
        self.tmp.cleanup()

    def test_index_unchanged_update_and_delete_lifecycle(self):
        note = self.docs / "notes.txt"
        note.write_text(
            "Python indexing guide with LanceDB vector search.",
            encoding="utf-8",
        )

        res1 = self.manager.index_file(note)
        self.assertEqual(res1.status, "indexed")
        self.assertEqual(res1.chunk_count, 1)
        self.assertEqual(self.encoder.calls, 1)

        doc = self.manager.get_document_by_path(note)
        self.assertIsNotNone(doc)
        assert doc is not None
        self.assertIsNotNone(doc.file_id)
        self.assertEqual(self.semantic.count(), 1)

        hits = self.engine.search("python", LIMIT=5)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["path"], str(note))

        # Re-indexing unchanged file skips extraction and embedding.
        calls_before_unchanged = self.encoder.calls
        res2 = self.manager.index_file(note)
        self.assertEqual(res2.status, "unchanged")
        self.assertEqual(self.encoder.calls, calls_before_unchanged)

        # Modify file (ensure mtime advances reliably).
        note.write_text(
            "Quarterly budget forecast and invoice ledger.",
            encoding="utf-8",
        )
        os.utime(note, (doc.modified_time + 2.0, doc.modified_time + 2.0))

        res3 = self.manager.index_file(note)
        self.assertEqual(res3.status, "updated")
        self.assertNotEqual(res3.document_id, res1.document_id)
        self.assertEqual(self.semantic.count(), 1)
        self.assertEqual(self.bm25.bm25_search("python", 5), [])
        budget_hits = self.engine.search("budget", LIMIT=5)
        self.assertEqual(len(budget_hits), 1)
        self.assertEqual(budget_hits[0]["document_id"], res3.document_id)

        # Delete removes SQLite + LanceDB entries and is idempotent.
        del1 = self.manager.delete_file(note)
        self.assertEqual(del1.status, "deleted")
        self.assertEqual(self.semantic.count(), 0)
        self.assertIsNone(self.manager.get_document_by_path(note))
        self.assertEqual(self.engine.search("budget", LIMIT=5), [])

        del2 = self.manager.delete_file(note)
        self.assertEqual(del2.status, "not_found")

    def test_move_same_stem_skips_reembedding_when_unchanged(self):
        work_dir = self.docs / "Work"
        archive_dir = self.docs / "Archive"
        work_dir.mkdir()
        archive_dir.mkdir()

        src = work_dir / "draft.md"
        src.write_text("Python architecture design notes.", encoding="utf-8")
        self.manager.index_file(src)
        encode_count_before = self.encoder.calls

        dest = archive_dir / "draft.md"
        src.rename(dest)

        res = self.manager.rename_or_move(src, dest, is_dest_monitored=True)
        self.assertEqual(res.status, "renamed")
        self.assertEqual(self.encoder.calls, encode_count_before)
        self.assertIsNone(self.manager.get_document_by_path(src))

        renamed_doc = self.manager.get_document_by_path(dest)
        self.assertIsNotNone(renamed_doc)
        assert renamed_doc is not None
        self.assertEqual(renamed_doc.title, "draft.md")
        self.assertEqual(renamed_doc.path, str(dest))

        hits = self.engine.search("python", LIMIT=5)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["path"], str(dest))

    def test_rename_stem_updates_only_first_chunk_and_searchability(self):
        # 8 distinct body sentences -> 3 chunks (CHUNK_SIZE=4, CHUNK_OVERLAP=1).
        body = (
            "Alpha sentence one. Beta sentence two. Gamma sentence three. "
            "Delta sentence four. Epsilon sentence five. Zeta sentence six. "
            "Eta sentence seven. Theta sentence eight."
        )
        src = self.docs / "draft_notes.txt"
        src.write_text(body, encoding="utf-8")
        res = self.manager.index_file(src)
        self.assertEqual(res.chunk_count, 3)

        before_chunks = [
            row[0]
            for row in self.manager.conn.execute(
                "SELECT chunk_id FROM bm25_chunk_stats WHERE document_id = ? ORDER BY chunk_id",
                (res.document_id,),
            ).fetchall()
        ]
        self.assertEqual(len(before_chunks), 3)
        tail_chunks = before_chunks[1:]

        # Rename changing stem: draft_notes.txt -> my_resume.txt
        dest = self.docs / "my_resume.txt"
        src.rename(dest)
        calls_before = self.encoder.calls
        r1 = self.manager.rename_or_move(src, dest, is_dest_monitored=True)
        self.assertEqual(r1.status, "renamed")
        self.assertEqual(self.encoder.calls, calls_before + 1)
        # Only 1 chunk (first chunk) was sent to the embedding model.
        self.assertEqual(len(self.encoder.encoded_batches[-1]), 1)

        # Remaining chunks preserved on a brand-new unique staged_doc_id (no in-place mutation).
        assert r1.document_id is not None
        self.assertNotEqual(r1.document_id, res.document_id)
        after_chunks = [
            row[0]
            for row in self.manager.conn.execute(
                "SELECT chunk_id FROM bm25_chunk_stats WHERE document_id = ? ORDER BY chunk_id",
                (r1.document_id,),
            ).fetchall()
        ]
        self.assertTrue(set(before_chunks).isdisjoint(after_chunks))
        self.assertEqual(len(after_chunks), 3)
        self.assertEqual(self.bm25.bm25_search("draft", 5), [])
        self.assertEqual(len(self.bm25.bm25_search("resume", 5)), 1)
        hits = self.engine.search("resume", LIMIT=5)
        self.assertEqual(hits[0]["path"], str(dest))

        # Rename a second time to verify first_chunk_id tracking updates chunk 0, not chunk 1.
        dest2 = self.docs / "portfolio_summary.txt"
        dest.rename(dest2)
        calls_before_2 = self.encoder.calls
        r2 = self.manager.rename_or_move(dest, dest2, is_dest_monitored=True)
        self.assertEqual(r2.status, "renamed")
        assert r2.document_id is not None
        self.assertNotEqual(r2.document_id, r1.document_id)
        self.assertEqual(self.encoder.calls, calls_before_2 + 1)
        self.assertEqual(len(self.encoder.encoded_batches[-1]), 1)

        after_chunks_2 = [
            row[0]
            for row in self.manager.conn.execute(
                "SELECT chunk_id FROM bm25_chunk_stats WHERE document_id = ? ORDER BY chunk_id",
                (r2.document_id,),
            ).fetchall()
        ]
        self.assertTrue(set(after_chunks).isdisjoint(after_chunks_2))
        self.assertEqual(len(after_chunks_2), 3)
        self.assertEqual(self.bm25.bm25_search("resume", 5), [])
        self.assertEqual(len(self.bm25.bm25_search("portfolio", 5)), 1)
        self.assertEqual(self.semantic.count(), 3)

    def test_supported_extension_change_triggers_reextraction_even_if_metadata_matches(self):
        from docx import Document

        src = self.docs / "report.txt"
        src.write_text("Old plain text content.", encoding="utf-8")
        self.manager.index_file(src)
        doc_before = self.manager.get_document_by_path(src)
        assert doc_before is not None

        # Create a .docx at destination and force size/mtime match check via rename_or_move.
        dest = self.docs / "report.docx"
        docx_file = Document()
        docx_file.add_paragraph("Quarterly budget invoice inside Word document.")
        docx_file.save(str(dest))
        src.unlink()

        fake_identity = self.manager.stat_identity(dest)
        assert fake_identity is not None
        matching_identity = type(fake_identity)(
            file_id=fake_identity.file_id,
            size=doc_before.size,
            modified_time=doc_before.modified_time,
        )
        with patch.object(
            self.manager, "_wait_until_readable", return_value=matching_identity
        ):
            res = self.manager.rename_or_move(src, dest, is_dest_monitored=True)

        self.assertEqual(res.status, "indexed")
        self.assertEqual(self.bm25.bm25_search("plain", 5), [])
        self.assertEqual(len(self.bm25.bm25_search("invoice", 5)), 1)
        doc_after = self.manager.get_document_by_path(dest)
        assert doc_after is not None
        self.assertEqual(doc_after.extension, ".docx")

    def test_search_engine_appends_matching_failed_files_after_hybrid_search(self):
        normal_file = self.docs / "normal.txt"
        normal_file.write_text("Python offer guidelines and notes.", encoding="utf-8")
        self.manager.index_file(normal_file)

        store = FolderStore(conn=self.manager.conn, validator=self.validator)
        failed_doc = self.docs / "dhanush_offer_letter.pdf"
        store.add_failed_file(failed_doc)
        # Also test duplicate suppression when same path is already in normal hybrid results.
        store.add_failed_file(normal_file)

        results = self.engine.search("OFFER", LIMIT=5)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["path"], str(normal_file))
        self.assertFalse(results[0].get("is_failed", False))
        self.assertEqual(results[1]["path"], str(failed_doc))
        self.assertTrue(results[1]["is_failed"])
        self.assertEqual(results[1]["source"], "failed_files")

        # Parent directory / substring queries must not pull in failed_doc.
        parent_results = self.engine.search("Documents", LIMIT=5)
        self.assertFalse(any(r.get("is_failed") for r in parent_results))
        sub_results = self.engine.search("off", LIMIT=5)
        self.assertFalse(any(r.get("is_failed") for r in sub_results))

    def test_first_chunk_reconstruction_across_docx_paragraphs_and_large_txt_block(self):
        from docx import Document

        # Multi-paragraph DOCX where each paragraph is 1 sentence; tail paragraphs preserved.
        src_docx = self.docs / "old_contract.docx"
        doc = Document()
        doc.add_paragraph("Clause number 1 preamble states initial terms clearly.")
        for i in range(2, 9):
            doc.add_paragraph(f"Clause number {i} states obligations clearly.")
        doc.save(str(src_docx))

        res = self.manager.index_file(src_docx)
        self.assertEqual(res.chunk_count, 3)
        chunks_before = [
            row[0]
            for row in self.manager.conn.execute(
                "SELECT chunk_id FROM bm25_chunk_stats WHERE document_id = ? ORDER BY chunk_id",
                (res.document_id,),
            ).fetchall()
        ]

        dest_docx = self.docs / "signed_agreement.docx"
        src_docx.rename(dest_docx)
        calls_before = self.encoder.calls
        r_docx = self.manager.rename_or_move(src_docx, dest_docx, is_dest_monitored=True)
        self.assertEqual(r_docx.status, "renamed")
        assert r_docx.document_id is not None
        self.assertNotEqual(r_docx.document_id, res.document_id)
        self.assertEqual(self.encoder.calls, calls_before + 1)
        self.assertEqual(len(self.encoder.encoded_batches[-1]), 1)

        chunks_after = [
            row[0]
            for row in self.manager.conn.execute(
                "SELECT chunk_id FROM bm25_chunk_stats WHERE document_id = ? ORDER BY chunk_id",
                (r_docx.document_id,),
            ).fetchall()
        ]
        self.assertEqual(len(chunks_after), len(chunks_before))
        self.assertTrue(set(chunks_before).isdisjoint(chunks_after))
        # Original body terms in chunk 0 (preamble) and tail chunks (obligations) remain searchable alongside new stem.
        self.assertEqual(len(self.bm25.bm25_search("signed", 5)), 1)
        self.assertEqual(len(self.bm25.bm25_search("preamble", 5)), 1)
        self.assertEqual(len(self.bm25.bm25_search("obligations", 5)), 3)
        self.assertEqual(self.bm25.bm25_search("contract", 5), [])

        # >16 KB TXT file: leading block contains chunk 0 without reading/re-embedding tail chunks.
        src_txt = self.docs / "alpha_manual.txt"
        leading = "Introduction alphaheader explains baseline rules. " + " ".join(
            f"Section {i} defines rule detail." for i in range(1, 15)
        )
        trailing = " ".join(f"Appendix {i} contains tailmarker records." for i in range(1, 600))
        src_txt.write_text(f"{leading} {trailing}", encoding="utf-8")
        self.assertGreater(src_txt.stat().st_size, 16384)

        txt_res = self.manager.index_file(src_txt)
        self.assertGreater(txt_res.chunk_count, 2)
        txt_chunks_before = [
            row[0]
            for row in self.manager.conn.execute(
                "SELECT chunk_id FROM bm25_chunk_stats WHERE document_id = ? ORDER BY chunk_id",
                (txt_res.document_id,),
            ).fetchall()
        ]

        dest_txt = self.docs / "beta_handbook.txt"
        src_txt.rename(dest_txt)
        calls_before_txt = self.encoder.calls
        r_txt = self.manager.rename_or_move(src_txt, dest_txt, is_dest_monitored=True)
        self.assertEqual(r_txt.status, "renamed")
        assert r_txt.document_id is not None
        self.assertNotEqual(r_txt.document_id, txt_res.document_id)
        self.assertEqual(self.encoder.calls, calls_before_txt + 1)
        self.assertEqual(len(self.encoder.encoded_batches[-1]), 1)

        txt_chunks_after = [
            row[0]
            for row in self.manager.conn.execute(
                "SELECT chunk_id FROM bm25_chunk_stats WHERE document_id = ? ORDER BY chunk_id",
                (r_txt.document_id,),
            ).fetchall()
        ]
        new_txt_first_chunk_id = self.manager._get_first_chunk_id(r_txt.document_id)
        self.assertEqual(new_txt_first_chunk_id, txt_chunks_after[0])
        self.assertEqual(len(txt_chunks_after), len(txt_chunks_before))
        self.assertTrue(set(txt_chunks_before).isdisjoint(txt_chunks_after))
        self.assertEqual(len(self.bm25.bm25_search("beta", 5)), 1)
        self.assertEqual(len(self.bm25.bm25_search("alphaheader", 5)), 1)
        self.assertEqual(self.bm25.bm25_search("alpha", 5), [])
        self.assertGreaterEqual(len(self.bm25.bm25_search("tailmarker", 5)), 1)

    def test_move_cross_boundary_and_modified_move(self):
        # Move from selected -> unselected deletes from index.
        src = self.docs / "secret.txt"
        src.write_text("Python private memo.", encoding="utf-8")
        self.manager.index_file(src)
        outside_dest = self.outside / "secret.txt"
        src.rename(outside_dest)

        res_out = self.manager.rename_or_move(
            src, outside_dest, is_dest_monitored=False
        )
        self.assertEqual(res_out.status, "deleted")
        self.assertEqual(self.semantic.count(), 0)

        # Move from unselected -> selected indexes the file.
        incoming = self.docs / "incoming.txt"
        outside_dest.rename(incoming)
        res_in = self.manager.rename_or_move(
            outside_dest, incoming, is_dest_monitored=True
        )
        self.assertEqual(res_in.status, "indexed")
        self.assertEqual(self.semantic.count(), 1)

        # Move within selected where content also changed reindexes cleanly.
        moved_changed = self.docs / "moved_changed.txt"
        incoming.rename(moved_changed)
        moved_changed.write_text("Resume and engineering experience.", encoding="utf-8")
        st = os.lstat(moved_changed)
        os.utime(moved_changed, (st.st_mtime + 3.0, st.st_mtime + 3.0))

        res_changed = self.manager.rename_or_move(
            incoming, moved_changed, is_dest_monitored=True
        )
        self.assertEqual(res_changed.status, "indexed")
        self.assertEqual(self.bm25.bm25_search("python", 5), [])
        resume_hits = self.engine.search("resume", LIMIT=5)
        self.assertEqual(len(resume_hits), 1)
        self.assertEqual(resume_hits[0]["document_id"], res_changed.document_id)

    def test_delete_directory_prefix_respects_boundary(self):
        doc_a = self.docs / "a.txt"
        doc_b = self.backup / "keep.txt"
        doc_a.write_text("Python notes inside Documents.", encoding="utf-8")
        doc_b.write_text("Python notes inside DocumentsBackup.", encoding="utf-8")

        self.manager.index_file(doc_a)
        self.manager.index_file(doc_b)
        self.assertEqual(self.semantic.count(), 2)

        deleted = self.manager.delete_directory_prefix(self.docs)
        self.assertEqual(len(deleted), 1)
        self.assertEqual(deleted[0].path, str(doc_a))

        self.assertIsNone(self.manager.get_document_by_path(doc_a))
        self.assertIsNotNone(self.manager.get_document_by_path(doc_b))
        self.assertEqual(self.semantic.count(), 1)

    def test_consistency_on_embedding_failure_and_sqlite_failure_and_orphan_repair(self):
        note = self.docs / "stable.txt"
        note.write_text("Python search baseline.", encoding="utf-8")
        initial = self.manager.index_file(note)
        self.assertEqual(initial.status, "indexed")

        # Update file, then fail embedding generation.
        note.write_text("Budget spreadsheet update.", encoding="utf-8")
        st = os.lstat(note)
        os.utime(note, (st.st_mtime + 2.0, st.st_mtime + 2.0))
        self.encoder.fail_next = True

        with self.assertRaises(RuntimeError):
            self.manager.index_file(note)

        # Previous index state must remain completely intact.
        self.assertEqual(self.semantic.count(), 1)
        hits = self.engine.search("python", LIMIT=5)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["document_id"], initial.document_id)

        # Simulate SQLite failure after LanceDB write -> staged vectors rolled back.
        with patch.object(
            self.bm25, "add_document", side_effect=sqlite3.OperationalError("disk full")
        ):
            with self.assertRaises(sqlite3.OperationalError):
                self.manager.index_file(note)

        self.assertEqual(self.semantic.count(), 1)
        self.assertEqual(len(self.engine.search("python", LIMIT=5)), 1)

        # Simulate leftover orphan vector in LanceDB after update -> repair cleans it.
        with patch.object(
            self.semantic, "remove_document", side_effect=RuntimeError("transient error")
        ):
            updated = self.manager.index_file(note)
            self.assertEqual(updated.status, "updated")

        # Orphan vector still in LanceDB, but search ignores old doc_id and repair removes it.
        self.assertEqual(self.semantic.count(), 2)
        self.assertEqual(self.bm25.bm25_search("python", 5), [])
        budget_hits = self.engine.search("budget", LIMIT=5)
        self.assertEqual(len(budget_hits), 1)
        self.assertEqual(budget_hits[0]["document_id"], updated.document_id)

        repaired = self.manager.repair_consistency()
        self.assertEqual(repaired["orphan_lancedb_docs_removed"], 1)
        self.assertEqual(repaired["incomplete_docs_removed"], 0)
        self.assertEqual(self.semantic.count(), 1)

    def test_locked_file_retries_and_raises_file_locked_error(self):
        locked = self.docs / "locked.txt"
        locked.write_text("Python locked file content.", encoding="utf-8")

        real_open = open
        attempts = {"count": 0}

        def flaky_open(file, mode="r", *args, **kwargs):
            if Path(file) == locked and "rb" in mode:
                attempts["count"] += 1
                if attempts["count"] < 3:
                    raise PermissionError("Sharing violation")
            return real_open(file, mode, *args, **kwargs)

        with patch("builtins.open", side_effect=flaky_open):
            res = self.manager.index_file(locked)
        self.assertEqual(res.status, "indexed")
        # 3 `_wait_until_readable` binary opens + 1 binary open inside `extract_text()`.
        self.assertEqual(attempts["count"], 4)

        locked2 = self.docs / "always_locked.txt"
        locked2.write_text("Cannot read yet.", encoding="utf-8")
        with patch("builtins.open", side_effect=PermissionError("Locked")):
            with self.assertRaises(FileLockedError):
                self.manager.index_file(locked2)

    def test_backfill_file_id_and_hardlink_collision_safety(self):
        f1 = self.docs / "first.txt"
        f1.write_text("Python first file.", encoding="utf-8")
        res = self.manager.index_file(f1)
        assert res.document_id is not None

        # Simulate legacy row with file_id = NULL, then verify lazy backfill on unchanged pass.
        self.manager.conn.execute(
            "UPDATE doc_info SET file_id = NULL WHERE id = ?",
            (res.document_id,),
        )
        self.manager.conn.commit()
        encode_before = self.encoder.calls

        res_unchanged = self.manager.index_file(f1)
        self.assertEqual(res_unchanged.status, "unchanged")
        self.assertEqual(self.encoder.calls, encode_before)
        doc = self.manager.get_document_by_path(f1)
        assert doc is not None
        self.assertIsNotNone(doc.file_id)

        # Create an NTFS hardlink sharing the exact same file_id; indexing must not fail.
        f2 = self.docs / "hardlink.txt"
        os.link(f1, f2)
        res_link = self.manager.index_file(f2)
        self.assertEqual(res_link.status, "indexed")
        doc2 = self.manager.get_document_by_path(f2)
        assert doc2 is not None
        self.assertIsNone(doc2.file_id)

    def test_concurrent_indexing_same_document_is_serialized(self):
        note = self.docs / "concurrent.txt"
        note.write_text("Python concurrency test file.", encoding="utf-8")

        def worker(idx: int):
            return self.manager.index_file(note, force=(idx % 2 == 1))

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(worker, range(4)))

        self.assertTrue(all(r.status in {"indexed", "updated", "unchanged"} for r in results))
        self.assertEqual(len(self.manager.get_all_documents()), 1)
        repaired = self.manager.repair_consistency()
        self.assertEqual(repaired["orphan_lancedb_docs_removed"], 0)
        self.assertEqual(repaired["incomplete_docs_removed"], 0)


if __name__ == "__main__":
    unittest.main()
