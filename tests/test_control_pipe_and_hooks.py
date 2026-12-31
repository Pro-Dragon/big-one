from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

from app.config import EMBEDDING_BATCH_SIZE, EMBEDDING_DIM
from app.monitoring.background import run_background_monitor
from app.monitoring.control_pipe import (
    ControlPipeClient,
    ControlPipeServer,
    DaemonDisconnectedError,
    DaemonProcessMonitor,
    MAX_REQUEST_BYTES,
    PROTOCOL_VERSION,
    control_pipe_name,
)
from app.monitoring.monitor_manager import MonitorManager
from app.search_methods.semantic_search import SemanticSearch
import open_files


class _ConstantEncoder:
    def encode(self, text, batch_size=8, show_progress_bar=False):
        if isinstance(text, str):
            vec = np.zeros((EMBEDDING_DIM,), dtype=np.float32)
            vec[0] = 1.0
            return vec
        arr = np.zeros((len(text), EMBEDDING_DIM), dtype=np.float32)
        arr[:, 0] = 1.0
        return arr


class _InterleavingEncoder:
    """Tracks max concurrency and signals after batch 1 so a search can interleave."""

    def __init__(self, first_batch_done: threading.Event, allow_batch2: threading.Event):
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.call_order: list[str] = []
        self._batch_calls = 0
        self.first_batch_done = first_batch_done
        self.allow_batch2 = allow_batch2

    def encode(self, text, batch_size=8, show_progress_bar=False):
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            is_query = isinstance(text, str)
            if is_query:
                self.call_order.append("query")
            else:
                self._batch_calls += 1
                self.call_order.append(f"batch-{self._batch_calls}")
                batch_idx = self._batch_calls
        try:
            if is_query:
                return np.ones((EMBEDDING_DIM,), dtype=np.float32)
            if batch_idx == 1:
                self.first_batch_done.set()
            return np.ones((len(text), EMBEDDING_DIM), dtype=np.float32)
        finally:
            with self._lock:
                self.active -= 1
            if not is_query and batch_idx == 1:
                # Release lock BEFORE waiting so a concurrent query can slip between batches.
                self.allow_batch2.wait(timeout=3.0)


def _unique_pipe(label: str) -> str:
    return rf"\\.\pipe\BigOneTest-{os.getpid()}-{label}-{int(time.time() * 1000)}"


