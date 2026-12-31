"""Comprehensive tests for fixed single-root setup, health classification, and root recovery."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

from app.core.index_builder import IndexBuild, normalize_file_id, normalize_volume_id
from app.core.index_manager import IndexManager
from app.core.search_engine import SearchEngine
from app.core.search_policy import SearchUnavailableError
from app.monitoring.background import main as cli_main
from app.monitoring.events import EventType, MonitorEvent
from app.monitoring.folder_store import (
    FolderStore,
    RECOVERY_ACTIVE,
    RECOVERY_CLEANING_OBSOLETE,
    RECOVERY_CROSS_VOLUME,
    RECOVERY_REQUIRED,
    RECOVERY_SAME_VOLUME,
    RECOVERY_TEMP_UNAVAILABLE,
    RECOVERY_UNCONFIGURED,
)
from app.monitoring.monitor_manager import MonitorManager
from app.monitoring.path_validator import PathValidator, stat_volume_id
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch


class TrackingFakeEncoder:
    """Deterministic 384-D (or custom dim) encoder that counts encode calls."""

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
                1.0 if "python" in low else 0.1,
                1.0 if "resume" in low else 0.1,
                1.0 if "budget" in low else 0.1,
                float((len(item) % 7) + 1) * 0.05,
            ]
            if self.dim > 4:
                base.extend([0.0] * (self.dim - 4))
            rows.append(base[: self.dim])
        return np.asarray(rows, dtype=np.float32)


class _DummyProfiler:
    def checkpoint(self, _label: str) -> None:
        return None


def _wait_until(predicate, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class TestFixedRootAndRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.root_a = self.base / "WorkspaceA"
        self.root_b = self.base / "WorkspaceB"
        self.home.mkdir()
        self.root_a.mkdir()
        self.root_b.mkdir()
        self.db_path = self.base / "search.db"
        self.lance_dir = self.base / "lancedb"
        self.encoder = TrackingFakeEncoder()

    def tearDown(self):
        self.tmp.cleanup()

    def _new_manager(self) -> MonitorManager:
        return MonitorManager(
            db_path=self.db_path,
            lance_dir=self.lance_dir,
            root_dir=self.home,
            debounce_seconds=0.05,
            reconciliation_interval=86400.0,
            periodic_poll_seconds=0.05,
            stability_wait=0.0,
            retry_attempts=2,
            retry_delay=0.01,
            encoder=self.encoder,
        )

    # ------------------------------------------------------------------
    # 1. Initial setup, persistence, and no arbitrary root switching
    # ------------------------------------------------------------------

    def test_first_launch_unconfigured_persists_fixed_root_and_blocks_reswitch(self):
        # Pre-existing legacy doc stays safe before initial setup.
        pre_doc = self.root_a / "preexisting.txt"
        pre_doc.write_text("Python preexisting content.", encoding="utf-8")

        mgr = self._new_manager()
        try:
            mgr.index_manager.index_file(pre_doc)
            mgr.start(reconcile_on_start=True)
            st = mgr.status()
            self.assertEqual(st["recovery_state"], RECOVERY_UNCONFIGURED)
            self.assertTrue(st["setup_required"])
            self.assertFalse(mgr.watcher.is_running())
            self.assertIsNotNone(mgr.index_manager.get_document_by_path(pre_doc))

            # Select fixed outside-home root once.
            res = mgr.configure_initial_root(self.root_a)
            self.assertTrue(res.valid)
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))
            self.assertTrue(mgr.watcher.is_running())
            self.assertEqual(mgr.watcher.watched_paths(), [self.root_a])

            # Attempting another initial setup or recovery without initiating fails cleanly.
            dup = mgr.configure_initial_root(self.root_b)
            self.assertFalse(dup.valid)
            self.assertEqual(dup.reason, "root_already_configured")
            no_rec = mgr.recover_root(self.root_b, initiate_if_active=False)
            self.assertFalse(no_rec.ok)
            self.assertEqual(no_rec.reason, "recovery_not_active")
        finally:
            mgr.close()

        # Persisted root survives restart.
        mgr2 = self._new_manager()
        try:
            mgr2.start(reconcile_on_start=True)
            self.assertEqual(mgr2.get_root(), self.root_a)
            self.assertEqual(mgr2.status()["recovery_state"], RECOVERY_ACTIVE)
            self.assertTrue(mgr2.watcher.is_running())
        finally:
            mgr2.close()

    # ------------------------------------------------------------------
    # 2. Temporary drive disconnection vs genuine missing root / volume mismatch
    # ------------------------------------------------------------------

    def test_temporarily_disconnected_drive_preserves_index_and_resumes(self):
        doc = self.root_a / "notes.txt"
        doc.write_text("Python temporary disconnect note.", encoding="utf-8")

        mgr = self._new_manager()
        try:
            self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
            mgr.start(reconcile_on_start=True)
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))
            self.assertEqual(mgr.status()["indexed_documents"], 1)

            real_lstat = os.lstat
            anchor = Path(self.root_a.parts[0])
            disconnected = {"on": True}

            def disconnected_lstat(path, *a, **kw):
                if disconnected["on"] and Path(str(path)) == anchor:
                    err = OSError("Device not ready")
                    err.winerror = 21
                    raise err
                return real_lstat(path, *a, **kw)

            with patch("os.lstat", side_effect=disconnected_lstat):
                info = mgr.check_root_health()
                self.assertEqual(info["recovery_state"], RECOVERY_TEMP_UNAVAILABLE)
                self.assertTrue(info["temporarily_unavailable"])
                self.assertFalse(mgr.watcher.is_running())
                # Reconciliation while disconnected does NOT wipe doc_info or LanceDB!
                r_unavail = mgr.reconciler.reconcile_all(apply_directly=True)
                self.assertTrue(r_unavail.root_unavailable)
                self.assertIsNotNone(mgr.index_manager.get_document_by_path(doc))

            # Drive reconnects with offline new file -> automatically restores ACTIVE & heals!
            added = self.root_a / "offline_added.txt"
            added.write_text("Resume added while disconnected.", encoding="utf-8")
            info_back = mgr.check_root_health(reconcile_if_recovered=True)
            self.assertEqual(info_back["recovery_state"], RECOVERY_ACTIVE)
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))
            self.assertTrue(mgr.watcher.is_running())
            self.assertIsNotNone(mgr.index_manager.get_document_by_path(doc))
            self.assertIsNotNone(mgr.index_manager.get_document_by_path(added))
        finally:
            mgr.close()

    def test_genuine_missing_root_and_volume_mismatch_enter_recovery_and_preserve_index(self):
        doc = self.root_a / "budget.txt"
        doc.write_text("Budget important annual numbers.", encoding="utf-8")

        mgr = self._new_manager()
        try:
            self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
            mgr.start(reconcile_on_start=True)
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))

            # Pause dispatch and enqueue a stale pending Watchdog event, then remove root -> RECOVERY_REQUIRED!
            mgr.watchdog_queue.set_hold_live_dispatch(True)
            mgr.watchdog_queue.enqueue(
                MonitorEvent(
                    EventType.FILE_DELETED,
                    str(doc),
                    source="watchdog",
                    root_generation=mgr.folder_store.get_root_generation(),
                ),
                delay_override=10.0,
            )
            doc.unlink()
            self.root_a.rmdir()

            info = mgr.check_root_health()
            self.assertEqual(info["recovery_state"], RECOVERY_REQUIRED)
            self.assertTrue(info["recovery_required"])
            self.assertIn("recover", str(info["recovery_prompt"]).lower())
            self.assertFalse(mgr.watcher.is_running())
            # Pending stale Watchdog event was purged, old index stays preserved, and search stays disabled in RECOVERY_REQUIRED!
            self.assertEqual(mgr.watchdog_queue.pending_count(), 0)
            self.assertEqual(mgr.status()["indexed_documents"], 1)
            self.assertFalse(mgr.status()["search_enabled"])
            with self.assertRaises(SearchUnavailableError):
                mgr.search("annual", limit=5)

            # Volume mismatch on same path also forces RECOVERY_REQUIRED.
            self.root_a.mkdir()
            (self.root_a / "other_drive.txt").write_text("Different USB", encoding="utf-8")
            mgr.folder_store.restore_available(self.root_a, volume_id="1111222233334444")
            with patch(
                "app.monitoring.path_validator.stat_volume_id",
                return_value="aaaa222233334444",
            ):
                health = mgr.validator.classify_root_health(
                    self.root_a, expected_volume_id="1111222233334444"
                )
            self.assertEqual(health.status, "recovery_required")
            self.assertEqual(health.reason, "volume_mismatch")
        finally:
            mgr.close()

    # ------------------------------------------------------------------
    # 3. Same-volume recovery (Case A): reuse embeddings, NULL/modified/unused
    # ------------------------------------------------------------------

    def test_same_volume_recovery_reuses_embeddings_and_handles_null_modified_and_unused(self):
        same_stem = self.root_a / "report.txt"
        stem_changed = self.root_a / "guide_resume.txt"
        modified = self.root_a / "changing.txt"
        null_fid = self.root_a / "legacy_null.txt"
        deleted_old = self.root_a / "removed_before_move.txt"

        same_stem.write_text("Python report stable body.", encoding="utf-8")
        stem_changed.write_text(
            "Resume paragraph one. Resume paragraph two. Resume paragraph three. "
            "Resume paragraph four. Resume paragraph five.",
            encoding="utf-8",
        )
        modified.write_text("Budget v1 before move.", encoding="utf-8")
        null_fid.write_text("Python null file id doc.", encoding="utf-8")
        deleted_old.write_text("Obsolete gone doc.", encoding="utf-8")

        mgr = self._new_manager()
        try:
            self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
            mgr.start(reconcile_on_start=True)
            self.assertTrue(mgr.wait_until_idle(timeout=5.0))
            self.assertEqual(mgr.status()["indexed_documents"], 5)

            # Force NULL identity on null_fid to verify NO filename/size/mtime matching!
            null_row = mgr.index_manager.get_document_by_path(null_fid)
            assert null_row is not None
            mgr.index_manager.conn.execute(
                "UPDATE doc_info SET volume_id = NULL, file_id = NULL WHERE id = ?",
                (null_row.id,),
            )
            mgr.index_manager.conn.commit()

            # Stop manager (offline move of root_a -> moved_root on SAME NTFS volume).
        finally:
            mgr.close()

        moved_root = self.base / "RelocatedSameVol"
        self.root_a.rename(moved_root)
        # Apply changes inside moved_root:
        (moved_root / "guide_resume.txt").rename(moved_root / "renamed_resume.txt")
        mod_path = moved_root / "changing.txt"
        mod_path.write_text("Budget v2 updated content after move!", encoding="utf-8")
        st_m = os.lstat(mod_path)
        os.utime(mod_path, (st_m.st_mtime + 2.0, st_m.st_mtime + 2.0))
        (moved_root / "removed_before_move.txt").unlink()

        mgr2 = self._new_manager()
        try:
            mgr2.start(reconcile_on_start=True)
            self.assertEqual(mgr2.status()["recovery_state"], RECOVERY_REQUIRED)
            # All 5 old docs remain intact until user finishes recovery.
            self.assertEqual(mgr2.status()["indexed_documents"], 5)

            # Invalid recovery target rejected cleanly without changing state or deleting index.
            bad_rec = mgr2.recover_root(self.base / "MissingDir")
            self.assertFalse(bad_rec.ok)
            self.assertEqual(mgr2.status()["recovery_state"], RECOVERY_REQUIRED)
            self.assertEqual(mgr2.status()["indexed_documents"], 5)

            calls_before = self.encoder.calls
            res = mgr2.recover_root(moved_root)
            self.assertTrue(res.ok)
            self.assertTrue(res.same_volume)
            self.assertEqual(res.recovery_state, RECOVERY_SAME_VOLUME)
            self.assertTrue(mgr2.wait_until_idle(timeout=5.0))
            self.assertEqual(mgr2.status()["recovery_state"], RECOVERY_ACTIVE)

            # Verify:
            # - report.txt reused all embeddings (0 encode calls!)
            # - my_resume.txt updated only chunk 0 (1 encode call), old token removed
            # - changing.txt + legacy_null.txt re-encoded (2 encode calls total -> 3 calls)
            self.assertEqual(self.encoder.calls - calls_before, 3)

            self.assertIsNotNone(
                mgr2.index_manager.get_document_by_path(moved_root / "report.txt")
            )
            self.assertIsNone(mgr2.index_manager.get_document_by_path(same_stem))
            self.assertIsNone(mgr2.index_manager.get_document_by_path(deleted_old))
            self.assertEqual(mgr2.status()["indexed_documents"], 4)
            self.assertEqual(
                len(mgr2.index_manager.semantic_obj.document_chunk_counts()), 4
            )
            # Search finds new stem at rank #1, removes old stem/deleted tokens from BM25.
            top_hits = mgr2.search("renamed", limit=5)
            self.assertGreaterEqual(len(top_hits), 1)
            self.assertEqual(top_hits[0]["path"], str(moved_root / "renamed_resume.txt"))
            self.assertEqual(
                len(mgr2.index_manager.bm25_obj.bm25_search("renamed", 5)), 1
            )
            self.assertEqual(
                mgr2.index_manager.bm25_obj.bm25_search("guide", 5), []
            )
            self.assertEqual(
                mgr2.index_manager.bm25_obj.bm25_search("obsolete", 5), []
            )
        finally:
            mgr2.close()

    # ------------------------------------------------------------------
    # 4. Cross-volume recovery (Case B): zero reuse, delayed cleanup, fail-safe
    # ------------------------------------------------------------------

    def test_cross_volume_recovery_no_reuse_on_colliding_ids_and_delayed_cleanup(self):
        # Create identical relative paths & content on root_a and root_b (same drive-letter path test included).
        a_doc = self.root_a / "shared_name.txt"
        a_doc.write_text("Python volume A original document.", encoding="utf-8")
        b_doc = self.root_b / "shared_name.txt"
        b_doc.write_text("Python volume A original document.", encoding="utf-8")
        st_a = os.lstat(a_doc)
        os.utime(b_doc, (st_a.st_mtime, st_a.st_mtime))

        mgr = self._new_manager()
        try:
            with patch(
                "app.core.index_manager.stat_volume_id", return_value="aaaa000000000001"
            ), patch(
                "app.monitoring.path_validator.stat_volume_id",
                return_value="aaaa000000000001",
            ):
                # Force vol_a via st_dev mock in os.lstat wrapper for root_a.
                pass

            # Simulate vol A on root_a vs vol B on root_b even with identical numeric file_id!
            orig_stat_identity = IndexManager.stat_identity

            def fake_stat_identity(path):
                res = orig_stat_identity(path)
                if res is None:
                    return None
                p_str = str(path)
                if self.root_a.name in p_str:
                    return type(res)(
                        file_id="0000000000009999",
                        size=res.size,
                        modified_time=res.modified_time,
                        volume_id="aaaa111122223333",
                    )
                return type(res)(
                    file_id="0000000000009999",
                    size=res.size,
                    modified_time=res.modified_time,
                    volume_id="bbbb111122223333",
                )

            def fake_stat_vol(path):
                return (
                    "aaaa111122223333"
                    if self.root_a.name in str(path)
                    else "bbbb111122223333"
                )

            with patch.object(IndexManager, "stat_identity", side_effect=fake_stat_identity), patch(
                "app.monitoring.path_validator.stat_volume_id", side_effect=fake_stat_vol
            ), patch(
                "app.monitoring.folder_store.stat_volume_id", side_effect=fake_stat_vol
            ):
                self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
                mgr.start(reconcile_on_start=True)
                self.assertTrue(mgr.wait_until_idle(timeout=4.0))
                old_doc = mgr.index_manager.get_document_by_path(a_doc)
                assert old_doc is not None
                old_id = old_doc.id

                mgr.initiate_recovery("user_requested")
                calls_before = self.encoder.calls
                res = mgr.recover_root(self.root_b)
                self.assertTrue(res.ok)
                self.assertFalse(res.same_volume)
                self.assertEqual(res.recovery_state, RECOVERY_CROSS_VOLUME)
                self.assertTrue(mgr.wait_until_idle(timeout=5.0))

                # New volume file was indexed fresh (did NOT reuse old_id despite identical size/mtime/file_id!).
                self.assertGreater(self.encoder.calls, calls_before)
                new_doc = mgr.index_manager.get_document_by_path(b_doc)
                assert new_doc is not None
                self.assertNotEqual(new_doc.id, old_id)

                # Old-volume doc and its BM25 + LanceDB vectors are completely gone!
                self.assertIsNone(mgr.index_manager.get_document_by_path(a_doc))
                self.assertEqual(mgr.status()["recovery_state"], RECOVERY_ACTIVE)
                self.assertEqual(mgr.status()["indexed_documents"], 1)
                self.assertNotIn(
                    old_id, mgr.index_manager.semantic_obj.document_chunk_counts()
                )
                bm25_old = mgr.index_manager.conn.execute(
                    "SELECT COUNT(*) FROM bm25_chunk_stats WHERE document_id = ?",
                    (old_id,),
                ).fetchone()[0]
                self.assertEqual(bm25_old, 0)
        finally:
            mgr.close()

    def test_cross_volume_failure_preserves_old_index_and_cancel_restores_recovery(self):
        a_doc = self.root_a / "important.txt"
        a_doc.write_text("Python critical old volume file.", encoding="utf-8")
        b_sub = self.root_b / "LockedSub"
        b_sub.mkdir()
        (b_sub / "blocked.txt").write_text("Resume blocked.", encoding="utf-8")

        def fake_stat_vol(path):
            return (
                "aaaa111122223333"
                if self.root_a.name in str(path)
                else "bbbb111122223333"
            )

        mgr = self._new_manager()
        try:
            with patch(
                "app.monitoring.path_validator.stat_volume_id", side_effect=fake_stat_vol
            ), patch(
                "app.monitoring.folder_store.stat_volume_id", side_effect=fake_stat_vol
            ):
                self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
                mgr.start(reconcile_on_start=True)
                self.assertTrue(mgr.wait_until_idle(timeout=4.0))
                old_doc = mgr.index_manager.get_document_by_path(a_doc)
                assert old_doc is not None

                mgr.initiate_recovery("user_requested")
                # Simulate unexpected fatal scan failure on new root -> MUST preserve old index!
                with patch.object(
                    mgr.reconciler, "_scan_root", side_effect=RuntimeError("fatal scan boom")
                ):
                    with self.assertRaises(RuntimeError):
                        mgr.recover_root(self.root_b, apply_directly=True)

                self.assertIsNotNone(mgr.index_manager.get_document_by_path(a_doc))
                self.assertIn(
                    old_doc.id, mgr.index_manager.semantic_obj.document_chunk_counts()
                )

                # Cancelling/abandoning recovery drops back to RECOVERY_REQUIRED keeping old index & search disabled!
                mgr.cancel_recovery("user_abandoned")
                self.assertEqual(mgr.status()["recovery_state"], RECOVERY_REQUIRED)
                self.assertIsNotNone(mgr.index_manager.get_document_by_path(a_doc))
                with self.assertRaises(SearchUnavailableError):
                    mgr.search("critical", limit=5)

                # Scope-aware completion: inaccessible child dir b_sub records in failed_files and allows cleaning accessible a_doc!
                real_scandir = os.scandir

                def deny_sub(path):
                    if os.path.normcase(str(path)) == os.path.normcase(str(b_sub)):
                        raise PermissionError("Access denied to new subdir")
                    return real_scandir(path)

                with patch("os.scandir", side_effect=deny_sub):
                    mgr.recover_root(self.root_b)
                    self.assertTrue(mgr.wait_until_idle(timeout=4.0))

                self.assertEqual(mgr.status()["recovery_state"], RECOVERY_ACTIVE)
                self.assertIsNone(mgr.index_manager.get_document_by_path(a_doc))
                self.assertIn(str(b_sub), mgr.list_failed_files())
        finally:
            mgr.close()

    # ------------------------------------------------------------------
    # 5. Crash recovery during CLEANING_OBSOLETE & Legacy DB Migration
    # ------------------------------------------------------------------

    def test_cleanup_crash_retry_resumes_idempotently_on_restart(self):
        doc1 = self.root_a / "old1.txt"
        doc2 = self.root_b / "new1.txt"
        doc1.write_text("Python old doc.", encoding="utf-8")
        doc2.write_text("Budget new doc.", encoding="utf-8")

        def fake_stat_vol(path):
            return (
                "aaaa111122223333"
                if self.root_a.name in str(path)
                else "bbbb111122223333"
            )

        mgr = self._new_manager()
        try:
            with patch(
                "app.monitoring.path_validator.stat_volume_id", side_effect=fake_stat_vol
            ), patch(
                "app.monitoring.folder_store.stat_volume_id", side_effect=fake_stat_vol
            ):
                mgr.configure_initial_root(self.root_a)
                mgr.start(reconcile_on_start=True)
                self.assertTrue(mgr.wait_until_idle(timeout=4.0))

                mgr.initiate_recovery("user_requested")
                with patch.object(
                    mgr.semantic, "remove_documents", side_effect=RuntimeError("Lance crash")
                ):
                    mgr.recover_root(self.root_b)
                    self.assertTrue(mgr.wait_until_idle(timeout=4.0))

                    # Simulated crash after SQLite delete but before LanceDB cleanup finished:
                    self.assertEqual(mgr.status()["recovery_state"], RECOVERY_CLEANING_OBSOLETE)
                    self.assertGreaterEqual(mgr.status()["pending_cleanup_count"], 1)
                    mgr.close()
        finally:
            mgr.close()

        # Next startup drains pending cleanup idempotently and finishes in ACTIVE!
        mgr2 = self._new_manager()
        try:
            with patch(
                "app.monitoring.path_validator.stat_volume_id", side_effect=fake_stat_vol
            ), patch(
                "app.monitoring.folder_store.stat_volume_id", side_effect=fake_stat_vol
            ):
                mgr2.start(reconcile_on_start=True)
                self.assertTrue(mgr2.wait_until_idle(timeout=4.0))
                self.assertEqual(mgr2.status()["recovery_state"], RECOVERY_ACTIVE)
                self.assertEqual(mgr2.status()["pending_cleanup_count"], 0)
                self.assertEqual(mgr2.status()["indexed_documents"], 1)
                self.assertEqual(mgr2.semantic.count(), 1)
        finally:
            mgr2.close()

    def test_legacy_doc_info_schema_migration_and_cross_volume_id_coexistence(self):
        # Build legacy search.db with table-level `file_id INTEGER UNIQUE` + NULL row + vectors.
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE doc_info (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id       INTEGER UNIQUE,
                title         TEXT,
                path          TEXT UNIQUE,
                extension     TEXT,
                size          INTEGER,
                modified_time REAL
            );
            CREATE UNIQUE INDEX idx_doc_info_file_id ON doc_info(file_id);
            CREATE UNIQUE INDEX idx_doc_info_path ON doc_info(path);
            """
        )
        enc4 = TrackingFakeEncoder(dim=4)
        bm25 = Bm25Search(conn=conn)
        semantic = SemanticSearch(
            db_path=self.lance_dir, embedding_dim=4, encoder=enc4
        )
        a_file = self.root_a / "legacy.txt"
        a_file.write_text("Python preserved baseline document.", encoding="utf-8")
        st = os.lstat(a_file)
        conn.execute(
            "INSERT INTO doc_info (id, file_id, title, path, extension, size, modified_time) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (229, None, a_file.name, str(a_file), ".txt", st.st_size, st.st_mtime),
        )
        bm25.add_document(10, 229, "Python preserved baseline document.", commit=True)
        semantic.add_single(10, 229, "Python preserved baseline document.")
        conn.close()

        # Verify rollback on injected DDL migration error leaves legacy schema intact.
        conn_fail = sqlite3.connect(self.db_path)
        try:
            with patch.object(
                Bm25Search, "_create_tables", lambda _self: None
            ), patch(
                "app.core.index_builder.normalize_file_id",
                side_effect=RuntimeError("migration boom"),
            ):
                with self.assertRaises(RuntimeError):
                    IndexBuild(Bm25Search(conn_fail), semantic, conn=conn_fail)
            row = conn_fail.execute(
                "SELECT id, file_id FROM doc_info WHERE id = 229"
            ).fetchone()
            self.assertEqual(row, (229, None))
        finally:
            conn_fail.close()

        # Now run real IndexManager migration.
        temp_bm25_conn = sqlite3.connect(self.db_path)
        bm25_ok = Bm25Search(temp_bm25_conn)
        mgr_idx = IndexManager(bm25_obj=bm25_ok, semantic_obj=semantic, db_path=self.db_path)
        temp_bm25_conn.close()
        try:
            cols = {
                r[1]: str(r[2]).upper()
                for r in mgr_idx.conn.execute("PRAGMA table_info(doc_info)").fetchall()
            }
            self.assertEqual(cols.get("volume_id"), "TEXT")
            self.assertEqual(cols.get("file_id"), "TEXT")
            self.assertIn("root_generation", cols)
            preserved = mgr_idx.get_document_by_path(a_file)
            assert preserved is not None
            self.assertEqual(preserved.id, 229)

            # Same numeric file_id across TWO different volumes now coexists safely!
            mgr_idx.conn.execute(
                """
                INSERT INTO doc_info (id, volume_id, file_id, title, path, extension, size, modified_time, root_generation)
                VALUES (230, 'aaaa000000000001', '0000000000000042', 'a.txt', 'C:\\a.txt', '.txt', 5, 1.0, 0),
                       (231, 'bbbb000000000002', '0000000000000042', 'b.txt', 'D:\\b.txt', '.txt', 5, 1.0, 1)
                """
            )
            mgr_idx.conn.commit()
            d_a = mgr_idx.get_document_by_identity("aaaa000000000001", "0000000000000042")
            d_b = mgr_idx.get_document_by_identity("bbbb000000000002", "0000000000000042")
            assert d_a is not None and d_b is not None
            self.assertEqual(d_a.id, 230)
            self.assertEqual(d_b.id, 231)

            engine = SearchEngine(mgr_idx.bm25_obj, semantic, _DummyProfiler())
            hits = engine.search("preserved", LIMIT=5)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["document_id"], 229)
        finally:
            bm25_ok.close()
            mgr_idx.close()

    # ------------------------------------------------------------------
    # 6. Queue generation isolation, startup rollback, and CLI setup/recover
    # ------------------------------------------------------------------

    def test_startup_rollback_cleans_threads_and_generation_isolation_blocks_stale_events(self):
        doc_a = self.root_a / "a.txt"
        doc_a.write_text("Python root A.", encoding="utf-8")

        mgr = self._new_manager()
        try:
            mgr.configure_initial_root(self.root_a)
            with patch.object(
                mgr.reconciler, "reconcile_all", side_effect=RuntimeError("start boom")
            ):
                with self.assertRaises(RuntimeError):
                    mgr.start(reconcile_on_start=True)

            # Startup failure rolled back Watchdog and Worker cleanly with no leaks!
            self.assertFalse(mgr.is_running())
            self.assertFalse(mgr.watcher.is_running())
            self.assertFalse(mgr.worker.is_running())

            # Retry startup normally succeeds cleanly without duplicate workers/observers.
            mgr.start(reconcile_on_start=True)
            self.assertTrue(mgr.is_running())
            self.assertTrue(mgr.watcher.is_running())
            self.assertTrue(mgr.worker.is_running())
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))

            old_gen = mgr.folder_store.get_root_generation()
            # Enter recovery -> stale old-generation event cannot execute after transition!
            mgr.initiate_recovery("user_requested")
            stale_evt = MonitorEvent(
                EventType.FILE_DELETED,
                str(doc_a),
                source="watchdog",
                root_generation=old_gen,
            )
            mgr.watchdog_queue.enqueue(stale_evt, delay_override=0.0)
            self.assertEqual(mgr.watchdog_queue.pending_count(), 0)
            mgr.worker._execute_event(stale_evt, from_reconcile=False)
            self.assertIsNotNone(mgr.index_manager.get_document_by_path(doc_a))
        finally:
            mgr.close()

    def test_cli_setup_and_recover_commands(self):
        common = [
            "--db",
            str(self.db_path),
            "--lancedb",
            str(self.lance_dir),
            "--root",
            str(self.home),
        ]
        (self.root_a / "cli_a.txt").write_text("Python CLI A.", encoding="utf-8")
        (self.root_b / "cli_b.txt").write_text("Budget CLI B.", encoding="utf-8")

        # Initial setup once -> second setup fails -> recover without initiate fails
        self.assertEqual(
            cli_main([*common, "setup", str(self.root_a)], encoder=self.encoder), 0
        )
        self.assertEqual(
            cli_main([*common, "setup", str(self.root_b)], encoder=self.encoder), 2
        )
        self.assertEqual(
            cli_main([*common, "recover", str(self.root_b)], encoder=self.encoder), 2
        )

        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli_main(
                [*common, "recover", "--initiate", "--apply", str(self.root_b)],
                encoder=self.encoder,
            )
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["recovery_state"], RECOVERY_ACTIVE)
        self.assertEqual(Path(payload["selected_root"]), self.root_b)


if __name__ == "__main__":
    unittest.main()

