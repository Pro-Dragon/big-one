"""Regression tests for incremental/scope-aware recovery, search availability gates,
and Windows cross-process ownership locking.
"""

from contextlib import redirect_stderr, redirect_stdout
import ctypes
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

from app.core.retrieval import retrive_docs
from app.core.search_engine import SearchEngine
from app.core.search_policy import (
    RECOVERY_ACTIVE,
    RECOVERY_CLEANING_OBSOLETE,
    RECOVERY_CROSS_VOLUME,
    RECOVERY_REQUIRED,
    RECOVERY_SAME_VOLUME,
    RECOVERY_TEMP_UNAVAILABLE,
    SearchUnavailableError,
    get_search_gate,
)
from app.monitoring.background import main as cli_main
from app.monitoring.folder_store import FolderStore
from app.monitoring.monitor_manager import MonitorManager
from app.monitoring.path_validator import RootHealthResult
from app.monitoring.process_lock import (
    ProcessLockError,
    ProcessOwnershipLock,
    canonical_db_lock_path,
    is_process_lock_held,
)
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch


_REPO_ROOT = str(Path(__file__).resolve().parents[1])


class _FakeEncoder:
    """Deterministic 384-D offline encoder for unit and subprocess tests."""

    def __init__(self, dim: int = 384):
        self.dim = dim

    def encode(self, texts, **_kwargs):
        items = [texts] if isinstance(texts, str) else list(texts)
        rows = []
        for item in items:
            low = item.lower()
            vec = [
                1.0 if "python" in low else 0.1,
                1.0 if "budget" in low else 0.1,
                1.0 if "locked" in low else 0.1,
                1.0 if "accessible" in low else 0.1,
            ]
            if self.dim > 4:
                vec.extend([0.0] * (self.dim - 4))
            rows.append(vec[: self.dim])
        return np.asarray(rows, dtype=np.float32)


class _DummyProfiler:
    def checkpoint(self, _label: str) -> None:
        return None


_SUBPROCESS_PREAMBLE = """
import sys, types, numpy as np
class _SubFakeEncoder:
    def encode(self, texts, **_kwargs):
        items = [texts] if isinstance(texts, str) else list(texts)
        rows = []
        for item in items:
            low = item.lower()
            vec = [
                1.0 if "python" in low else 0.1,
                1.0 if "budget" in low else 0.1,
                1.0 if "locked" in low else 0.1,
                1.0 if "accessible" in low else 0.1,
            ] + [0.0] * 380
            rows.append(vec)
        return np.asarray(rows, dtype=np.float32)
fake_mod = types.ModuleType("models.model_loader")
fake_mod.model = _SubFakeEncoder()
fake_pkg = types.ModuleType("models")
fake_pkg.model_loader = fake_mod
sys.modules.setdefault("models", fake_pkg)
sys.modules.setdefault("models.model_loader", fake_mod)
"""


