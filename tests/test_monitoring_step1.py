"""Unit tests for Step 1 / Stage 1: PathValidator and single-root FolderStore + migration."""

import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from app.monitoring.folder_store import (
    AmbiguousRootMigrationError,
    FolderStore,
)
from app.monitoring.path_validator import PathValidator


class TestPathValidator(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "home"
        self.outside = Path(self.tmp.name) / "outside"
        self.root.mkdir()
        self.outside.mkdir()

        self.docs = self.root / "Documents"
        self.docs_sub = self.docs / "Work"
        self.docs_backup = self.root / "DocumentsBackup"
        self.downloads = self.root / "Downloads"
        self.appdata = self.root / "AppData"
        self.dot_git = self.root / ".git"

        for folder in (
            self.docs,
            self.docs_sub,
            self.docs_backup,
            self.downloads,
            self.appdata,
            self.dot_git,
        ):
            folder.mkdir(parents=True, exist_ok=True)

        self.validator = PathValidator(root_dir=self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_normalizes_and_converts_relative_paths(self):
        self.assertEqual(self.validator.to_relative(self.root), ".")
        self.assertEqual(self.validator.to_relative("."), ".")
        self.assertEqual(
            self.validator.to_relative("Documents/Work/"), r"Documents\Work"
        )
        self.assertEqual(
            self.validator.normalize_path("Documents/Work/report.pdf"),
            self.docs_sub / "report.pdf",
        )
        # Paths outside default home are normalized cleanly without failing.
        self.assertEqual(
            self.validator.normalize_path(self.outside / "notes.txt"),
            self.outside / "notes.txt",
        )
        self.assertIsNone(self.validator.to_relative(self.outside))

    def test_case_insensitive_boundary_and_prefix_trap(self):
        self.assertTrue(
            self.validator.is_within_directory(
                str(self.docs_sub).lower(),
                str(self.docs).upper(),
            )
        )
        self.assertTrue(
            self.validator.is_within_directory(
                str(self.docs).lower(),
                str(self.docs).upper(),
            )
        )
        # Prefix-similar sibling must NOT match Documents.
        self.assertFalse(
            self.validator.is_within_directory(self.docs_backup, self.docs)
        )

    def test_blocks_relative_traversal_and_malformed_paths(self):
        invalid_inputs = [
            "",
            "   ",
            "bad\x00path",
            "..",
            r"..\outside",
            r"Documents\..\..\outside",
            "C:relative.txt",
            r"\\server\share\file.txt",
        ]
        for candidate in invalid_inputs:
            with self.subTest(candidate=candidate):
                self.assertIsNone(self.validator.normalize_path(candidate))

        # Absolute local paths outside Path.home() and drive roots ARE valid paths.
        self.assertIsNotNone(self.validator.normalize_path(self.outside))
        self.assertIsNotNone(self.validator.normalize_path(self.outside / "secret.txt"))
        if os.name == "nt":
            self.assertEqual(self.validator.normalize_path("c:\\"), Path("C:\\"))

    def test_supported_extensions_and_internal_excluded_directories(self):
        for name in ("a.pdf", "b.PDF", "c.docx", "d.txt", "e.md"):
            self.assertTrue(self.validator.is_supported_file(name))
        for name in ("a.exe", "b.py", "c.jpg", "noext"):
            self.assertFalse(self.validator.is_supported_file(name))

        self.assertTrue(
            self.validator.is_excluded_relative(r"AppData\Local\notes.txt")
        )
        self.assertTrue(
            self.validator.is_excluded_relative(r"Documents\.git\HEAD")
        )
        self.assertTrue(
            self.validator.is_excluded_relative(r"workspace\node_modules\pkg.md")
        )
        self.assertTrue(
            self.validator.is_excluded_relative(r"workspace\__pycache__\info.txt")
        )
        for excluded in (
            r"project\target\debug\readme.md",
            r"dev\cargo\registry\notes.txt",
            r"dev\rustup\toolchains\readme.md",
            r"venv\Lib\site-packages\pkg\README.md",
            r"venv\Lib\site-packages\pkg.dist-info\METADATA.txt",
            r"venv\Lib\site-packages\pkg.egg-info\notes.txt",
        ):
            self.assertTrue(
                self.validator.is_excluded_relative(excluded),
                f"Expected excluded: {excluded}",
            )
        self.assertFalse(
            self.validator.is_excluded_relative(r"Documents\Work\notes.txt")
        )

    def test_validate_folder_selection_allows_outside_home_and_drive_roots_but_rejects_excluded(self):
        root_res = self.validator.validate_folder_selection(".")
        self.assertTrue(root_res.valid)
        self.assertEqual(root_res.resolved_path, self.root)

        docs_res = self.validator.validate_folder_selection(self.docs)
        self.assertTrue(docs_res.valid)
        self.assertEqual(docs_res.resolved_path, self.docs)

        # Outside Path.home() is now allowed as a parent selection!
        outside_res = self.validator.validate_folder_selection(self.outside)
        self.assertTrue(outside_res.valid)
        self.assertEqual(outside_res.resolved_path, self.outside)

        # Drive root (e.g. C:\) is selectable when accessible.
        if os.name == "nt":
            drive_root = Path(self.tmp.name).anchor
            drive_res = self.validator.validate_folder_selection(drive_root)
            self.assertTrue(drive_res.valid, f"Drive root rejected: {drive_res.reason}")
            self.assertEqual(drive_res.resolved_path, Path(drive_root.upper()))

        appdata_res = self.validator.validate_folder_selection(self.appdata)
        self.assertFalse(appdata_res.valid)
        self.assertEqual(appdata_res.reason, "excluded_directory")

        git_res = self.validator.validate_folder_selection(self.dot_git)
        self.assertFalse(git_res.valid)
        self.assertEqual(git_res.reason, "excluded_directory")

        note = self.docs / "note.txt"
        note.write_text("hello", encoding="utf-8")
        file_res = self.validator.validate_folder_selection(note)
        self.assertFalse(file_res.valid)
        self.assertEqual(file_res.reason, "not_a_directory")

    def test_reparse_point_junction_and_symlink_blocked(self):
        junction = self.root / "DocsJunction"
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(self.outside)],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0 and junction.exists():
            (self.outside / "secret.txt").write_text("secret", encoding="utf-8")
            self.assertTrue(self.validator.is_reparse_point(junction))

            res = self.validator.validate_folder_selection(junction)
            self.assertFalse(res.valid)
            self.assertEqual(res.reason, "reparse_point")

            # Child file inside a junction ancestor must also be rejected.
            self.assertFalse(
                self.validator.is_path_monitored(
                    junction / "secret.txt",
                    self.root,
                    is_directory=False,
                    must_exist=True,
                )
            )

        with patch("os.lstat") as mock_lstat:
            mock_stat = type(
                "FakeStat",
                (),
                {
                    "st_mode": stat.S_IFDIR | 0o755,
                    "st_file_attributes": getattr(
                        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
                    ),
                },
            )()
            mock_lstat.return_value = mock_stat
            self.assertTrue(self.validator.is_reparse_point(self.docs))

            mock_symlink = type(
                "FakeSym",
                (),
                {
                    "st_mode": stat.S_IFLNK | 0o777,
                    "st_file_attributes": 0,
                },
            )()
            mock_lstat.return_value = mock_symlink
            self.assertTrue(self.validator.is_reparse_point(self.docs))

    def test_inaccessible_folder_and_disappearing_file_handled_gracefully(self):
        with patch("os.scandir", side_effect=PermissionError("Access denied")):
            res = self.validator.validate_folder_selection(self.docs)
            self.assertFalse(res.valid)
            self.assertEqual(res.reason, "inaccessible")

        with patch("os.lstat", side_effect=PermissionError("Access denied")):
            res = self.validator.validate_folder_selection(self.docs)
            self.assertFalse(res.valid)
            self.assertEqual(res.reason, "inaccessible")

        missing = self.docs / "gone.txt"
        self.assertFalse(
            self.validator.is_path_monitored(
                missing, self.docs, is_directory=False, must_exist=True
            )
        )
        self.assertTrue(
            self.validator.is_path_monitored(
                missing, self.docs, is_directory=False, must_exist=False
            )
        )

    def test_is_path_monitored_enforces_single_root_and_recursive_children(self):
        doc_file = self.docs_sub / "report.pdf"
        doc_file.write_text("dummy", encoding="utf-8")
        backup_file = self.docs_backup / "report.pdf"
        backup_file.write_text("dummy", encoding="utf-8")
        ignored_ext = self.docs_sub / "script.py"
        ignored_ext.write_text("print(1)", encoding="utf-8")
        outside_doc = self.outside / "sub" / "workspace.md"
        outside_doc.parent.mkdir(parents=True, exist_ok=True)
        outside_doc.write_text("# Workspace", encoding="utf-8")

        self.assertTrue(
            self.validator.is_path_monitored(doc_file, self.docs, is_directory=False)
        )
        self.assertFalse(
            self.validator.is_path_monitored(backup_file, self.docs, is_directory=False)
        )
        self.assertFalse(
            self.validator.is_path_monitored(ignored_ext, self.docs, is_directory=False)
        )
        self.assertFalse(
            self.validator.is_path_monitored(self.docs, self.docs, is_directory=False)
        )
        self.assertTrue(
            self.validator.is_path_monitored(
                outside_doc, self.outside, is_directory=False
            )
        )


class TestFolderStoreSingleRootAndMigration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "home"
        self.outside = Path(self.tmp.name) / "outside"
        self.root.mkdir()
        self.outside.mkdir()
        (self.root / "Documents" / "Work").mkdir(parents=True)
        (self.root / "DocumentsBackup").mkdir()
        (self.root / "Downloads").mkdir()
        (self.root / "AppData").mkdir()

        self.db_path = Path(self.tmp.name) / "search.db"
        self.validator = PathValidator(root_dir=self.root)
        self.store = FolderStore(db_path=self.db_path, validator=self.validator)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_fixed_initial_root_rejection_and_recovery_persistence(self):
        self.assertFalse(self.store.has_configured_root())
        self.assertIsNone(self.store.get_root())
        self.assertEqual(self.store.get_recovery_state(), "UNCONFIGURED")

        # Initial setup succeeds once and persists.
        docs_dir = self.root / "Documents"
        init_res = self.store.configure_initial_root(docs_dir)
        self.assertTrue(init_res.valid)
        self.assertEqual(self.store.get_root(), docs_dir)
        self.assertTrue(self.store.has_configured_root())
        self.assertEqual(self.store.get_recovery_state(), "ACTIVE")

        # Second initial setup or recovery while ACTIVE without initiating must be rejected.
        dup_res = self.store.configure_initial_root(self.outside)
        self.assertFalse(dup_res.valid)
        self.assertEqual(dup_res.reason, "root_already_configured")
        blocked_rec = self.store.begin_root_recovery(self.outside)
        self.assertFalse(blocked_rec.ok)
        self.assertEqual(blocked_rec.reason, "recovery_not_active")
        self.assertEqual(self.store.get_root(), docs_dir)

        # Explicitly initiating recovery allows relocating to an outside-home folder.
        v_before = self.store.get_selection_version()
        self.store.initiate_recovery("user_requested")
        self.assertEqual(self.store.get_recovery_state(), "RECOVERY_REQUIRED")

        # Invalid recovery target stays in RECOVERY_REQUIRED and preserves prior metadata.
        bad = self.store.begin_root_recovery(self.root / "AppData")
        self.assertFalse(bad.ok)
        self.assertEqual(bad.reason, "excluded_directory")
        self.assertEqual(self.store.get_recovery_state(), "RECOVERY_REQUIRED")

        rec_out = self.store.begin_root_recovery(self.outside)
        self.assertTrue(rec_out.ok)
        self.assertEqual(self.store.get_root(), self.outside)
        self.assertGreater(self.store.get_selection_version(), v_before)

        # Persistence across reopen.
        self.store.close()
        reopened = FolderStore(db_path=self.db_path, validator=self.validator)
        try:
            self.assertEqual(reopened.get_root(), self.outside)
            self.assertTrue(reopened.has_configured_root())
            reopened.complete_root_recovery()
            self.assertEqual(reopened.get_recovery_state(), "ACTIVE")
        finally:
            reopened.close()

    def test_monitoring_state_separate_from_app_checkpoint_and_failure_log(self):
        self.store.conn.execute(
            "CREATE TABLE app_checkpoint (id INTEGER PRIMARY KEY CHECK (id = 1), last_usn INTEGER NOT NULL DEFAULT 0)"
        )
        self.store.conn.execute("INSERT INTO app_checkpoint (id, last_usn) VALUES (1, 42)")
        self.store.conn.commit()

        self.store.set_state("last_startup_reconcile_at", "2026-12-12T10:00:00Z")
        self.assertEqual(
            self.store.get_state("last_startup_reconcile_at"),
            "2026-12-12T10:00:00Z",
        )
        usn_val = self.store.conn.execute(
            "SELECT last_usn FROM app_checkpoint WHERE id = 1"
        ).fetchone()[0]
        self.assertEqual(usn_val, 42)

        target = self.root / "Documents" / "locked_offer.pdf"
        locked_dir = self.root / "Documents" / "RestrictedDir"
        self.store.add_failed_file(target)
        self.store.add_failed_file(str(target).lower())
        self.store.add_failed_file(locked_dir)

        cols = [
            row[1]
            for row in self.store.conn.execute("PRAGMA table_info(failed_files)").fetchall()
        ]
        self.assertEqual(cols, ["path"])

        failed = self.store.list_failed_files()
        self.assertEqual(len(failed), 2)
        self.assertIn(str(target), failed)
        self.assertIn(str(locked_dir), failed)

        matches = self.store.search_failed_files("LOCKED offer")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["path"], str(target))
        self.assertTrue(matches[0]["is_failed"])

        self.assertEqual(self.store.search_failed_files("lock"), [])
        self.assertEqual(self.store.search_failed_files("Documents"), [])

        self.assertTrue(self.store.remove_failed_file(target))
        self.assertTrue(self.store.remove_failed_file(locked_dir))
        self.assertEqual(self.store.list_failed_files(), [])

    def _create_legacy_db(self, db_path: Path, rel_paths: list[tuple[str, int]], *, with_docs: bool = True):
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE monitored_folders (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                rel_path     TEXT NOT NULL,
                rel_path_key TEXT NOT NULL UNIQUE,
                enabled      INTEGER NOT NULL DEFAULT 1,
                added_at     REAL NOT NULL
            );
            """
        )
        if with_docs:
            conn.executescript(
                """
                CREATE TABLE doc_info (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT UNIQUE
                );
                """
            )
            conn.execute(
                "INSERT INTO doc_info (path) VALUES (?)",
                (str(self.root / "Documents" / "baseline.pdf"),),
            )
            conn.execute(
                "INSERT INTO doc_info (path) VALUES (?)",
                (str(self.root / "Downloads" / "other.txt"),),
            )
        for rel, enabled in rel_paths:
            conn.execute(
                "INSERT INTO monitored_folders (rel_path, rel_path_key, enabled, added_at) VALUES (?, ?, ?, 1.0)",
                (rel, rel.lower(), enabled),
            )
        conn.commit()
        conn.close()

    def test_migration_rule_1_zero_enabled_roots_unconfigured_and_never_infers_from_doc_info(self):
        legacy_db = Path(self.tmp.name) / "legacy_zero.db"
        self._create_legacy_db(legacy_db, [("Documents", 0)], with_docs=True)
        store = FolderStore(db_path=legacy_db, validator=self.validator)
        try:
            self.assertFalse(store.needs_root_migration())
            self.assertIsNone(store.get_root())
            self.assertFalse(store.has_configured_root())
            # Pre-existing doc_info rows must be completely preserved!
            doc_count = store.conn.execute("SELECT COUNT(*) FROM doc_info").fetchone()[0]
            self.assertEqual(doc_count, 2)
        finally:
            store.close()

        # Also verify production-style DB (doc_info exists, zero monitoring tables) never infers root!
        prod_like_db = Path(self.tmp.name) / "prod_like.db"
        c = sqlite3.connect(prod_like_db)
        c.execute("CREATE TABLE doc_info (id INTEGER PRIMARY KEY, path TEXT UNIQUE)")
        c.execute("INSERT INTO doc_info (id, path) VALUES (1, ?)", (str(self.root / "Documents" / "a.txt"),))
        c.commit()
        c.close()
        prod_store = FolderStore(db_path=prod_like_db, validator=self.validator)
        try:
            self.assertFalse(prod_store.needs_root_migration())
            self.assertIsNone(prod_store.get_root())
            self.assertFalse(prod_store.has_configured_root())
            self.assertEqual(prod_store.conn.execute("SELECT COUNT(*) FROM doc_info").fetchone()[0], 1)
        finally:
            prod_store.close()

    def test_migration_rule_2_single_enabled_root(self):
        legacy_db = Path(self.tmp.name) / "legacy_one.db"
        self._create_legacy_db(legacy_db, [("Documents", 1), ("Downloads", 0)])
        store = FolderStore(db_path=legacy_db, validator=self.validator)
        try:
            self.assertFalse(store.needs_root_migration())
            self.assertEqual(store.get_root(), self.root / "Documents")
            self.assertTrue(store.has_configured_root())
            self.assertGreaterEqual(store.get_selection_version(), 1)
        finally:
            store.close()

    def test_migration_rule_3_multiple_nested_roots_collapse_to_existing_ancestor(self):
        legacy_db = Path(self.tmp.name) / "legacy_nested.db"
        self._create_legacy_db(legacy_db, [(r"Documents\Work", 1), ("Documents", 1)])
        store = FolderStore(db_path=legacy_db, validator=self.validator)
        try:
            self.assertFalse(store.needs_root_migration())
            self.assertEqual(store.get_root(), self.root / "Documents")
            self.assertTrue(store.has_configured_root())
        finally:
            store.close()

    def test_migration_rule_4_non_nested_multiple_roots_preserves_data_and_raises(self):
        legacy_db = Path(self.tmp.name) / "legacy_ambiguous.db"
        self._create_legacy_db(legacy_db, [("Documents", 1), ("Downloads", 1)])
        store = FolderStore(db_path=legacy_db, validator=self.validator)
        try:
            self.assertTrue(store.needs_root_migration())
            self.assertEqual(
                store.get_pending_migration_roots(), ["Documents", "Downloads"]
            )
            with self.assertRaises(AmbiguousRootMigrationError) as ctx:
                store.get_root()
            self.assertEqual(ctx.exception.roots, ["Documents", "Downloads"])

            with self.assertRaises(AmbiguousRootMigrationError):
                store.snapshot_effective_selection()

            # Legacy rows are still preserved intact until explicit user resolution!
            count = store.conn.execute(
                "SELECT COUNT(*) FROM monitored_folders WHERE enabled = 1"
            ).fetchone()[0]
            self.assertEqual(count, 2)

            # User explicitly chooses initial single root -> resolves migration cleanly.
            res = store.configure_initial_root(self.outside)
            self.assertTrue(res.valid)
            self.assertFalse(store.needs_root_migration())
            self.assertEqual(store.get_root(), self.outside)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
