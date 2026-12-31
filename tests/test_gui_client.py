from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from app.gui.settings_store import GuiSettings, load_settings, save_settings
from app.gui.viewmodels import (
    badge_for_status,
    describe_validation_reason,
    display_relative_path,
    filter_results,
    format_file_size,
    format_status_metrics,
    is_search_disabled_state,
    recommended_poll_ms,
    split_results,
)
from app.monitoring.control_pipe import ControlPipeClient, control_pipe_name


class _FakeBridge(QObject):
    connected = Signal(dict)
    connection_failed = Signal(str)
    status_updated = Signal(dict)
    search_completed = Signal(int, str, bool, dict)
    action_completed = Signal(str, bool, dict)
    daemon_exited = Signal(str)
    startup_progress = Signal(str)

    def __init__(self, db_path: Path):
        super().__init__()
        self.db_path = db_path
        self.search_calls: list[tuple[int, str, int]] = []
        self.actions: list[tuple[str, dict]] = []
        self.detached = False
        self.shutdown_requested = False
        self._seq = 0

    def start(self, *, auto_start: bool | None = None) -> None:
        pass

    def request_status(self) -> None:
        pass

    def request_search(self, query: str, limit: int) -> int:
        self._seq += 1
        self.search_calls.append((self._seq, query, limit))
        return self._seq

    def call_action(self, op: str, **params) -> None:
        self.actions.append((op, params))

    def request_daemon_shutdown(self) -> None:
        self.shutdown_requested = True

    def detach(self) -> None:
        self.detached = True