class TestIncrementalScopeAwareRecovery(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.root_a = self.base / "RootA"
        self.root_b = self.base / "RootB"
        self.root_a.mkdir()
        self.root_b.mkdir()
        self.db_path = self.base / "db" / "search.db"
        self.lance_dir = self.base / "lancedb"
        self.encoder = _FakeEncoder()

    def tearDown(self):
        self._tmp.cleanup()

    def _new_manager(self) -> MonitorManager:
        return MonitorManager(
            db_path=self.db_path,
            lance_dir=self.lance_dir,
            root_dir=self.home,
            encoder=self.encoder,
            debounce_seconds=0.05,
            stability_wait=0.01,
            periodic_poll_seconds=0.5,
        )

    def test_same_volume_recovery_completes_with_inaccessible_subdir_and_file_preserved(self):
        # Phase 1: Index RootB with LockedSub/keep.txt + locked_file.txt + extra_delete.txt
        locked_dir = self.root_b / "LockedSub"
        locked_dir.mkdir()
        keep_sub = locked_dir / "keep.txt"
        keep_sub.write_text("python keep nested locked subtree", encoding="utf-8")

        locked_file = self.root_b / "locked_file.txt"
        locked_file.write_text("budget locked file previous content", encoding="utf-8")

        obsolete_file = self.root_b / "remove_me.txt"
        obsolete_file.write_text("budget obsolete file removed before recovery", encoding="utf-8")

        accessible_doc = self.root_b / "fresh.txt"
        accessible_doc.write_text("accessible initial content", encoding="utf-8")

        mgr = self._new_manager()
        try:
            self.assertTrue(mgr.configure_initial_root(self.root_b).valid)
            mgr.start(reconcile_on_start=True)
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))

            mgr.worker.retry_attempts = 1
            mgr.worker.retry_delay = 0.01
            mgr.index_manager.retry_attempts = 1
            mgr.index_manager.retry_delay = 0.01
            mgr.initiate_recovery("user_requested")
            # Update accessible_doc + locked_file (so reconciler tries to extract it) and remove obsolete_file
            accessible_doc.write_text("accessible updated python content", encoding="utf-8")
            locked_file.write_text("budget locked file modified unreadable", encoding="utf-8")
            obsolete_file.unlink()
            # Trigger permission failure on locked_file content open/extract and locked_dir scandir
            orig_scandir = os.scandir
            scandir_calls = 0

            def gated_scandir(path):
                nonlocal scandir_calls
                if os.path.normcase(os.path.abspath(str(path))) == os.path.normcase(
                    os.path.abspath(str(locked_dir))
                ):
                    scandir_calls += 1
                    raise PermissionError("LockedSub denied")
                return orig_scandir(path)

            orig_extract = mgr.index_manager._extract_and_chunk
            extract_calls = 0

            def gated_extract(path):
                nonlocal extract_calls
                if os.path.normcase(os.path.abspath(str(path))) == os.path.normcase(
                    os.path.abspath(str(locked_file))
                ):
                    extract_calls += 1
                    raise PermissionError("locked_file read denied")
                return orig_extract(path)

            with patch("app.monitoring.reconciler.os.scandir", side_effect=gated_scandir), patch.object(
                mgr.index_manager, "_extract_and_chunk", side_effect=gated_extract
            ):
                res = mgr.recover_root(self.root_b)
                self.assertTrue(res.ok)
                self.assertEqual(res.recovery_state, RECOVERY_SAME_VOLUME)
                self.assertTrue(mgr.wait_until_idle(timeout=5.0))

            status = mgr.status()
            # Decision 1B: reaches ACTIVE cleanly despite failed_files entries, with no infinite retries!
            self.assertEqual(status["recovery_state"], RECOVERY_ACTIVE)
            self.assertTrue(status["search_enabled"])
            self.assertEqual(scandir_calls, 1)
            self.assertGreaterEqual(extract_calls, 1)
            self.assertLessEqual(extract_calls, 2)
            self.assertIn(str(locked_dir), status["failed_files"])
            self.assertIn(str(locked_file), status["failed_files"])

            # Accessible changes took effect: obsolete_file cleaned, accessible_doc updated
            self.assertIsNone(mgr.index_manager.get_document_by_path(obsolete_file))
            # Inaccessible subtree & file remain indexed and searchable in ACTIVE!
            self.assertIsNotNone(mgr.index_manager.get_document_by_path(keep_sub))
            self.assertIsNotNone(mgr.index_manager.get_document_by_path(locked_file))
            results = mgr.search("accessible updated python", limit=10)
            self.assertTrue(any(r.get("path") == str(accessible_doc) for r in results))
            sub_results = mgr.search("keep nested locked subtree", limit=10)
            self.assertTrue(any(r.get("path") == str(keep_sub) for r in sub_results))
        finally:
            mgr.close()

    def test_temporarily_unavailable_root_does_not_complete_recovery_or_wipe_index(self):
        doc = self.root_a / "stay.txt"
        doc.write_text("python stay indexed during disconnect", encoding="utf-8")

        mgr = self._new_manager()
        try:
            self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
            mgr.start(reconcile_on_start=True)
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))

            with patch.object(
                mgr.validator,
                "classify_root_health",
                return_value=RootHealthResult(
                    status="temporarily_unavailable",
                    reason="drive_offline",
                    resolved_path=self.root_a,
                ),
            ):
                mgr.check_root_health(reconcile_if_recovered=False)
                report = mgr.reconciler.reconcile_all(apply_directly=True)
                self.assertTrue(report.root_unavailable)
                self.assertEqual(mgr.status()["recovery_state"], RECOVERY_TEMP_UNAVAILABLE)
                self.assertIsNotNone(mgr.index_manager.get_document_by_path(doc))
                self.assertTrue(mgr.status()["search_enabled"])
        finally:
            mgr.close()

    def test_interrupted_recovery_resumes_idempotently_without_duplicates(self):
        old_doc = self.root_a / "old_a.txt"
        old_doc.write_text("python old_a document", encoding="utf-8")
        new_doc = self.root_b / "new_b.txt"
        new_doc.write_text("budget new_b document", encoding="utf-8")

        mgr = self._new_manager()
        try:
            self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
            mgr.start(reconcile_on_start=True)
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))

            mgr.worker.retry_attempts = 1
            mgr.worker.retry_delay = 0.01
            mgr.index_manager.retry_attempts = 1
            mgr.index_manager.retry_delay = 0.01
            mgr.initiate_recovery("user_requested")
            # Simulate interruption right after begin_root_recovery before queue drains:
            res = mgr.recover_root(self.root_b)
            self.assertTrue(res.ok)
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))
        finally:
            mgr.close()

        # Re-enter SAME_VOLUME interrupted state explicitly and restart without duplicating rows
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "UPDATE monitoring_state SET value = ? WHERE key = 'recovery_state'",
            (RECOVERY_SAME_VOLUME,),
        )
        conn.commit()
        conn.close()

        mgr2 = self._new_manager()
        try:
            mgr2.start(reconcile_on_start=True)
            self.assertTrue(mgr2.wait_until_idle(timeout=5.0))
            self.assertEqual(mgr2.status()["recovery_state"], RECOVERY_ACTIVE)
            rows = mgr2.index_manager.conn.execute(
                "SELECT id, path FROM doc_info"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][1], str(new_doc))
            self.assertEqual(mgr2.semantic.count(), 1)
        finally:
            mgr2.close()


