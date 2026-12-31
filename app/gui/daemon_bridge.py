from __future__ import annotations

import logging
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time

from PySide6.QtCore import QObject, Signal

from app.config import INDEX_ROOT_DIR, LANCEDB_DIR, PROJECT_ROOT, SEARCH_DB_PATH
from app.monitoring.control_pipe import (
    ControlPipeClient,
    DaemonDisconnectedError,
    DaemonProcessMonitor,
    control_pipe_name,
)

logger = logging.getLogger(__name__)

_CREATE_NO_WINDOW = 0x08000000
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200


def _resolve_daemon_python(project_root: Path = PROJECT_ROOT) -> Path:
    venv_dir = Path(project_root) / ".venv" / "Scripts"
    for name in ("pythonw.exe", "python.exe"):
        cand = venv_dir / name
        if cand.exists():
            return cand
    return Path(sys.executable)


def spawn_detached_daemon(
    *,
    db_path: Path = SEARCH_DB_PATH,
    lance_dir: Path = LANCEDB_DIR,
    root_dir: Path = INDEX_ROOT_DIR,
) -> subprocess.Popen:
    """Spawn the headless Big-one daemon process detached with no console window."""
    py_exe = _resolve_daemon_python()
    cmd = [str(py_exe), "-m", "app.monitoring"]
    if Path(db_path).resolve(strict=False) != SEARCH_DB_PATH.resolve(strict=False):
        cmd.extend(["--db", str(db_path)])
    if Path(lance_dir).resolve(strict=False) != LANCEDB_DIR.resolve(strict=False):
        cmd.extend(["--lancedb", str(lance_dir)])
    if Path(root_dir).resolve(strict=False) != INDEX_ROOT_DIR.resolve(strict=False):
        cmd.extend(["--root", str(root_dir)])
    cmd.append("run")

    flags = 0
    if os.name == "nt":
        flags = _CREATE_NO_WINDOW | _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP

    return subprocess.Popen(
        cmd,
        cwd=str(PROJECT_ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
    )


class DaemonBridge(QObject):
    """Qt signal bridge over two lightweight Named Pipe channels to the daemon.

    Channel 1 (``_status_client``) handles fast read-only polls (``status``,
    ``root_show``, ``failed_list``, ``journal_history``).
    Channel 2 (``_action_client``) handles ``search`` and mutating RPCs so slow
    queries or recovery operations never freeze status updates.

    Zero ML or DB libraries are imported here.
    """

    connected = Signal(dict)
    connection_failed = Signal(str)
    status_updated = Signal(dict)
    search_completed = Signal(int, str, bool, dict)
    action_completed = Signal(str, bool, dict)
    daemon_exited = Signal(str)
    startup_progress = Signal(str)

    def __init__(
        self,
        *,
        db_path: Path | None = None,
        lance_dir: Path | None = None,
        root_dir: Path | None = None,
        auto_start: bool = True,
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self.db_path = Path(db_path) if db_path is not None else SEARCH_DB_PATH
        self.lance_dir = Path(lance_dir) if lance_dir is not None else LANCEDB_DIR
        self.root_dir = Path(root_dir) if root_dir is not None else INDEX_ROOT_DIR
        self.pipe_name = control_pipe_name(self.db_path)
        self.auto_start = bool(auto_start)

        self._status_client = ControlPipeClient(self.pipe_name)
        self._action_client = ControlPipeClient(self.pipe_name)
        self._pid_monitor: DaemonProcessMonitor | None = None
        self._daemon_pid: int | None = None

        self._stop_event = threading.Event()
        self._exit_lock = threading.Lock()
        self._exit_emitted = False
        self._explicit_shutdown = False
        self._detached = False

        self._search_seq = 0
        self._search_lock = threading.Lock()

        self._status_jobs: queue.Queue[tuple[str, dict] | None] = queue.Queue()
        self._action_jobs: queue.Queue[tuple[str, dict] | None] = queue.Queue()
        self._status_thread: threading.Thread | None = None
        self._action_thread: threading.Thread | None = None
        self._connect_thread: threading.Thread | None = None

    @property
    def daemon_pid(self) -> int | None:
        return self._daemon_pid

    def start(self, *, auto_start: bool | None = None) -> None:
        if auto_start is not None:
            self.auto_start = bool(auto_start)
        self._stop_event.clear()
        self._detached = False
        self._connect_thread = threading.Thread(
            target=self._connect_worker,
            name="BigOneGuiConnect",
            daemon=True,
        )
        self._connect_thread.start()

    def _connect_worker(self) -> None:
        try:
            self.startup_progress.emit("Connecting to Big-one background engine…")
            try:
                self._status_client.connect(timeout=0.35)
                self._action_client.connect(timeout=1.5)
            except DaemonDisconnectedError:
                if not self.auto_start:
                    self.connection_failed.emit(
                        "Big-one background engine is not running."
                    )
                    return
                self.startup_progress.emit("Starting Big-one background engine…")
                spawn_detached_daemon(
                    db_path=self.db_path,
                    lance_dir=self.lance_dir,
                    root_dir=self.root_dir,
                )
                self._status_client.connect(timeout=30.0)
                self._action_client.connect(timeout=5.0)

            hello = self._status_client.request("hello")
            if not hello.get("ok"):
                self.connection_failed.emit(
                    str(hello.get("message") or "Daemon handshake failed.")
                )
                return

            pid = int(hello.get("daemon_pid") or 0)
            self._daemon_pid = pid if pid > 0 else None
            if pid > 0:
                self._pid_monitor = DaemonProcessMonitor(
                    pid,
                    lambda: self._emit_daemon_exit("process_terminated"),
                )
                self._pid_monitor.start()

            self._status_thread = threading.Thread(
                target=self._run_loop,
                args=(self._status_client, self._status_jobs, True),
                name="BigOneGuiStatusPipe",
                daemon=True,
            )
            self._action_thread = threading.Thread(
                target=self._run_loop,
                args=(self._action_client, self._action_jobs, False),
                name="BigOneGuiActionPipe",
                daemon=True,
            )
            self._status_thread.start()
            self._action_thread.start()
            self.connected.emit(hello)
            self.request_status()
        except Exception as exc:
            if not self._stop_event.is_set():
                self.connection_failed.emit(str(exc))

    def _emit_daemon_exit(self, reason: str) -> None:
        with self._exit_lock:
            if self._exit_emitted or self._detached or self._stop_event.is_set():
                return
            self._exit_emitted = True
            final_reason = "explicit_shutdown" if self._explicit_shutdown else reason
        self.daemon_exited.emit(final_reason)

    def _run_loop(
        self,
        client: ControlPipeClient,
        job_queue: queue.Queue,
        is_status_lane: bool,
    ) -> None:
        while not self._stop_event.is_set():
            try:
                job = job_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if job is None:
                return
            op, params = job
            if op == "search":
                seq = int(params.pop("_seq", 0))
                query = str(params.get("query") or "")
                with self._search_lock:
                    if seq < self._search_seq:
                        continue
                try:
                    resp = client.request("search", **params)
                except DaemonDisconnectedError:
                    self._emit_daemon_exit("pipe_disconnected")
                    return
                except Exception as exc:
                    resp = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
                self.search_completed.emit(seq, query, bool(resp.get("ok")), resp)
                continue

            try:
                resp = client.request(op, **params)
            except DaemonDisconnectedError:
                if self._explicit_shutdown and op == "shutdown":
                    self._emit_daemon_exit("explicit_shutdown")
                else:
                    self._emit_daemon_exit("pipe_disconnected")
                return
            except Exception as exc:
                resp = {"ok": False, "error": type(exc).__name__, "message": str(exc)}

            if is_status_lane and op == "status":
                if resp.get("ok"):
                    self.status_updated.emit(resp)
            else:
                self.action_completed.emit(op, bool(resp.get("ok")), resp)

    def request_status(self) -> None:
        if not self._stop_event.is_set() and self._status_client.is_connected():
            self._status_jobs.put(("status", {}))

    def request_search(self, query: str, limit: int) -> int:
        with self._search_lock:
            self._search_seq += 1
            seq = self._search_seq
        if not self._stop_event.is_set() and self._action_client.is_connected():
            self._action_jobs.put(("search", {"_seq": seq, "query": query, "limit": int(limit)}))
        return seq

    def call_action(self, op: str, **params) -> None:
        if self._stop_event.is_set():
            return
        if op in ("root_show", "failed_list", "journal_history"):
            if self._status_client.is_connected():
                self._status_jobs.put((op, params))
            return
        if self._action_client.is_connected():
            self._action_jobs.put((op, params))

    def request_daemon_shutdown(self) -> None:
        """Explicitly stop the daemon process (used only by 'Stop Engine & Quit')."""
        with self._exit_lock:
            self._explicit_shutdown = True
        if self._action_client.is_connected():
            self._action_jobs.put(("shutdown", {}))
        else:
            self._emit_daemon_exit("explicit_shutdown")

    def detach(self) -> None:
        """Close GUI pipe handles without stopping the background daemon."""
        with self._exit_lock:
            self._detached = True
        self._stop_event.set()
        if self._pid_monitor is not None:
            self._pid_monitor.stop()
            self._pid_monitor = None
        self._status_jobs.put(None)
        self._action_jobs.put(None)
        self._status_client.close()
        self._action_client.close()

