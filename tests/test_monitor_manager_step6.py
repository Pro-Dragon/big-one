from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

from app.config import EMBEDDING_DIM
from app.monitoring.background import (
    DEFAULT_TASK_NAME,
    build_startup_task_command,
    install_startup_task,
    main as cli_main,
    query_startup_task,
    run_background_monitor,
    uninstall_startup_task,
)
from app.monitoring.monitor_manager import MonitorManager


class _DeterministicEncoder:
    def __init__(self):
        self.calls = 0

    def encode(self, text, **kwargs):
        self.calls += 1
        items = [text] if isinstance(text, str) else list(text)
        vectors = []
        for item in items:
            low = item.lower()
            vec = np.zeros(EMBEDDING_DIM, dtype=np.float32)
            vec[0] = 1.0 if "python" in low else 0.1
            vec[1] = 1.0 if "resume" in low else 0.1
            vec[2] = 1.0 if "budget" in low else 0.1
            vec[3] = 1.0 if "quarterly" in low else 0.1
            norm = float(np.linalg.norm(vec))
            vectors.append(vec / norm)
        return np.asarray(vectors, dtype=np.float32)


def _wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


class TestMonitorManagerStep6(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name)
        self.home = self.base / "home"
        self.docs = self.home / "Documents"
        self.downloads = self.home / "Downloads"
        self.unselected = self.home / "Staging"
        for folder in (self.docs, self.downloads, self.unselected):
            folder.mkdir(parents=True, exist_ok=True)

        self.db_path = self.base / "search.db"
        self.lance_dir = self.base / "lancedb"
        self.encoder = _DeterministicEncoder()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_end_to_end_live_lifecycle_create_modify_rename_move_delete_and_search(self):
        preexisting = self.docs / "startup_notes.txt"
        preexisting.write_text("Python startup reconciliation note.", encoding="utf-8")

        # Pre-configure Documents before starting MonitorManager.
        mgr = MonitorManager(
            db_path=self.db_path,
            lance_dir=self.lance_dir,
            root_dir=self.home,
            debounce_seconds=0.05,
            reconciliation_interval=86400.0,
            periodic_poll_seconds=1.0,
            stability_wait=0.0,
            retry_attempts=2,
            retry_delay=0.02,
            encoder=self.encoder,
        )
        mgr.configure_initial_root("Documents")

        try:
            mgr.start(reconcile_on_start=True)
            self.assertTrue(mgr.is_running())
            self.assertTrue(mgr.watcher.is_running())
            self.assertTrue(mgr.worker.is_running())

            # 1. Startup reconciliation indexed pre-existing file
            self.assertTrue(
                _wait_for(
                    lambda: mgr.index_manager.get_document_by_path(preexisting)
                    is not None
                )
            )
            self.assertTrue(mgr.wait_until_idle(timeout=3.0))

            # Unsupported extension & excluded directory ignored live
            (self.docs / "binary.exe").write_bytes(b"\x00\x01")
            ignored_dir = self.docs / "node_modules"
            ignored_dir.mkdir(exist_ok=True)
            (ignored_dir / "ignored.txt").write_text("Python ignored.", encoding="utf-8")

            # 2. Live file creation indexes document & makes it searchable
            live_file = self.docs / "draft_report.txt"
            live_file.write_text("Python initial draft report.", encoding="utf-8")
            self.assertTrue(
                _wait_for(
                    lambda: mgr.index_manager.get_document_by_path(live_file)
                    is not None
                )
            )
            hits_create = mgr.search("draft", limit=5)
            self.assertTrue(any(h["path"] == str(live_file) for h in hits_create))

            # 3. Live modification updates index cleanly
            live_file.write_text(
                "Quarterly budget forecast revised now.", encoding="utf-8"
            )
            self.assertTrue(
                _wait_for(
                    lambda: any(
                        h["path"] == str(live_file)
                        for h in mgr.search("quarterly", limit=5)
                    )
                )
            )

            # 4. Live rename within selected folder updates metadata & chunk-0 stem
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))
            renamed_file = self.docs / "final_summary.txt"
            live_file.rename(renamed_file)
            self.assertTrue(
                _wait_for(
                    lambda: mgr.index_manager.get_document_by_path(renamed_file)
                    is not None
                    and mgr.index_manager.get_document_by_path(live_file) is None
                )
            )
            self.assertTrue(
                _wait_for(
                    lambda: any(
                        h["path"] == str(renamed_file)
                        for h in mgr.search("summary", limit=5)
                    )
                )
            )

            # 5. Live move outside selected boundary removes document
            moved_out = self.unselected / "final_summary.txt"
            renamed_file.rename(moved_out)
            self.assertTrue(
                _wait_for(
                    lambda: mgr.index_manager.get_document_by_path(renamed_file)
                    is None
                )
            )
            self.assertFalse(
                any(
                    h["path"] == str(renamed_file)
                    for h in mgr.search("quarterly", limit=5)
                )
            )

            # 6. Live move from unselected folder into selected folder indexes it
            moved_back = self.docs / "imported_budget.txt"
            moved_out.rename(moved_back)
            self.assertTrue(
                _wait_for(
                    lambda: mgr.index_manager.get_document_by_path(moved_back)
                    is not None
                )
            )
            self.assertTrue(
                any(
                    h["path"] == str(moved_back)
                    for h in mgr.search("imported", limit=5)
                )
            )

            # 7. Live deletion removes searchable content
            moved_back.unlink()
            self.assertTrue(
                _wait_for(
                    lambda: mgr.index_manager.get_document_by_path(moved_back) is None
                )
            )
            self.assertFalse(
                any(
                    h["path"] == str(moved_back)
                    for h in mgr.search("quarterly", limit=5)
                )
            )
            self.assertIsNone(mgr.index_manager.get_document_by_path(ignored_dir / "ignored.txt"))

            status = mgr.status()
            self.assertTrue(status["running"])
            self.assertTrue(status["watcher_running"])
            self.assertTrue(status["worker_running"])
            self.assertEqual(status["indexed_documents"], 1)
        finally:
            mgr.close()

        self.assertFalse(mgr.is_running())
        self.assertFalse(mgr.watcher.is_running())
        self.assertFalse(mgr.worker.is_running())

    def test_live_folder_selection_changes_and_periodic_reconciliation(self):
        dl_doc = self.downloads / "resume_live.txt"
        dl_doc.write_text("Resume newly selected downloads file.", encoding="utf-8")

        fake_clock = [1000.0]
        mgr = MonitorManager(
            db_path=self.db_path,
            lance_dir=self.lance_dir,
            root_dir=self.home,
            debounce_seconds=0.05,
            reconciliation_interval=100.0,
            periodic_poll_seconds=0.05,
            stability_wait=0.0,
            retry_attempts=1,
            retry_delay=0.01,
            encoder=self.encoder,
            clock=lambda: fake_clock[0],
        )

        # Pre-configure Documents for this live manager test
        self.assertTrue(mgr.configure_initial_root("Documents").valid)

        with mgr:
            self.assertEqual(mgr.get_root(), self.docs)
            self.assertTrue(mgr.wait_until_idle(timeout=3.0))
            first_ts = mgr.reconciler.get_last_reconciled_at()
            self.assertIsNotNone(first_ts)

            # Switch root to Downloads via recovery -> refreshes Watchdog watches & reconciles dl_doc
            res = mgr.recover_root("Downloads", initiate_if_active=True)
            self.assertTrue(res.ok)
            self.assertTrue(
                _wait_for(
                    lambda: mgr.index_manager.get_document_by_path(dl_doc) is not None
                )
            )
            self.assertTrue(mgr.watcher.is_running())

            # Single-root can also be recovered to a folder outside Path.home()
            outside_dir = self.home.parent / "OutsideProjects"
            outside_dir.mkdir(exist_ok=True)
            outside_doc = outside_dir / "external.txt"
            outside_doc.write_text("External project brief.", encoding="utf-8")
            res_out = mgr.recover_root(outside_dir, initiate_if_active=True)
            self.assertTrue(res_out.ok)
            self.assertTrue(
                _wait_for(
                    lambda: (
                        mgr.index_manager.get_document_by_path(outside_doc) is not None
                        and mgr.index_manager.get_document_by_path(dl_doc) is None
                    )
                )
            )

            # Advance clock past 100s -> periodic background timer runs reconcile_all
            fake_clock[0] = 1200.0
            self.assertTrue(
                _wait_for(
                    lambda: (mgr.reconciler.get_last_reconciled_at() or 0.0) >= 1200.0,
                    timeout=3.0,
                )
            )

    def test_background_cli_and_windows_task_scheduler_commands(self):
        doc = self.docs / "cli_sample.txt"
        doc.write_text("Python command line search check.", encoding="utf-8")

        common = [
            "--db",
            str(self.db_path),
            "--lancedb",
            str(self.lance_dir),
            "--root",
            str(self.home),
        ]

        # 1. initial setup & root show & second setup rejection
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli_main([*common, "setup", "Documents"], encoder=self.encoder)
        self.assertEqual(rc, 0)
        self.assertIn("Configured initial root:", out.getvalue())

        out_dup = io.StringIO()
        with redirect_stdout(out_dup):
            rc_dup = cli_main([*common, "setup", "Downloads"], encoder=self.encoder)
        self.assertEqual(rc_dup, 2)

        out_show = io.StringIO()
        with redirect_stdout(out_show):
            rc_show = cli_main([*common, "root", "show"], encoder=self.encoder)
        self.assertEqual(rc_show, 0)
        shown = json.loads(out_show.getvalue())
        self.assertEqual(Path(shown["selected_root"]), self.docs)

        # 2. reconcile & status & search
        out_rec = io.StringIO()
        with redirect_stdout(out_rec):
            rc_rec = cli_main([*common, "reconcile"], encoder=self.encoder)
        self.assertEqual(rc_rec, 0)
        self.assertEqual(json.loads(out_rec.getvalue())["created"], 1)

        out_status = io.StringIO()
        with redirect_stdout(out_status):
            rc_status = cli_main([*common, "status"], encoder=self.encoder)
        self.assertEqual(rc_status, 0)
        self.assertEqual(json.loads(out_status.getvalue())["indexed_documents"], 1)

        out_search = io.StringIO()
        with redirect_stdout(out_search):
            rc_search = cli_main(
                [*common, "search", "sample", "--limit", "5"],
                encoder=self.encoder,
            )
        self.assertEqual(rc_search, 0)
        hits = json.loads(out_search.getvalue())
        self.assertTrue(any(h["path"] == str(doc) for h in hits))

        # 3. run --once and graceful stop_event shutdown
        rc_once = cli_main([*common, "run", "--once"], encoder=self.encoder)
        self.assertEqual(rc_once, 0)

        stop_evt = threading.Event()
        timer = threading.Timer(0.15, stop_evt.set)
        timer.start()
        try:
            rc_daemon = run_background_monitor(
                db_path=self.db_path,
                lance_dir=self.lance_dir,
                root_dir=self.home,
                debounce_seconds=0.05,
                encoder=self.encoder,
                stop_event=stop_evt,
            )
            self.assertEqual(rc_daemon, 0)
        finally:
            timer.cancel()

        # 4. Windows Task Scheduler non-admin ONLOGON command builder & CLI
        recorded: list[list[str]] = []

        def fake_runner(cmd, **kwargs):
            recorded.append(list(cmd))
            return subprocess.CompletedProcess(
                cmd, returncode=0, stdout="SUCCESS", stderr=""
            )

        res_install = install_startup_task(
            task_name=DEFAULT_TASK_NAME,
            db_path=self.db_path,
            lance_dir=self.lance_dir,
            root_dir=self.home,
            interval_seconds=3600,
            runner=fake_runner,
        )
        self.assertTrue(res_install.ok)
        install_cmd = recorded[-1]
        self.assertEqual(install_cmd[0], "schtasks.exe")
        self.assertIn("/Create", install_cmd)
        self.assertIn("ONLOGON", install_cmd)
        self.assertIn("LIMITED", install_cmd)
        self.assertNotIn("HIGHEST", install_cmd)
        self.assertIn(DEFAULT_TASK_NAME, install_cmd)

        self.assertEqual(
            cli_main([*common, "startup", "status"], schtasks_runner=fake_runner), 0
        )
        self.assertIn("/Query", recorded[-1])

        self.assertEqual(
            cli_main([*common, "startup", "uninstall"], schtasks_runner=fake_runner),
            0,
        )
        self.assertIn("/Delete", recorded[-1])
        self.assertTrue(query_startup_task(runner=fake_runner).ok)
        self.assertTrue(uninstall_startup_task(runner=fake_runner).ok)
        built = build_startup_task_command()
        self.assertEqual(built[built.index("/RL") + 1], "LIMITED")


if __name__ == "__main__":
    unittest.main()
