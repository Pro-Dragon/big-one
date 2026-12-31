from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Callable

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 1 * 1024 * 1024  # 1 MiB
_READ_CHUNK_SIZE = 65536
_PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
_SYNCHRONIZE = 0x00100000
_INFINITE = 0xFFFFFFFF

if os.name == "nt":
    import ntsecuritycon
    import pywintypes
    import win32api
    import win32file
    import win32pipe
    import win32security
else:  # pragma: no cover
    ntsecuritycon = None  # type: ignore[assignment]
    pywintypes = None  # type: ignore[assignment]
    win32api = None  # type: ignore[assignment]
    win32file = None  # type: ignore[assignment]
    win32pipe = None  # type: ignore[assignment]
    win32security = None  # type: ignore[assignment]


class DaemonDisconnectedError(ConnectionError):
    """Raised when the Big-one daemon pipe cannot be reached or broke."""


class PipeProtocolError(ValueError):
    """Raised on invalid or oversized pipe requests/responses."""


def control_pipe_name(db_path: str | Path) -> str:
    """Return a stable local Windows Named Pipe path bound to ``db_path``."""
    raw = Path(os.path.normpath(os.path.abspath(str(db_path))))
    try:
        resolved = raw.resolve(strict=False)
    except OSError:
        resolved = raw
    canonical = os.path.normcase(os.path.normpath(str(resolved)))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return rf"\\.\pipe\BigOneControl-{digest}"


def _build_current_user_security_attributes():
    """Create a SECURITY_ATTRIBUTES granting pipe access strictly to the current user SID."""
    if os.name != "nt":
        return None
    proc_token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(),
        win32security.TOKEN_QUERY,
    )
    try:
        user_sid = win32security.GetTokenInformation(
            proc_token,
            win32security.TokenUser,
        )[0]
    finally:
        win32api.CloseHandle(proc_token)

    dacl = win32security.ACL()
    dacl.AddAccessAllowedAce(
        win32security.ACL_REVISION,
        ntsecuritycon.FILE_ALL_ACCESS,
        user_sid,
    )
    sd = win32security.SECURITY_DESCRIPTOR()
    sd.SetSecurityDescriptorDacl(1, dacl, 0)
    sa = pywintypes.SECURITY_ATTRIBUTES()
    sa.SECURITY_DESCRIPTOR = sd
    sa.bInheritHandle = False
    return sa


def _cancel_pipe_io(handle_int: int) -> None:
    """Cancel pending synchronous Win32 I/O on a pipe handle without closing it."""
    if os.name != "nt" or not handle_int:
        return
    try:
        fn = ctypes.windll.kernel32.CancelIoEx
        fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        fn.restype = ctypes.c_int
        fn(ctypes.c_void_p(int(handle_int)), None)
    except Exception:
        pass


def _read_json_line(handle, buf: bytearray, *, max_bytes: int = MAX_REQUEST_BYTES) -> dict | None:
    """Read one UTF-8 JSON line from a Windows pipe handle, or ``None`` on EOF."""
    while True:
        nl = buf.find(b"\n")
        if nl >= 0:
            raw_line = bytes(buf[:nl])
            del buf[: nl + 1]
            if len(raw_line) > max_bytes:
                raise PipeProtocolError("request_too_large")
            text = raw_line.decode("utf-8").strip()
            if not text:
                continue
            payload = json.loads(text)
            if not isinstance(payload, dict):
                raise PipeProtocolError("expected_json_object")
            return payload

        if len(buf) > max_bytes:
            raise PipeProtocolError("request_too_large")

        try:
            _hr, chunk = win32file.ReadFile(handle, _READ_CHUNK_SIZE)
        except pywintypes.error as exc:
            # ERROR_BROKEN_PIPE (109), ERROR_NO_DATA (232),
            # ERROR_PIPE_NOT_CONNECTED (233), ERROR_OPERATION_ABORTED (995)
            if exc.winerror in (109, 232, 233, 995):
                return None
            raise

        if not chunk:
            return None
        buf.extend(chunk)
        if len(buf) > max_bytes and b"\n" not in buf:
            raise PipeProtocolError("request_too_large")


def _write_json_line(handle, payload: dict) -> None:
    data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    view = memoryview(data)
    written = 0
    while written < len(data):
        _hr, n = win32file.WriteFile(handle, view[written:])
        written += int(n)