class TestControlPipeAndHooks(unittest.TestCase):
    def test_control_pipe_zero_ml_db_imports(self):
        code = (
            "import sys, app.monitoring.control_pipe; "
            "bad = [m for m in ('torch','sentence_transformers','lancedb','sqlite3','app.core.index_manager') if m in sys.modules]; "
            "assert not bad, bad; print('OK')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("OK", proc.stdout)

    def test_model_loader_sets_offline_env_defaults(self):
        src = Path("models/model_loader.py").read_text(encoding="utf-8")
        self.assertIn('os.environ.setdefault("HF_HUB_OFFLINE", "1")', src)
        self.assertIn('os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")', src)
        self.assertLess(
            src.index("HF_HUB_OFFLINE"),
            src.index("from sentence_transformers import SentenceTransformer"),
        )

    def test_semantic_encode_lock_interleaves_per_mini_batch(self):
        first_done = threading.Event()
        allow_batch2 = threading.Event()
        enc = _InterleavingEncoder(first_done, allow_batch2)
        with tempfile.TemporaryDirectory() as tmp:
            sem = SemanticSearch(db_path=Path(tmp) / "lance", encoder=enc)
            self.assertTrue(sem.is_model_loaded)
            self.assertFalse(sem.is_model_loading)

            chunks = [f"chunk {i}" for i in range(EMBEDDING_BATCH_SIZE * 2 + 1)]
            errors: list[BaseException] = []

            def _index():
                try:
                    sem.generate_embedding(chunks)
                except BaseException as exc:
                    errors.append(exc)

            t = threading.Thread(target=_index)
            t.start()
            self.assertTrue(first_done.wait(timeout=3.0))

            # Query should slip in while indexing thread pauses between batch-1 and batch-2.
            q_vec = sem.generate_embedding("quick query")
            self.assertEqual(q_vec.shape, (EMBEDDING_DIM,))
            allow_batch2.set()
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(enc.max_active, 1)
            self.assertEqual(enc.call_order[0], "batch-1")
            self.assertIn("query", enc.call_order[1:-1])

    def test_reveal_in_explorer_uses_select_flag(self):
        with patch.object(open_files.subprocess, "Popen") as mock_popen:
            open_files.reveal_in_explorer(r"C:\My Docs\sample file.txt")
            mock_popen.assert_called_once()
            cmd = mock_popen.call_args[0][0]
            self.assertEqual(cmd, r'explorer.exe /select,"C:\My Docs\sample file.txt"')

    def test_pipe_protocol_concurrency_errors_and_clean_stop(self):
        search_entered = threading.Event()
        release_search = threading.Event()

        def handler(req: dict) -> dict:
            op = req.get("op")
            if op == "ping":
                return {"ok": True, "protocol_version": PROTOCOL_VERSION, "daemon_pid": os.getpid()}
            if op == "slow_search":
                search_entered.set()
                release_search.wait(timeout=3.0)
                return {"ok": True, "results": [{"title": "done"}]}
            if op == "status":
                return {"ok": True, "state": "ACTIVE"}
            return {"ok": False, "error": "unknown_op"}

        pipe = _unique_pipe("proto")
        server = ControlPipeServer(pipe, handler, max_clients=6)
        server.start()
        c_slow = ControlPipeClient(pipe)
        c_fast = ControlPipeClient(pipe)
        c_idle = ControlPipeClient(pipe)
        try:
            c_slow.connect(timeout=2.0)
            c_fast.connect(timeout=2.0)
            c_idle.connect(timeout=2.0)

            slow_resp: list[dict] = []
            t_slow = threading.Thread(
                target=lambda: slow_resp.append(c_slow.request("slow_search"))
            )
            t_slow.start()
            self.assertTrue(search_entered.wait(timeout=2.0))

            # Fast status responds immediately on second client while slow_search is blocked.
            t0 = time.monotonic()
            resp_status = c_fast.request("status")
            elapsed = time.monotonic() - t0
            self.assertTrue(resp_status["ok"])
            self.assertLess(elapsed, 1.0)

            release_search.set()
            t_slow.join(timeout=3.0)
            self.assertEqual(slow_resp[0]["results"][0]["title"], "done")

            # Malformed JSON returns invalid_json cleanly.
            import win32file
            raw_bad = win32file.CreateFile(
                pipe,
                win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                0,
                None,
                win32file.OPEN_EXISTING,
                0,
                None,
            )
            try:
                win32file.WriteFile(raw_bad, b"{not json\n")
                _hr, data = win32file.ReadFile(raw_bad, 4096)
                parsed = json.loads(data.decode("utf-8").strip())
                self.assertFalse(parsed["ok"])
                self.assertEqual(parsed["error"], "invalid_json")
            finally:
                win32file.CloseHandle(raw_bad)

            # Oversized (> 1 MB) request returns request_too_large cleanly.
            raw_big = win32file.CreateFile(
                pipe,
                win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                0,
                None,
                win32file.OPEN_EXISTING,
                0,
                None,
            )
            try:
                payload = b'{"op":"ping","pad":"' + (b"a" * (MAX_REQUEST_BYTES + 128)) + b'"}\n'
                view = memoryview(payload)
                off = 0
                while off < len(payload):
                    try:
                        _hr, n = win32file.WriteFile(raw_big, view[off : off + 65536])
                        off += int(n)
                    except Exception:
                        break
                _hr, data = win32file.ReadFile(raw_big, 4096)
                parsed = json.loads(data.decode("utf-8").strip())
                self.assertFalse(parsed["ok"])
                self.assertEqual(parsed["error"], "request_too_large")
            finally:
                win32file.CloseHandle(raw_big)

            # Idle connected client (c_idle) must NOT block server.stop()!
            t_stop = time.monotonic()
            server.stop(timeout=2.0)
            self.assertLess(time.monotonic() - t_stop, 2.0)

            with self.assertRaises(DaemonDisconnectedError):
                c_idle.request("ping")
        finally:
            release_search.set()
            c_slow.close()
            c_fast.close()
            c_idle.close()
            server.stop(timeout=1.0)

    def test_daemon_process_monitor_detects_terminated_child(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
        )
        exited = threading.Event()
        mon = DaemonProcessMonitor(proc.pid, exited.set)
        try:
            self.assertTrue(mon.start())
            self.assertFalse(exited.wait(timeout=0.1))
            proc.terminate()
            proc.wait(timeout=3.0)
            self.assertTrue(exited.wait(timeout=2.0))
        finally:
            mon.stop()
            if proc.poll() is None:
                proc.kill()

    def test_daemon_rpc_end_to_end_setup_search_recovery_and_shutdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root_dir = base / "parent"
            docs_dir = root_dir / "docs"
            docs_dir.mkdir(parents=True)
            (docs_dir / "alpha.txt").write_text("Big-one local offline search document alpha", encoding="utf-8")
            db_path = base / "search.db"
            lance_dir = base / "lancedb"
            pipe = control_pipe_name(db_path)

            stop_evt = threading.Event()
            rc_holder: list[int] = []

            def _run():
                rc_holder.append(
                    run_background_monitor(
                        db_path=db_path,
                        lance_dir=lance_dir,
                        root_dir=root_dir,
                        encoder=_ConstantEncoder(),
                        stop_event=stop_evt,
                        enable_pipe=True,
                        pipe_name=pipe,
                    )
                )

            t = threading.Thread(target=_run, daemon=True)
            t.start()

            client = ControlPipeClient(pipe)
            try:
                client.connect(timeout=5.0)
                hello = client.request("hello")
                self.assertTrue(hello["ok"])
                self.assertEqual(hello["protocol_version"], PROTOCOL_VERSION)
                self.assertEqual(hello["daemon_pid"], os.getpid())

                # Wait briefly for startup_complete on UNCONFIGURED DB.
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    st = client.request("status")
                    if st.get("ready"):
                        break
                    time.sleep(0.05)
                self.assertTrue(st["ready"])
                for key in (
                    "daemon_pid",
                    "live_dispatch_held",
                    "current_file",
                    "exhausted_count",
                    "active_journal_ops",
                    "model_loaded",
                    "model_loading",
                    "last_reconcile_report",
                ):
                    self.assertIn(key, st)

                # Non-blocking warmup RPC succeeds without blocking or duplicating loads.
                w_res = client.request("warmup")
                self.assertTrue(w_res["ok"], msg=w_res)
                self.assertTrue(w_res["model_loaded"] or w_res["model_loading"])

                # Configure root over RPC.
                setup_res = client.request("setup", path=str(docs_dir))
                self.assertTrue(setup_res["ok"], msg=setup_res)
                self.assertTrue(setup_res["valid"])

                # Wait for indexing to finish.
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    st = client.request("status")
                    if st.get("indexed_documents", 0) >= 1 and not st.get("live_dispatch_held"):
                        break
                    time.sleep(0.05)
                self.assertEqual(st["indexed_documents"], 1)
                self.assertIsNotNone(st["last_reconcile_report"])

                # Search over RPC succeeds.
                s_res = client.request("search", query="alpha", limit=5)
                self.assertTrue(s_res["ok"], msg=s_res)
                self.assertGreaterEqual(len(s_res["results"]), 1)

                # Journal history & retry_failed RPCs respond cleanly.
                j_res = client.request("journal_history", limit=10)
                self.assertTrue(j_res["ok"])
                self.assertGreaterEqual(len(j_res["entries"]), 1)

                rf_res = client.request("retry_failed")
                self.assertTrue(rf_res["ok"])
                self.assertEqual(rf_res["retried"], 0)

                # Initiate recovery disables search and pipe serializes SearchUnavailableError.
                ir_res = client.request("initiate_recovery", reason="unit_test")
                self.assertTrue(ir_res["ok"])
                self.assertEqual(ir_res["recovery_state"], "RECOVERY_REQUIRED")

                blocked = client.request("search", query="alpha", limit=5)
                self.assertFalse(blocked["ok"])
                self.assertEqual(blocked["recovery_state"], "RECOVERY_REQUIRED")
                self.assertTrue(blocked.get("message"))

                # Graceful shutdown RPC stops daemon cleanly.
                sd_res = client.request("shutdown")
                self.assertTrue(sd_res["ok"])
                self.assertTrue(sd_res["stopping"])
            finally:
                client.close()
                stop_evt.set()
                t.join(timeout=8.0)

            self.assertFalse(t.is_alive())
            self.assertEqual(rc_holder, [0])

    def test_monitor_manager_hooks_direct(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root_dir = base / "root"
            docs_dir = root_dir / "docs"
            docs_dir.mkdir(parents=True)
            (docs_dir / "note.txt").write_text("hello hooks", encoding="utf-8")

            mgr = MonitorManager(
                db_path=base / "search.db",
                lance_dir=base / "lance",
                root_dir=root_dir,
                encoder=_ConstantEncoder(),
            )
            try:
                self.assertTrue(mgr.configure_initial_root(docs_dir).valid)
                mgr.start(reconcile_on_start=True)
                self.assertTrue(mgr.wait_until_idle(timeout=10.0))
                self.assertIsNone(mgr.worker.current_file)
                self.assertIsNotNone(mgr.reconciler.get_last_report())
                self.assertEqual(mgr.retry_failed(), 0)
                self.assertIsInstance(mgr.get_journal_history(limit=20), list)
                st = mgr.status()
                self.assertEqual(st["daemon_pid"], os.getpid())
                self.assertTrue(st["model_loaded"])
                self.assertFalse(st["model_loading"])
                self.assertEqual(st["active_journal_ops"], 0)
            finally:
                mgr.close()


if __name__ == "__main__":
    unittest.main()