class TestSearchAvailabilityAndInFlightGate(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.root_a = self.base / "RootA"
        self.root_b = self.base / "RootB"
        self.root_a.mkdir()
        self.root_b.mkdir()
        self.db_path = self.base / "db" / "search.db"
        self.lance_dir = self.base / "lancedb"
        self.encoder = _FakeEncoder()

    def tearDown(self):
        self._tmp.cleanup()

    def _new_manager(self) -> MonitorManager:
        return MonitorManager(
            db_path=self.db_path,
            lance_dir=self.lance_dir,
            root_dir=self.home,
            encoder=self.encoder,
            debounce_seconds=0.05,
            stability_wait=0.01,
            periodic_poll_seconds=0.5,
        )

    def test_search_blocked_across_recovery_states_and_persists_across_restart(self):
        doc_a = self.root_a / "notes.txt"
        doc_a.write_text("python search availability test document", encoding="utf-8")
        mgr = self._new_manager()
        try:
            self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
            mgr.start(reconcile_on_start=True)
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))

            # Works in ACTIVE
            self.assertGreaterEqual(len(mgr.search("python")), 1)
            status_active = mgr.status()
            self.assertTrue(status_active["search_enabled"])
            self.assertIsNone(status_active["search_unavailable_reason"])

            # Enter RECOVERY_REQUIRED -> all public search entry points reject!
            mgr.worker.retry_attempts = 1
            mgr.worker.retry_delay = 0.01
            mgr.index_manager.retry_attempts = 1
            mgr.index_manager.retry_delay = 0.01
            mgr.initiate_recovery("user_requested")
            status_req = mgr.status()
            self.assertFalse(status_req["search_enabled"])
            self.assertEqual(status_req["search_unavailable_reason"], "recovery_required")
            self.assertTrue(status_req["search_message"])

            with self.assertRaises(SearchUnavailableError):
                mgr.search("python")

            bm25_conn = sqlite3.connect(self.db_path)
            try:
                bm25 = Bm25Search(bm25_conn, read_only=True)
                sem = SemanticSearch(db_path=self.lance_dir, encoder=self.encoder, read_only=True)
                engine = SearchEngine(bm25, sem, _DummyProfiler())
                with self.assertRaises(SearchUnavailableError):
                    engine.search("python")
                with self.assertRaises(SearchUnavailableError):
                    bm25.bm25_search("python", 10)
                with self.assertRaises(SearchUnavailableError):
                    retrive_docs({1: 1.0}, 5, conn=bm25_conn)
                with self.assertRaises(SearchUnavailableError):
                    mgr.folder_store.search_failed_files("notes")
            finally:
                bm25_conn.close()

            # Cancelled recovery leaves search disabled too
            mgr.recover_root(self.root_b)
            mgr.cancel_recovery("user_aborted")
            self.assertEqual(mgr.status()["recovery_state"], RECOVERY_REQUIRED)
            with self.assertRaises(SearchUnavailableError):
                mgr.search("python")

            # Also check CLI search returns exit code 3 + structured error JSON on stderr
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = cli_main(
                    [
                        "--db",
                        str(self.db_path),
                        "--lancedb",
                        str(self.lance_dir),
                        "--root",
                        str(self.home),
                        "search",
                        "python",
                    ],
                    encoder=self.encoder,
                )
            self.assertEqual(rc, 3)
            payload = json.loads(err_buf.getvalue())
            self.assertEqual(payload["error"], "recovery_required")
            self.assertEqual(payload["recovery_state"], RECOVERY_REQUIRED)
        finally:
            mgr.close()

        # Restart with persisted RECOVERY_REQUIRED: still disabled until recovery completes!
        mgr2 = self._new_manager()
        try:
            self.assertFalse(mgr2.status()["search_enabled"])
            with self.assertRaises(SearchUnavailableError):
                mgr2.search("python")

            res = mgr2.recover_root(self.root_b, apply_directly=True)
            self.assertTrue(res.ok)
            self.assertEqual(mgr2.status()["recovery_state"], RECOVERY_ACTIVE)
            self.assertTrue(mgr2.status()["search_enabled"])
            # RootB is empty, returns [] cleanly without error once ACTIVE
            self.assertEqual(mgr2.search("python"), [])
        finally:
            mgr2.close()

    def test_inflight_search_finishes_before_destructive_recovery_mutates_store(self):
        doc_a = self.root_a / "critical.txt"
        doc_a.write_text("python critical search document", encoding="utf-8")
        mgr = self._new_manager()
        try:
            self.assertTrue(mgr.configure_initial_root(self.root_a).valid)
            mgr.start(reconcile_on_start=True)
            self.assertTrue(mgr.wait_until_idle(timeout=4.0))

            search_inside = threading.Event()
            allow_search_finish = threading.Event()
            events: list[str] = []

            orig_semantic = mgr.semantic.semantic_search

            def blocking_semantic(query, limit, **kwargs):
                events.append("search_entered_semantic")
                search_inside.set()
                self.assertTrue(allow_search_finish.wait(timeout=4.0))
                res = orig_semantic(query, limit, **kwargs)
                events.append("search_exited_semantic")
                return res

            search_result_holder: list = []
            search_err_holder: list[Exception] = []

            def run_search():
                try:
                    search_result_holder.append(mgr.search("python"))
                except Exception as exc:
                    search_err_holder.append(exc)

            with patch.object(mgr.semantic, "semantic_search", side_effect=blocking_semantic):
                t_search = threading.Thread(target=run_search, daemon=True)
                t_search.start()
                self.assertTrue(search_inside.wait(timeout=3.0))

                # Start initiate_recovery on another thread; it must block until t_search exits!
                rec_done = threading.Event()
                orig_abort = mgr.folder_store.enter_recovery_required

                def wrapped_enter_recovery(*args, **kwargs):
                    events.append("recovery_mutated_state")
                    return orig_abort(*args, **kwargs)

                def run_rec():
                    with patch.object(
                        mgr.folder_store,
                        "enter_recovery_required",
                        side_effect=wrapped_enter_recovery,
                    ):
                        mgr.initiate_recovery("user_requested", timeout=4.0)
                    rec_done.set()

                t_rec = threading.Thread(target=run_rec, daemon=True)
                t_rec.start()

                # Wait until gate flips into recovery-blocking mode before testing new concurrent search
                gate = get_search_gate(self.db_path)
                deadline = time.monotonic() + 3.0
                while not gate.is_blocking() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(gate.is_blocking())

                # Recovery has NOT mutated recovery_state yet because t_search is still inside!
                self.assertEqual(mgr.folder_store.get_recovery_state(), RECOVERY_ACTIVE)
                # Meanwhile any NEW search request is rejected immediately while gate is blocking
                with self.assertRaises(SearchUnavailableError):
                    mgr.search("python")

                # Release the in-flight search -> it completes cleanly BEFORE state mutation!
                allow_search_finish.set()
                t_search.join(timeout=3.0)
                t_rec.join(timeout=3.0)
                self.assertTrue(rec_done.is_set())

            self.assertEqual(search_err_holder, [])
            self.assertEqual(len(search_result_holder), 1)
            self.assertGreaterEqual(len(search_result_holder[0]), 1)
            self.assertEqual(
                events,
                [
                    "search_entered_semantic",
                    "search_exited_semantic",
                    "recovery_mutated_state",
                ],
            )
            self.assertEqual(mgr.folder_store.get_recovery_state(), RECOVERY_REQUIRED)
        finally:
            mgr.close()