class ControlPipeServer:
    """Local, current-user-ACL Windows Named Pipe JSON-lines RPC server.

    Runs inside the Big-one daemon process so thin GUI clients can issue
    ``search``, ``status``, ``setup``, ``recover_root``, ``reconcile``, and
    related calls without importing ML/DB libraries or duplicating the model.
    """

    def __init__(
        self,
        pipe_name: str,
        handler: Callable[[dict], dict],
        *,
        max_clients: int = 8,
    ):
        if os.name != "nt":
            raise RuntimeError("ControlPipeServer requires Windows Named Pipes.")
        self.pipe_name = pipe_name
        self._handler = handler
        self._client_sem = threading.BoundedSemaphore(max(1, int(max_clients)))
        self._stop_event = threading.Event()
        self._accept_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._client_threads: set[threading.Thread] = set()
        self._active_handles: set[int] = set()
        self._running = False
        self._security_attrs = _build_current_user_security_attributes()

    def _create_pipe_instance(self):
        pipe_mode = (
            win32pipe.PIPE_TYPE_BYTE
            | win32pipe.PIPE_READMODE_BYTE
            | win32pipe.PIPE_WAIT
            | getattr(win32pipe, "PIPE_REJECT_REMOTE_CLIENTS", _PIPE_REJECT_REMOTE_CLIENTS)
        )
        return win32pipe.CreateNamedPipe(
            self.pipe_name,
            win32pipe.PIPE_ACCESS_DUPLEX,
            pipe_mode,
            win32pipe.PIPE_UNLIMITED_INSTANCES,
            _READ_CHUNK_SIZE,
            _READ_CHUNK_SIZE,
            0,
            self._security_attrs,
        )

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._stop_event.clear()
            self._running = True
            self._accept_thread = threading.Thread(
                target=self._accept_loop,
                name="BigOnePipeAccept",
                daemon=True,
            )
            self._accept_thread.start()
        logger.info("ControlPipeServer listening on %s", self.pipe_name)

    def stop(self, timeout: float = 3.0) -> None:
        with self._lock:
            if not self._running:
                return
            self._running = False
            self._stop_event.set()
            accept_thread = self._accept_thread
            self._accept_thread = None
            # Cancel pending synchronous ReadFile calls under lock so handles
            # cannot be closed/reused concurrently by _serve_client's finally block.
            for h in list(self._active_handles):
                _cancel_pipe_io(h)

        # Unblock ConnectNamedPipe by briefly connecting and closing a dummy handle.
        deadline_dummy = time.monotonic() + min(0.5, max(0.05, timeout))
        while time.monotonic() < deadline_dummy:
            try:
                dummy = win32file.CreateFile(
                    self.pipe_name,
                    win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                    0,
                    None,
                    win32file.OPEN_EXISTING,
                    0,
                    None,
                )
                win32file.CloseHandle(dummy)
                break
            except pywintypes.error as exc:
                if exc.winerror == 231:  # ERROR_PIPE_BUSY
                    time.sleep(0.01)
                    continue
                break
            except Exception:
                break

        if accept_thread is not None and accept_thread is not threading.current_thread():
            accept_thread.join(timeout=timeout)

        with self._lock:
            clients = list(self._client_threads)
            for h in list(self._active_handles):
                _cancel_pipe_io(h)
        deadline = time.monotonic() + max(0.0, timeout)
        for t in clients:
            rem = max(0.0, deadline - time.monotonic())
            if t is not threading.current_thread() and rem > 0:
                t.join(timeout=rem)
        logger.info("ControlPipeServer stopped.")

    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                handle = self._create_pipe_instance()
            except pywintypes.error as exc:
                if self._stop_event.is_set():
                    return
                logger.warning("Failed creating named pipe %s: %s", self.pipe_name, exc)
                time.sleep(0.1)
                continue

            if self._stop_event.is_set():
                try:
                    win32file.CloseHandle(handle)
                except Exception:
                    pass
                return

            try:
                win32pipe.ConnectNamedPipe(handle, None)
            except pywintypes.error as exc:
                # ERROR_PIPE_CONNECTED (535) means client connected before ConnectNamedPipe.
                if exc.winerror != 535:
                    try:
                        win32file.CloseHandle(handle)
                    except Exception:
                        pass
                    continue

            if self._stop_event.is_set():
                try:
                    win32file.CloseHandle(handle)
                except Exception:
                    pass
                return

            if not self._client_sem.acquire(blocking=False):
                try:
                    _write_json_line(
                        handle,
                        {"ok": False, "error": "server_busy", "message": "Too many pipe clients."},
                    )
                except Exception:
                    pass
                try:
                    win32file.CloseHandle(handle)
                except Exception:
                    pass
                continue

            t = threading.Thread(
                target=self._serve_client,
                args=(handle,),
                name="BigOnePipeClient",
                daemon=True,
            )
            with self._lock:
                self._client_threads.add(t)
                self._active_handles.add(int(handle))
            t.start()

    def _serve_client(self, handle) -> None:
        buf = bytearray()
        try:
            while not self._stop_event.is_set():
                try:
                    req = _read_json_line(handle, buf)
                except PipeProtocolError as exc:
                    _write_json_line(
                        handle,
                        {"ok": False, "error": str(exc), "message": str(exc)},
                    )
                    return
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    _write_json_line(
                        handle,
                        {"ok": False, "error": "invalid_json", "message": str(exc)},
                    )
                    return

                if req is None:
                    return

                req_id = req.get("id")
                try:
                    resp = self._handler(req)
                    if not isinstance(resp, dict):
                        resp = {"ok": False, "error": "internal_error", "message": "Invalid handler response."}
                except Exception as exc:
                    logger.exception("Pipe RPC error for op=%s", req.get("op"))
                    resp = {
                        "ok": False,
                        "error": type(exc).__name__,
                        "message": str(exc),
                    }
                if req_id is not None and "id" not in resp:
                    resp["id"] = req_id

                try:
                    _write_json_line(handle, resp)
                except pywintypes.error:
                    return
                except (TypeError, ValueError) as exc:
                    logger.exception("Pipe RPC serialization error for op=%s", req.get("op"))
                    fallback = {
                        "ok": False,
                        "error": "serialization_error",
                        "message": str(exc),
                    }
                    if req_id is not None:
                        fallback["id"] = req_id
                    try:
                        _write_json_line(handle, fallback)
                    except pywintypes.error:
                        return
        except pywintypes.error:
            return
        finally:
            with self._lock:
                self._active_handles.discard(int(handle))
                self._client_threads.discard(threading.current_thread())
            # Close the single-use pipe instance without DisconnectNamedPipe so
            # unread terminal JSON error responses (invalid_json, request_too_large,
            # server_busy) remain readable by the client before EOF.
            try:
                win32file.CloseHandle(handle)
            except Exception:
                pass
            self._client_sem.release()


