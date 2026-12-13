"""Unit tests for Step 1: PathValidator and FolderStore (V1 user-mode monitoring)."""

import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from app.monitoring.folder_store import FolderStore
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
        self.assertEqual(self.validator.to_relative("Documents/Work/"), r"Documents\Work")
        self.assertEqual(
            self.validator.normalize_path("Documents/Work/report.pdf"),
            self.docs_sub / "report.pdf",
        )

    def test_case_insensitive_boundary_and_prefix_trap(self):
        # Exact boundary and nested child work case-insensitively.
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

    def test_blocks_traversal_and_invalid_paths_outside_root(self):
        invalid_inputs = [
            "",
            "   ",
            "bad\x00path",
            "..",
            r"..\outside",
            r"Documents\..\..\outside",
            str(self.outside),
            str(self.outside / "secret.txt"),
            r"C:\Windows\System32",
            "C:relative.txt",
            r"\\server\share\file.txt",
        ]
        for candidate in invalid_inputs:
            with self.subTest(candidate=candidate):
                self.assertIsNone(self.validator.normalize_path(candidate))
                self.assertFalse(self.validator.is_within_root(candidate))

    def test_supported_extensions_and_excluded_directories(self):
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
        self.assertFalse(
            self.validator.is_excluded_relative(r"Documents\Work\notes.txt")
        )

    def test_validate_folder_selection_allows_root_and_subfolders_but_rejects_excluded(self):
        root_res = self.validator.validate_folder_selection(".")
        self.assertTrue(root_res.valid)
        self.assertEqual(root_res.relative_path, ".")

        docs_res = self.validator.validate_folder_selection(self.docs)
        self.assertTrue(docs_res.valid)
        self.assertEqual(docs_res.relative_path, "Documents")

        appdata_res = self.validator.validate_folder_selection(self.appdata)
        self.assertFalse(appdata_res.valid)
        self.assertEqual(appdata_res.reason, "excluded_directory")

        outside_res = self.validator.validate_folder_selection(self.outside)
        self.assertFalse(outside_res.valid)
        self.assertEqual(outside_res.reason, "outside_root")

        note = self.docs / "note.txt"
        note.write_text("hello", encoding="utf-8")
        file_res = self.validator.validate_folder_selection(note)
        self.assertFalse(file_res.valid)
        self.assertEqual(file_res.reason, "not_a_directory")

    def test_reparse_point_junction_and_symlink_blocked(self):
        # Create a real Windows directory junction (works without admin privileges).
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
                    ["."],
                    is_directory=False,
                    must_exist=True,
                )
            )

        # Also test mocked reparse-point and symlink lstat attributes deterministically.
        fake_reparse_stat = os.stat_result(
            (stat.S_IFDIR | 0o755, 0, 0, 1, 0, 0, 0, 0, 0, 0)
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
        _ = fake_reparse_stat

    def test_inaccessible_folder_and_disappearing_file_handled_gracefully(self):
        with patch("os.scandir", side_effect=PermissionError("Access denied")):
            res = self.validator.validate_folder_selection(self.docs)
            self.assertFalse(res.valid)
            self.assertEqual(res.reason, "inaccessible")

        with patch("os.lstat", side_effect=PermissionError("Access denied")):
            res = self.validator.validate_folder_selection(self.docs)
            self.assertFalse(res.valid)
            self.assertEqual(res.reason, "inaccessible")

        # Missing file is rejected when must_exist=True, allowed for deleted event check.
        missing = self.docs / "gone.txt"
        self.assertFalse(
            self.validator.is_path_monitored(
                missing, ["Documents"], is_directory=False, must_exist=True
            )
        )
        self.assertTrue(
            self.validator.is_path_monitored(
                missing, ["Documents"], is_directory=False, must_exist=False
            )
        )

    def test_is_path_monitored_enforces_selected_boundaries(self):
        doc_file = self.docs_sub / "report.pdf"
        doc_file.write_text("dummy", encoding="utf-8")
        backup_file = self.docs_backup / "report.pdf"
        backup_file.write_text("dummy", encoding="utf-8")
        ignored_ext = self.docs_sub / "script.py"
        ignored_ext.write_text("print(1)", encoding="utf-8")

        selected = ["Documents"]
        self.assertTrue(
            self.validator.is_path_monitored(doc_file, selected, is_directory=False)
        )
        self.assertFalse(
            self.validator.is_path_monitored(backup_file, selected, is_directory=False)
        )
        self.assertFalse(
            self.validator.is_path_monitored(ignored_ext, selected, is_directory=False)
        )
        self.assertFalse(
            self.validator.is_path_monitored(self.root, selected, is_directory=False)
        )

    def test_collapse_nested_selections(self):
        collapsed = self.validator.collapse_nested_selections(
            [r"Documents\Work", "documents", "DocumentsBackup", "Downloads"]
        )
        self.assertEqual(collapsed, ["Documents", "DocumentsBackup", "Downloads"])

        collapsed_root = self.validator.collapse_nested_selections(
            ["Documents", ".", "Downloads"]
        )
        self.assertEqual(collapsed_root, ["."])


class TestFolderStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "home"
        self.outside = Path(self.tmp.name) / "outside"
        self.db_path = Path(self.tmp.name) / "search.db"
        self.root.mkdir()
        self.outside.mkdir()
        (self.root / "Documents" / "Work").mkdir(parents=True)
        (self.root / "DocumentsBackup").mkdir()
        (self.root / "Downloads").mkdir()
        (self.root / "AppData").mkdir()

        self.validator = PathValidator(root_dir=self.root)
        self.store = FolderStore(db_path=self.db_path, validator=self.validator)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_add_list_remove_and_persistence_across_reopen(self):
        res1 = self.store.add_folder(self.root / "Documents")
        res2 = self.store.add_folder("documents")  # case-insensitive duplicate
        res3 = self.store.add_folder("Downloads")
        self.assertTrue(res1.valid and res2.valid and res3.valid)
        self.assertEqual(self.store.list_folders(), ["Documents", "Downloads"])

        # Re-open from disk and confirm persistence.
        self.store.close()
        reopened = FolderStore(db_path=self.db_path, validator=self.validator)
        try:
            self.assertEqual(reopened.list_folders(), ["Documents", "Downloads"])
            self.assertTrue(reopened.remove_folder("DOWNLOADS"))
            self.assertEqual(reopened.list_folders(), ["Documents"])
        finally:
            reopened.close()

    def test_allows_profile_root_and_collapses_nested_selections(self):
        self.store.add_folder(r"Documents\Work")
        self.store.add_folder("Documents")
        self.store.add_folder("DocumentsBackup")
        self.assertEqual(
            self.store.get_effective_folders(),
            ["Documents", "DocumentsBackup"],
        )

        self.store.add_folder(".")
        self.assertEqual(self.store.get_effective_folders(), ["."])
        self.assertEqual(self.store.get_effective_paths(), [self.root])

    def test_rejects_invalid_and_preserves_existing_on_set_folders_error(self):
        self.store.add_folder("Documents")
        with self.assertRaises(ValueError):
            self.store.set_folders(["Downloads", str(self.outside)])
        self.assertEqual(self.store.list_folders(), ["Documents"])

        bad = self.store.add_folder(self.root / "AppData")
        self.assertFalse(bad.valid)
        self.assertEqual(self.store.list_folders(), ["Documents"])

    def test_monitoring_state_separate_from_app_checkpoint_and_failure_log(self):
        # Create legacy app_checkpoint row and verify FolderStore leaves it untouched.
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
        self.store.add_failed_file(str(target).lower())  # case-insensitive dedup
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

        # Exact normalized keyword/token matching (case-insensitive)
        matches = self.store.search_failed_files("LOCKED offer")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["path"], str(target))
        self.assertTrue(matches[0]["is_failed"])

        dir_matches = self.store.search_failed_files("restricteddir")
        self.assertEqual(len(dir_matches), 1)
        self.assertEqual(dir_matches[0]["path"], str(locked_dir))

        # Must NOT match arbitrary substrings or parent profile/directory names
        self.assertEqual(self.store.search_failed_files("lock"), [])
        self.assertEqual(self.store.search_failed_files("Documents"), [])
        self.assertEqual(self.store.search_failed_files("home"), [])

        self.assertTrue(self.store.remove_failed_file(target))
        self.assertTrue(self.store.remove_failed_file(locked_dir))
        self.assertEqual(self.store.list_failed_files(), [])

    def test_has_configured_folders_distinguishes_fresh_vs_emptied(self):
        self.assertFalse(self.store.has_configured_folders())
        self.store.add_folder("Documents")
        self.assertTrue(self.store.has_configured_folders())
        self.store.remove_folder("Documents")
        self.assertEqual(self.store.list_folders(), [])
        self.assertTrue(self.store.has_configured_folders())


if __name__ == "__main__":
    unittest.main()