class TestGuiClient(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def test_gui_package_imports_zero_ml_or_db_modules(self):
        code = (
            "import sys, os; os.environ['QT_QPA_PLATFORM']='offscreen'; "
            "import app.gui.__main__, app.gui.main_window, app.gui.daemon_bridge, "
            "app.gui.tray, app.gui.dialogs.setup_dialog, app.gui.dialogs.recovery_dialog, "
            "app.gui.dialogs.diagnostics_dialog, app.gui.dialogs.settings_dialog; "
            "forbidden = ('torch','sentence_transformers','lancedb','sqlite3',"
            "'app.core.index_manager','app.monitoring.monitor_manager','app.monitoring.background'); "
            "bad = [m for m in forbidden if m in sys.modules]; "
            "assert not bad, f'Forbidden imports loaded: {bad}'; print('ZERO_ML_DB_OK')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("ZERO_ML_DB_OK", proc.stdout)

    def test_settings_store_roundtrip_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "gui_settings.json"
            # Missing file -> defaults
            dflt = load_settings(p)
            self.assertEqual(dflt.theme, "system")
            self.assertEqual(dflt.default_limit, 10)
            self.assertEqual(dflt.close_behavior, "close")

            # Save + reload + normalization
            save_settings(
                GuiSettings(theme="dark", default_limit=20, close_behavior="tray", window_width=1200, window_height=800),
                p,
            )
            loaded = load_settings(p)
            self.assertEqual(loaded.theme, "dark")
            self.assertEqual(loaded.default_limit, 20)
            self.assertEqual(loaded.close_behavior, "tray")
            self.assertEqual(loaded.window_width, 1200)

            # Corrupt file -> safe defaults
            p.write_text("{corrupt", encoding="utf-8")
            self.assertEqual(load_settings(p).theme, "system")

    def test_viewmodels_mapping_and_filtering(self):
        self.assertEqual(badge_for_status({"recovery_state": "ACTIVE"}).label, "ACTIVE")
        self.assertEqual(badge_for_status({"recovery_state": "ACTIVE", "live_dispatch_held": True}).label, "CATCHING UP")
        self.assertEqual(badge_for_status({"recovery_state": "TEMPORARILY_UNAVAILABLE"}).label, "TEMP UNAVAILABLE")
        self.assertFalse(badge_for_status({"recovery_state": "TEMPORARILY_UNAVAILABLE"}).search_disabled)
        self.assertTrue(is_search_disabled_state("RECOVERY_REQUIRED"))
        self.assertTrue(is_search_disabled_state("RECOVERING_SAME_VOLUME"))
        self.assertTrue(is_search_disabled_state("RECOVERING_CROSS_VOLUME"))
        self.assertTrue(is_search_disabled_state("CLEANING_OBSOLETE"))
        self.assertEqual(recommended_poll_ms({"recovery_state": "ACTIVE"}, window_visible=False), 0)
        self.assertEqual(recommended_poll_ms({"recovery_state": "ACTIVE", "watchdog_pending": 2}), 500)
        self.assertEqual(recommended_poll_ms({"recovery_state": "ACTIVE"}), 2000)
        self.assertIn("excluded", describe_validation_reason("excluded_directory"))
        self.assertEqual(format_file_size(2048), "2.0 KB")
        self.assertEqual(display_relative_path(r"C:\Docs\sub\a.pdf", r"C:\Docs"), r"sub\a.pdf")

        hits = [
            {"title": "A", "extension": ".pdf", "is_failed": False},
            {"title": "B", "extension": ".txt", "is_failed": True},
        ]
        self.assertEqual(len(filter_results(hits, "pdf")), 1)
        self.assertEqual(len(filter_results(hits, "failed")), 1)
        idx, fail = split_results(hits)
        self.assertEqual(len(idx), 1)
        self.assertEqual(len(fail), 1)
        self.assertIn("10 docs", format_status_metrics({"indexed_documents": 10, "vector_chunks": 42, "failed_files": ["x"], "daemon_pid": 99}))

    def test_main_window_stale_search_recovery_and_daemon_exit(self):
        from app.gui.main_window import BigOneMainWindow

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bridge = _FakeBridge(tmp_path / "search.db")
            win = BigOneMainWindow(
                bridge,
                GuiSettings(),
                settings_path=tmp_path / "settings.json",
                daemon_exit_notice_ms=0,
                enable_tray=False,
            )
            win.show()
            try:
                bridge.status_updated.emit({
                    "recovery_state": "ACTIVE",
                    "selected_root": str(tmp_path),
                    "indexed_documents": 2,
                    "vector_chunks": 5,
                    "failed_files": [],
                    "daemon_pid": 1234,
                })
                QApplication.processEvents()
                self.assertTrue(win.search_input.isEnabled())

                # Issue query 1 (slow) then query 2 (fast); return 2 then stale 1.
                win.search_input.setText("alpha")
                win._execute_search_now()
                seq1 = bridge.search_calls[-1][0]
                win.search_input.setText("beta")
                win._execute_search_now()
                seq2 = bridge.search_calls[-1][0]

                bridge.search_completed.emit(
                    seq2,
                    "beta",
                    True,
                    {"results": [{"title": "beta.txt", "path": str(tmp_path / "beta.txt"), "extension": ".txt", "score": 0.9, "is_failed": False}]},
                )
                bridge.search_completed.emit(
                    seq1,
                    "alpha",
                    True,
                    {"results": [{"title": "alpha.txt", "path": str(tmp_path / "alpha.txt"), "extension": ".txt", "score": 0.1, "is_failed": False}]},
                )
                QApplication.processEvents()
                self.assertEqual(win.summary_label.text(), "1 indexed  ·  0 failed")
                self.assertEqual(win.results_list.item(1).data(0x0100)["title"], "beta.txt")

                # TEMPORARILY_UNAVAILABLE keeps search enabled with warning banner.
                bridge.status_updated.emit({
                    "recovery_state": "TEMPORARILY_UNAVAILABLE",
                    "last_health_reason": "permission_denied",
                    "selected_root": str(tmp_path),
                })
                QApplication.processEvents()
                self.assertTrue(win.search_input.isEnabled())
                self.assertFalse(win.banner.isHidden())

                # RECOVERY_REQUIRED disables search and displays exact search_message.
                bridge.status_updated.emit({
                    "recovery_state": "RECOVERY_REQUIRED",
                    "search_message": "Root folder missing — pick a replacement.",
                })
                QApplication.processEvents()
                self.assertFalse(win.search_input.isEnabled())
                self.assertEqual(win.stack.currentIndex(), 2)
                self.assertIn("Root folder missing", win.disabled_msg.text())

                # Daemon exit triggers clean detach without shutting down daemon.
                bridge.daemon_exited.emit("process_terminated")
                QApplication.processEvents()
                self.assertTrue(bridge.detached)
                self.assertFalse(bridge.shutdown_requested)
            finally:
                win.close()

    def test_two_process_lifecycle_rules(self):
        """Real subprocess check:
        1. Killing/closing GUI leaves daemon alive and serving RPC.
        2. Killing daemon causes thin GUI to exit automatically.
        """
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root_dir = base / "root"
            root_dir.mkdir()
            db_path = base / "search.db"
            lance_dir = base / "lancedb"
            pipe = control_pipe_name(db_path)

            daemon_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "app.monitoring",
                    "--db",
                    str(db_path),
                    "--lancedb",
                    str(lance_dir),
                    "--root",
                    str(root_dir),
                    "run",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            gui1 = None
            gui2 = None
            real_daemon_pid: int | None = None
            try:
                client = ControlPipeClient(pipe)
                try:
                    client.connect(timeout=30.0)
                    hello = client.request("hello")
                    self.assertTrue(hello["ok"])
                    # On Windows venvs, .venv\Scripts\python.exe may spawn a real child PID.
                    real_daemon_pid = int(hello["daemon_pid"])
                    self.assertGreater(real_daemon_pid, 0)
                finally:
                    client.close()

                gui_env = dict(os.environ)
                gui_env["QT_QPA_PLATFORM"] = "offscreen"
                gui_cmd = [
                    sys.executable,
                    "-m",
                    "app.gui",
                    "--db",
                    str(db_path),
                    "--lancedb",
                    str(lance_dir),
                    "--root",
                    str(root_dir),
                    "--no-autostart",
                    "--no-tray",
                    "--daemon-exit-notice-ms",
                    "0",
                ]

                # Rule 1: GUI exits -> Daemon keeps running untouched.
                gui1 = subprocess.Popen(gui_cmd, env=gui_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                time.sleep(2.0)
                self.assertIsNone(gui1.poll(), "GUI1 should stay running while daemon is alive")
                gui1.terminate()
                gui1.wait(timeout=5.0)

                time.sleep(0.3)
                self.assertIsNone(daemon_proc.poll(), "Daemon must survive GUI termination")
                check_client = ControlPipeClient(pipe)
                try:
                    check_client.connect(timeout=3.0)
                    self.assertTrue(check_client.request("ping")["ok"])
                finally:
                    check_client.close()

                # Rule 2: Daemon exits -> GUI detects via WaitForSingleObject/pipe and closes!
                gui2 = subprocess.Popen(gui_cmd, env=gui_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                time.sleep(2.0)
                self.assertIsNone(gui2.poll(), "GUI2 should stay running while daemon is alive")
                import signal as _sig
                os.kill(real_daemon_pid, _sig.SIGTERM)
                if daemon_proc.poll() is None:
                    try:
                        daemon_proc.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        daemon_proc.kill()

                rc2 = gui2.wait(timeout=6.0)
                self.assertEqual(rc2, 0, f"GUI2 should exit cleanly when daemon dies (got {rc2})")
            finally:
                for proc in (gui1, gui2, daemon_proc):
                    if proc is not None and proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=3.0)
                if real_daemon_pid is not None:
                    import signal as _sig
                    try:
                        os.kill(real_daemon_pid, _sig.SIGTERM)
                    except OSError:
                        pass


if __name__ == "__main__":
    unittest.main()