class ControlPipeClient:
    """Thread-safe lightweight JSON-lines client for Big-one's daemon pipe.

    Imports zero ML or database modules so the thin GUI process stays lightweight.
    """

    def __init__(self, pipe_name: str):
        if os.name != "nt":
            raise RuntimeError("ControlPipeClient requires Windows Named Pipes.")
        self.pipe_name = pipe_name
        self._handle = None
        self._buf = bytearray()
        self._io_lock = threading.Lock()
        self._req_id = 0

    def connect(self, *, timeout: float = 0.0) -> None:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            try:
                handle = win32file.CreateFile(
                    self.pipe_name,
                    win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                    0,
                    None,
                    win32file.OPEN_EXISTING,
                    0,
                    None,
                )
                with self._io_lock:
                    self._handle = handle
                    self._buf.clear()
                return
            except pywintypes.error as exc:
                # ERROR_FILE_NOT_FOUND (2), ERROR_PIPE_BUSY (231)
                if exc.winerror == 231:
                    try:
                        win32pipe.WaitNamedPipe(self.pipe_name, 250)
                    except pywintypes.error:
                        pass
                if time.monotonic() >= deadline:
                    raise DaemonDisconnectedError(
                        f"Could not connect to Big-one daemon pipe '{self.pipe_name}'."
                    ) from exc
                time.sleep(0.05)

    def is_connected(self) -> bool:
        with self._io_lock:
            return self._handle is not None

    def close(self) -> None:
        with self._io_lock:
            handle = self._handle
            self._handle = None
            self._buf.clear()
        if handle is not None:
            try:
                win32file.CloseHandle(handle)
            except Exception:
                pass

    def request(self, op: str, **params) -> dict:
        with self._io_lock:
            handle = self._handle
            if handle is None:
                raise DaemonDisconnectedError("Not connected to Big-one daemon.")
            self._req_id += 1
            req_id = self._req_id
            payload = {"id": req_id, "op": op, **params}
            try:
                _write_json_line(handle, payload)
                resp = _read_json_line(handle, self._buf)
            except pywintypes.error as exc:
                self._handle = None
                try:
                    win32file.CloseHandle(handle)
                except Exception:
                    pass
                raise DaemonDisconnectedError("Lost connection to Big-one daemon.") from exc
            if resp is None:
                self._handle = None
                try:
                    win32file.CloseHandle(handle)
                except Exception:
                    pass
                raise DaemonDisconnectedError("Big-one daemon closed the connection.")
            return resp


class DaemonProcessMonitor:
    """Zero-CPU OS-kernel watcher firing ``on_exit`` the instant ``daemon_pid`` terminates."""

    def __init__(self, daemon_pid: int, on_exit: Callable[[], None]):
        self.daemon_pid = int(daemon_pid)
        self._on_exit = on_exit
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc_handle = None

    def start(self) -> bool:
        if os.name != "nt" or self.daemon_pid <= 0:
            return False
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(_SYNCHRONIZE, False, self.daemon_pid)
        if not handle:
            return False
        self._proc_handle = handle
        self._thread = threading.Thread(
            target=self._watch,
            args=(handle,),
            name="BigOneDaemonPidWatcher",
            daemon=True,
        )
        self._thread.start()
        return True

    def _watch(self, handle) -> None:
        kernel32 = ctypes.windll.kernel32
        try:
            res = kernel32.WaitForSingleObject(handle, _INFINITE)
            if res == 0 and not self._stop_event.is_set():
                self._on_exit()
        finally:
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass

    def stop(self) -> None:
        self._stop_event.set()
        self._proc_handle = None