class TestCrossProcessOwnershipLock(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.root_a = self.base / "RootA"
        self.root_a.mkdir()
        self.db_path = self.base / "db" / "search.db"
        self.lance_dir = self.base / "lancedb"
        self.other_db_path = self.base / "db2" / "other.db"

    def tearDown(self):
        self._tmp.cleanup()

    def _spawn_helper(self, code: str) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, "-c", _SUBPROCESS_PREAMBLE + "\n" + code],
            cwd=_REPO_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def test_cross_process_lock_blocks_mutators_survives_kill_and_allows_readonly(self):
        doc_a = self.root_a / "budget_report.txt"
        doc_a.write_text("budget python cross process report", encoding="utf-8")

        # Pre-setup initial DB cleanly via CLI before launching long-lived background process
        rc_setup = cli_main(
            [
                "--db",
                str(self.db_path),
                "--lancedb",
                str(self.lance_dir),
                "--root",
                str(self.home),
                "setup",
                str(self.root_a),
            ],
            encoder=_FakeEncoder(),
        )
        self.assertEqual(rc_setup, 0)
        rc_rec = cli_main(
            [
                "--db",
                str(self.db_path),
                "--lancedb",
                str(self.lance_dir),
                "--root",
                str(self.home),
                "reconcile",
            ],
            encoder=_FakeEncoder(),
        )
        self.assertEqual(rc_rec, 0)

        # Spawn real Process 1 holding ProcessOwnershipLock and running MonitorManager daemon
        proc1_code = f"""
import os, time
from app.monitoring.monitor_manager import MonitorManager
from models.model_loader import model
mgr = MonitorManager(
    db_path={str(self.db_path)!r},
    lance_dir={str(self.lance_dir)!r},
    root_dir={str(self.home)!r},
    encoder=model,
)
mgr.start(reconcile_on_start=True)
mgr.wait_until_idle(timeout=4.0)
print(f"READY {{os.getpid()}}", flush=True)
try:
    while True:
        time.sleep(1.0)
except KeyboardInterrupt:
    pass
finally:
    mgr.close()
"""
        proc1 = self._spawn_helper(proc1_code)
        child_pid = None
        try:
            ready_line = proc1.stdout.readline().strip()
            parts = ready_line.split()
            self.assertTrue(
                len(parts) == 2 and parts[0] == "READY",
                msg=proc1.stderr.read() if not ready_line else ready_line,
            )
            child_pid = int(parts[1])
            self.assertTrue(is_process_lock_held(self.db_path))

            before_conn = sqlite3.connect(self.db_path)
            before_docs = before_conn.execute("SELECT COUNT(*) FROM doc_info").fetchone()[0]
            before_state = before_conn.execute(
                "SELECT key, value FROM monitoring_state ORDER BY key"
            ).fetchall()
            before_conn.close()
            self.assertEqual(before_docs, 1)

            # Equivalent path representation in a SECOND process is also blocked for mutators!
            alt_path = str(self.db_path.parent / "." / "SUB" / ".." / "SEARCH.DB").replace("\\", "/")
            self.assertEqual(
                canonical_db_lock_path(self.db_path),
                canonical_db_lock_path(alt_path),
            )
            for blocked_args in (
                ["reconcile"],
                ["setup", str(self.root_a)],
                ["recover", str(self.root_a)],
                ["run"],
            ):
                proc2 = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        _SUBPROCESS_PREAMBLE
                        + f"""
from app.monitoring.background import main
rc = main([
    "--db", {alt_path!r},
    "--lancedb", {str(self.lance_dir)!r},
    "--root", {str(self.home)!r},
    *{blocked_args!r},
])
raise SystemExit(rc)
""",
                    ],
                    cwd=_REPO_ROOT,
                    capture_output=True,
                    text=True,
                    timeout=25,
                )
                self.assertEqual(proc2.returncode, 3, msg=f"{blocked_args}: {proc2.stderr}")

            # A distinct DB path in Process 2 acquires its own lock concurrently!
            other_lock = ProcessOwnershipLock(self.other_db_path)
            other_lock.acquire()
            other_lock.release()

            # Read-only status & search from another process succeed while Process 1 holds lock!
            status_proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    _SUBPROCESS_PREAMBLE
                    + f"""
from app.monitoring.background import main
raise SystemExit(main([
    "--db", {str(self.db_path)!r},
    "--lancedb", {str(self.lance_dir)!r},
    "--root", {str(self.home)!r},
    "status",
]))
""",
                ],
                cwd=_REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(status_proc.returncode, 0, msg=status_proc.stderr)
            status_payload = json.loads(status_proc.stdout)
            self.assertTrue(status_payload["daemon_running"])
            self.assertTrue(status_payload["search_enabled"])

            search_proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    _SUBPROCESS_PREAMBLE
                    + f"""
from app.monitoring.background import main
raise SystemExit(main([
    "--db", {str(self.db_path)!r},
    "--lancedb", {str(self.lance_dir)!r},
    "--root", {str(self.home)!r},
    "search", "budget",
]))
""",
                ],
                cwd=_REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(search_proc.returncode, 0, msg=search_proc.stderr)
            self.assertIn("budget_report.txt", search_proc.stdout)

            # Verify blocked process did not corrupt or alter SQLite state
            after_conn = sqlite3.connect(self.db_path)
            after_docs = after_conn.execute("SELECT COUNT(*) FROM doc_info").fetchone()[0]
            after_state = after_conn.execute(
                "SELECT key, value FROM monitoring_state ORDER BY key"
            ).fetchall()
            after_conn.close()
            self.assertEqual(after_docs, before_docs)
            self.assertEqual(after_state, before_state)

            # Crash-kill Process 1 abruptly via OS termination (TerminateProcess): lock releases automatically!
            if os.name == "nt" and child_pid is not None:
                kernel32 = ctypes.windll.kernel32
                handle = kernel32.OpenProcess(0x0001 | 0x00100000, False, child_pid)
                self.assertTrue(handle)
                try:
                    self.assertTrue(kernel32.TerminateProcess(handle, 1))
                    kernel32.WaitForSingleObject(handle, 5000)
                finally:
                    kernel32.CloseHandle(handle)
            proc1.kill()
            proc1.wait(timeout=10)
            self.assertFalse(is_process_lock_held(self.db_path))

            # New Process can immediately take ownership cleanly via ProcessOwnershipLock / MonitorManager
            mgr_after = MonitorManager(
                db_path=self.db_path,
                lance_dir=self.lance_dir,
                root_dir=self.home,
                encoder=_FakeEncoder(),
            )
            try:
                self.assertEqual(mgr_after.status()["recovery_state"], RECOVERY_ACTIVE)
            finally:
                mgr_after.close()
        finally:
            if proc1.poll() is None:
                proc1.kill()
                proc1.wait(timeout=5)
            if proc1.stdout:
                proc1.stdout.close()
            if proc1.stderr:
                proc1.stderr.close()

    def test_in_process_same_path_second_manager_rejected(self):
        mgr1 = MonitorManager(
            db_path=self.db_path,
            lance_dir=self.lance_dir,
            root_dir=self.home,
            encoder=_FakeEncoder(),
        )
        try:
            with self.assertRaises(ProcessLockError):
                MonitorManager(
                    db_path=self.db_path,
                    lance_dir=self.lance_dir,
                    root_dir=self.home,
                    encoder=_FakeEncoder(),
                )
        finally:
            mgr1.close()
        self.assertFalse(is_process_lock_held(self.db_path))


if __name__ == "__main__":
    unittest.main()
