from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
from typing import Callable, Sequence

# Ensure repository root is importable when launched from Task Scheduler (CWD=System32).
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.config import (  # noqa: E402
    DEFAULT_SEARCH_LIMIT,
    INDEX_ROOT_DIR,
    IS_PACKAGED,
    LANCEDB_DIR,
    LOG_DIR,
    MONITOR_DEBOUNCE_SECONDS,
    PROJECT_ROOT,
    RECONCILIATION_INTERVAL_SECONDS,
    SEARCH_DB_PATH,
)
from app.monitoring.control_pipe import (  # noqa: E402
    ControlPipeServer,
    PROTOCOL_VERSION,
    control_pipe_name,
)
from app.monitoring.folder_store import AmbiguousRootMigrationError, FolderStore  # noqa: E402
from app.monitoring.monitor_manager import MonitorManager  # noqa: E402
from app.monitoring.path_validator import PathValidator  # noqa: E402
from app.monitoring.process_lock import (  # noqa: E402
    ProcessLockError,
    ProcessOwnershipLock,
    is_process_lock_held,
)
from app.monitoring.reconciler import Reconciler  # noqa: E402
from app.core.index_manager import IndexManager  # noqa: E402
from app.core.search_engine import SearchEngine  # noqa: E402
from app.core.search_policy import SearchUnavailableError, resolve_search_eligibility  # noqa: E402
from app.search_methods.keyword_search import Bm25Search  # noqa: E402
from app.search_methods.semantic_search import SemanticSearch  # noqa: E402
import sqlite3  # noqa: E402

logger = logging.getLogger(__name__)

DEFAULT_TASK_NAME = "BigOneUserMonitor"


@dataclass(frozen=True)
class StartupTaskResult:
    """Outcome of querying or modifying the per-user Windows Task Scheduler entry."""

    ok: bool
    task_name: str
    command: list[str]
    returncode: int
    stdout: str
    stderr: str


def resolve_background_python(project_root: Path = PROJECT_ROOT) -> Path:
    """Prefer windowless ``pythonw.exe`` in ``.venv``, falling back to ``sys.executable``."""
    venv_dir = Path(project_root) / ".venv" / "Scripts"
    for candidate in (venv_dir / "pythonw.exe", venv_dir / "python.exe"):
        if candidate.exists():
            return candidate
    return Path(sys.executable)


def build_startup_task_command(
    task_name: str = DEFAULT_TASK_NAME,
    *,
    db_path: Path | None = None,
    lance_dir: Path | None = None,
    root_dir: Path | None = None,
    interval_seconds: float | None = None,
    python_exe: Path | None = None,
    script_path: Path | None = None,
) -> list[str]:
    """Build a non-admin per-user ``schtasks.exe`` registration command (``/RL LIMITED``)."""
    py_path = Path(python_exe) if python_exe is not None else resolve_background_python()
    entry_script = (
        Path(script_path)
        if script_path is not None
        else Path(__file__).resolve()
    )

    action_parts = [f'"{py_path}"', f'"{entry_script}"', "run"]
    if db_path is not None:
        action_parts.extend(["--db", f'"{Path(db_path)}"'])
    if lance_dir is not None:
        action_parts.extend(["--lancedb", f'"{Path(lance_dir)}"'])
    if root_dir is not None:
        action_parts.extend(["--root", f'"{Path(root_dir)}"'])
    if interval_seconds is not None:
        action_parts.extend(["--interval", str(float(interval_seconds))])

    task_run = " ".join(action_parts)
    return [
        "schtasks.exe",
        "/Create",
        "/TN",
        task_name,
        "/TR",
        task_run,
        "/SC",
        "ONLOGON",
        "/RL",
        "LIMITED",
        "/F",
    ]


def _run_schtasks(
    args: Sequence[str],
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    task_name: str = DEFAULT_TASK_NAME,
) -> StartupTaskResult:
    proc = runner(
        list(args),
        capture_output=True,
        text=True,
        check=False,
    )
    return StartupTaskResult(
        ok=(proc.returncode == 0),
        task_name=task_name,
        command=list(args),
        returncode=int(proc.returncode),
        stdout=(proc.stdout or "").strip(),
        stderr=(proc.stderr or "").strip(),
    )


def install_startup_task(
    task_name: str = DEFAULT_TASK_NAME,
    *,
    db_path: Path | None = None,
    lance_dir: Path | None = None,
    root_dir: Path | None = None,
    interval_seconds: float | None = None,
    python_exe: Path | None = None,
    script_path: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> StartupTaskResult:
    """Register a per-user ONLOGON scheduled task with limited privileges."""
    cmd = build_startup_task_command(
        task_name=task_name,
        db_path=db_path,
        lance_dir=lance_dir,
        root_dir=root_dir,
        interval_seconds=interval_seconds,
        python_exe=python_exe,
        script_path=script_path,
    )
    return _run_schtasks(cmd, runner=runner, task_name=task_name)


def uninstall_startup_task(
    task_name: str = DEFAULT_TASK_NAME,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> StartupTaskResult:
    """Remove the per-user ONLOGON scheduled task."""
    cmd = ["schtasks.exe", "/Delete", "/TN", task_name, "/F"]
    return _run_schtasks(cmd, runner=runner, task_name=task_name)


def query_startup_task(
    task_name: str = DEFAULT_TASK_NAME,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> StartupTaskResult:
    """Check whether the per-user ONLOGON scheduled task exists."""
    cmd = ["schtasks.exe", "/Query", "/TN", task_name]
    return _run_schtasks(cmd, runner=runner, task_name=task_name)


def _build_daemon_rpc_handler(
    manager: MonitorManager | None,
    *,
    db_path: Path,
    shutdown_event: threading.Event,
    startup_complete: threading.Event,
    migration_error_ref: list[AmbiguousRootMigrationError],
    startup_snapshot: dict[str, object] | None = None,
    manager_ref: list[MonitorManager] | None = None,
) -> Callable[[dict], dict]:
    """Build the JSON-lines Named Pipe RPC dispatcher for ``run_background_monitor``."""
    resolved_db = str(Path(db_path).resolve(strict=False))

    def _current_manager() -> MonitorManager | None:
        if manager_ref is not None:
            return manager_ref[0] if manager_ref else None
        return manager

    def _migration_error_response() -> dict:
        exc = migration_error_ref[0]
        return {
            "ok": False,
            "error": "ambiguous_root_migration",
            "migration_required": True,
            "pending_migration_roots": list(exc.roots),
            "message": str(exc),
        }

    def _starting_up_response() -> dict:
        snap = startup_snapshot or {}
        return {
            "ok": False,
            "error": "starting_up",
            "recovery_state": snap.get("recovery_state") or "UNCONFIGURED",
            "message": str(
                snap.get("message")
                or "Big-one engine is starting up and recovering index state."
            ),
        }

    warmup_lock = threading.Lock()
    warmup_thread_ref: list[threading.Thread] = []

    def _handle(req: dict) -> dict:
        op = str(req.get("op") or "").strip().lower()
        migration_err = migration_error_ref[0] if migration_error_ref else None
        mgr = _current_manager()
        snap = dict(startup_snapshot or {})

        if op in ("hello", "ping"):
            rec_state = (
                mgr.folder_store.get_recovery_state()
                if (mgr is not None and startup_complete.is_set())
                else snap.get("recovery_state")
            )
            return {
                "ok": True,
                "protocol_version": PROTOCOL_VERSION,
                "daemon_pid": os.getpid(),
                "db_path": resolved_db,
                "ready": bool(mgr is not None and startup_complete.is_set() and migration_err is None),
                "model_loaded": bool(mgr.semantic.is_model_loaded) if mgr is not None else False,
                "model_loading": bool(mgr.semantic.is_model_loading) if mgr is not None else False,
                "ambiguous_migration": migration_err is not None,
                "recovery_state": rec_state,
            }

        if op == "shutdown":
            # Defer signal slightly so this RPC reply flushes cleanly to the client.
            timer = threading.Timer(0.05, shutdown_event.set)
            timer.daemon = True
            timer.start()
            return {"ok": True, "stopping": True, "daemon_pid": os.getpid()}

        if op == "warmup":
            # Non-blocking GUI-triggered model preload: daemon stays cold at login
            # until the GUI opens or a file needs embedding, and never unloads.
            if mgr is None:
                return {
                    "ok": True,
                    "started": False,
                    "model_loaded": False,
                    "model_loading": False,
                    "reason": "initializing",
                }
            if mgr.semantic.is_model_loaded:
                return {
                    "ok": True,
                    "started": False,
                    "model_loaded": True,
                    "model_loading": False,
                }
            with warmup_lock:
                alive = bool(warmup_thread_ref and warmup_thread_ref[0].is_alive())
                if mgr.semantic.is_model_loading or alive:
                    return {
                        "ok": True,
                        "started": False,
                        "model_loaded": False,
                        "model_loading": True,
                    }

                def _do_warmup() -> None:
                    try:
                        mgr.semantic.preload()
                    except Exception as exc:
                        logger.warning("Background model warmup failed: %s", exc)

                t = threading.Thread(
                    target=_do_warmup,
                    name="BigOneModelWarmup",
                    daemon=True,
                )
                warmup_thread_ref.clear()
                warmup_thread_ref.append(t)
                t.start()
            return {
                "ok": True,
                "started": True,
                "model_loaded": False,
                "model_loading": True,
            }

        if op == "status":
            if migration_err is not None:
                return {
                    "ok": True,
                    "ready": False,
                    "running": False,
                    "daemon_pid": os.getpid(),
                    "selected_root": None,
                    "migration_required": True,
                    "pending_migration_roots": list(migration_err.roots),
                    "error": "ambiguous_root_migration",
                    "message": str(migration_err),
                    "model_loaded": bool(mgr.semantic.is_model_loaded) if mgr is not None else False,
                    "model_loading": bool(mgr.semantic.is_model_loading) if mgr is not None else False,
                    **(mgr.get_recovery_info() if mgr is not None else {}),
                }
            if mgr is None or not startup_complete.is_set():
                # Return a lock-free snapshot during DB open, repair, and initial scan
                # so the GUI never times out with os error 2 or hangs on "Connecting...".
                sel = snap.get("selected_root")
                rec_state = str(snap.get("recovery_state") or "UNCONFIGURED")
                default_msg = (
                    "Starting up — opening local database & vector store…"
                    if mgr is None
                    else (
                        f"Starting up — scanning {sel} for offline changes…"
                        if sel
                        else "Starting up — recovering index state…"
                    )
                )
                return {
                    "ok": True,
                    "ready": False,
                    "starting_up": True,
                    "running": False,
                    "daemon_pid": os.getpid(),
                    "selected_root": sel,
                    "recovery_state": rec_state,
                    "root_generation": int(snap.get("root_generation") or 0),
                    "searchable_generation": int(snap.get("searchable_generation") or 0),
                    "model_loaded": bool(mgr.semantic.is_model_loaded) if mgr is not None else False,
                    "model_loading": bool(mgr.semantic.is_model_loading) if mgr is not None else False,
                    "live_dispatch_held": True,
                    "message": str(snap.get("message") or default_msg),
                }
            return {
                "ok": True,
                "ready": True,
                **mgr.status(),
            }

        if migration_err is not None:
            return _migration_error_response()

        if mgr is None:
            return _starting_up_response()

        if op == "root_show":
            pending = mgr.folder_store.get_pending_migration_roots()
            try:
                selected = None if pending else mgr.folder_store.get_root()
            except AmbiguousRootMigrationError as exc:
                pending = list(exc.roots)
                selected = None
            return {
                "ok": True,
                "daemon_pid": os.getpid(),
                "selected_root": str(selected) if selected is not None else None,
                "configured": mgr.folder_store.has_configured_root(),
                "selection_version": mgr.folder_store.get_selection_version(),
                "migration_required": bool(pending or migration_err is not None),
                "pending_migration_roots": pending or (
                    list(migration_err.roots) if migration_err is not None else []
                ),
                **mgr.get_recovery_info(),
            }

        if not startup_complete.is_set():
            return _starting_up_response()

        manager = mgr

        if op == "search":
            query = str(req.get("query") or "")
            raw_limit = req.get("limit", DEFAULT_SEARCH_LIMIT)
            try:
                limit = max(1, min(100, int(raw_limit)))
            except (TypeError, ValueError):
                return {"ok": False, "error": "invalid_limit", "message": "Invalid search limit."}
            try:
                hits = manager.search(query, limit=limit)
                return {"ok": True, "results": hits}
            except SearchUnavailableError as exc:
                return {
                    "ok": False,
                    "error": exc.reason,
                    "recovery_state": exc.recovery_state,
                    "message": exc.message,
                }

        if op == "setup":
            raw_path = req.get("path")
            if not raw_path or not isinstance(raw_path, str):
                return {"ok": False, "error": "missing_path", "message": "Folder path is required."}
            res = manager.configure_initial_root(raw_path)
            return {
                "ok": bool(res.valid),
                "valid": bool(res.valid),
                "reason": res.reason,
                "resolved_path": str(res.resolved_path) if res.resolved_path is not None else None,
                "recovery_state": manager.folder_store.get_recovery_state(),
                "root_generation": manager.folder_store.get_root_generation(),
            }

        if op == "failed_list":
            return {"ok": True, "failed_files": manager.list_failed_files()}

        if op == "retry_failed":
            path_arg = req.get("path")
            if path_arg is not None and not isinstance(path_arg, str):
                return {"ok": False, "error": "invalid_path", "message": "path must be a string or null."}
            count = manager.retry_failed(path_arg)
            return {"ok": True, "retried": int(count)}

        if op == "reconcile":
            report = manager.trigger_reconciliation()
            return {"ok": True, "report": asdict(report)}

        if op == "check_health":
            return {"ok": True, **manager.check_root_health()}

        if op == "initiate_recovery":
            reason = str(req.get("reason") or "user_requested")
            gen = manager.initiate_recovery(reason=reason)
            return {
                "ok": True,
                "root_generation": int(gen),
                "recovery_state": manager.folder_store.get_recovery_state(),
            }

        if op == "recover_root":
            raw_path = req.get("path")
            if not raw_path or not isinstance(raw_path, str):
                return {"ok": False, "error": "missing_path", "message": "Folder path is required."}
            res = manager.recover_root(
                raw_path,
                initiate_if_active=bool(req.get("initiate_if_active", False)),
                apply_directly=False,
            )
            return {
                "ok": bool(res.ok),
                "reason": res.reason,
                "recovery_state": res.recovery_state,
                "same_volume": res.same_volume,
                "selected_root": (
                    str(res.validation.root_path)
                    if res.validation.root_path is not None
                    else None
                ),
                "root_generation": res.root_generation,
                "previous_root": str(res.previous_root) if res.previous_root is not None else None,
            }

        if op == "cancel_recovery":
            reason = str(req.get("reason") or "recovery_cancelled")
            gen = manager.cancel_recovery(reason=reason)
            return {
                "ok": True,
                "root_generation": int(gen),
                "recovery_state": manager.folder_store.get_recovery_state(),
            }

        if op == "retry_cleanup":
            ok = manager.retry_pending_cleanup()
            return {
                "ok": bool(ok),
                **manager.get_recovery_info(),
            }

        if op == "journal_history":
            try:
                limit = max(1, min(200, int(req.get("limit", 50))))
            except (TypeError, ValueError):
                limit = 50
            return {"ok": True, "entries": manager.get_journal_history(limit=limit)}

        return {
            "ok": False,
            "error": "unknown_op",
            "message": f"Unknown operation: {op}",
        }

    return _handle


def run_background_monitor(
    *,
    db_path: Path = SEARCH_DB_PATH,
    lance_dir: Path = LANCEDB_DIR,
    root_dir: Path = INDEX_ROOT_DIR,
    debounce_seconds: float = MONITOR_DEBOUNCE_SECONDS,
    reconciliation_interval: float = RECONCILIATION_INTERVAL_SECONDS,
    once: bool = False,
    wait_timeout: float = 10.0,
    encoder=None,
    stop_event: threading.Event | None = None,
    enable_pipe: bool | None = None,
    pipe_name: str | None = None,
) -> int:
    """Run the V1 user-mode monitoring daemon until interrupted (or once)."""
    shutdown = stop_event if stop_event is not None else threading.Event()
    use_pipe = (not once) if enable_pipe is None else bool(enable_pipe)

    def _handle_signal(_signum, _frame):
        shutdown.set()

    installed_signals: list[tuple[int, object]] = []
    if threading.current_thread() is threading.main_thread():
        for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                prev = signal.getsignal(sig)
                signal.signal(sig, _handle_signal)
                installed_signals.append((sig, prev))
            except (ValueError, OSError):
                continue

    # Acquire process ownership BEFORE binding the Named Pipe so a duplicate
    # daemon exits cleanly (code 3), then start the pipe BEFORE MonitorManager
    # opens SQLite / LanceDB so the GUI connects immediately even with large indexes.
    process_lock = ProcessOwnershipLock(db_path)
    try:
        process_lock.acquire()
    except ProcessLockError as exc:
        logger.error("%s", exc)
        print(str(exc), file=sys.stderr)
        return 3

    startup_complete = threading.Event()
    migration_error_ref: list[AmbiguousRootMigrationError] = []
    startup_snapshot: dict[str, object] = {
        "message": "Starting up — opening local database & vector store…",
    }
    manager_ref: list[MonitorManager] = []
    pipe_server: ControlPipeServer | None = None
    manager: MonitorManager | None = None

    try:
        if use_pipe and os.name == "nt":
            handler = _build_daemon_rpc_handler(
                None,
                db_path=db_path,
                shutdown_event=shutdown,
                startup_complete=startup_complete,
                migration_error_ref=migration_error_ref,
                startup_snapshot=startup_snapshot,
                manager_ref=manager_ref,
            )
            pipe_server = ControlPipeServer(
                pipe_name or control_pipe_name(db_path),
                handler,
            )
            pipe_server.start()

        if shutdown.is_set():
            return 0

        manager = MonitorManager(
            db_path=db_path,
            lance_dir=lance_dir,
            root_dir=root_dir,
            debounce_seconds=debounce_seconds,
            reconciliation_interval=reconciliation_interval,
            encoder=encoder,
            acquire_process_lock=False,
        )
        manager_ref.append(manager)

        # Pre-capture lightweight metadata before starting startup scan/repair so
        # `status` RPC responds immediately without contending on _write_lock.
        try:
            pending_mig = manager.folder_store.get_pending_migration_roots()
            pre_root = None if pending_mig else manager.folder_store.get_root()
            pre_info = manager.get_recovery_info()
            sel_str = str(pre_root) if pre_root is not None else None
            startup_snapshot.update(
                {
                    "selected_root": sel_str,
                    "recovery_state": pre_info.get("recovery_state"),
                    "root_generation": pre_info.get("root_generation"),
                    "searchable_generation": pre_info.get("searchable_generation"),
                    "message": (
                        f"Starting up — scanning {sel_str} for offline changes…"
                        if sel_str
                        else "Starting up — recovering index state…"
                    ),
                }
            )
        except AmbiguousRootMigrationError as exc:
            migration_error_ref.append(exc)
        except Exception:
            logger.debug("Could not capture pre-startup snapshot.", exc_info=True)

        if shutdown.is_set():
            return 0

        try:
            manager.start(reconcile_on_start=True)
            startup_complete.set()
        except AmbiguousRootMigrationError as exc:
            migration_error_ref.append(exc)
            logger.error("Ambiguous legacy root migration blocks startup: %s", exc)
            if once or pipe_server is None:
                print(str(exc), file=sys.stderr)
                return 3

        if once:
            manager.wait_until_idle(timeout=wait_timeout)
        else:
            while not shutdown.wait(timeout=0.5):
                continue
        return 0
    finally:
        if pipe_server is not None:
            pipe_server.stop(timeout=3.0)
        if manager is not None:
            manager.close()
        process_lock.release()
        for sig, prev in installed_signals:
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError):
                pass


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bigone-monitor",
        description="Big-one V1 user-mode filesystem monitor and search CLI.",
    )
    parser.add_argument("--db", type=Path, default=SEARCH_DB_PATH, help="SQLite DB path")
    parser.add_argument("--lancedb", type=Path, default=LANCEDB_DIR, help="LanceDB directory")
    parser.add_argument("--root", type=Path, default=INDEX_ROOT_DIR, help="Fixed root (default: Path.home())")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")

    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run the user-mode background monitor")
    run_p.add_argument(
        "--debounce",
        type=float,
        default=None,
        help="Deprecated no-op (ordinary event intake uses zero fixed-time debounce).",
    )
    run_p.add_argument("--interval", type=float, default=RECONCILIATION_INTERVAL_SECONDS)
    run_p.add_argument("--once", action="store_true", help="Run startup reconciliation then exit")

    setup_p = sub.add_parser(
        "setup", help="Select the fixed parent folder once during initial setup"
    )
    setup_p.add_argument("path")

    recover_p = sub.add_parser(
        "recover",
        help="Inspect recovery state, initiate relocation, or select a new root during recovery",
    )
    recover_p.add_argument("path", nargs="?", default=None)
    recover_p.add_argument(
        "--initiate",
        action="store_true",
        help="Explicitly initiate recovery when replacing an active fixed root",
    )
    recover_p.add_argument(
        "--apply",
        action="store_true",
        help="Immediately run full recovery reconciliation and delayed cleanup",
    )

    root_p = sub.add_parser("root", help="Inspect the fixed monitored parent folder")
    root_sub = root_p.add_subparsers(dest="root_cmd", required=True)
    root_sub.add_parser("show", help="Show the configured parent folder and recovery status")

    sub.add_parser("failed", help="List currently failed/inaccessible paths")
    sub.add_parser("reconcile", help="Run one-shot direct reconciliation")
    sub.add_parser("status", help="Show indexed stats and selected root as JSON")

    search_p = sub.add_parser("search", help="Run hybrid search + failed-path lookup")
    search_p.add_argument("query")
    search_p.add_argument("--limit", type=int, default=DEFAULT_SEARCH_LIMIT)

    startup_p = sub.add_parser("startup", help="Manage per-user Windows Task Scheduler logon startup")
    startup_sub = startup_p.add_subparsers(dest="startup_cmd", required=True)
    for act in ("install", "uninstall", "status"):
        sp = startup_sub.add_parser(act)
        sp.add_argument("--task-name", default=DEFAULT_TASK_NAME)
        if act == "install":
            sp.add_argument("--interval", type=float, default=None)

    return parser


def _configure_logging(*, verbose: bool, enable_file_log: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        logging.basicConfig(level=level, format=fmt)
    else:
        root_logger.setLevel(level)

    should_log_file = (
        enable_file_log
        or IS_PACKAGED
        or bool(os.environ.get("BIGONE_LOG_DIR", "").strip())
        or sys.stderr is None
    )
    if not should_log_file:
        return
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_file = (LOG_DIR / "daemon.log").resolve(strict=False)
        for existing in root_logger.handlers:
            if isinstance(existing, RotatingFileHandler) and Path(existing.baseFilename).resolve(strict=False) == log_file:
                return
        fh = RotatingFileHandler(
            log_file,
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        fh.setLevel(level)
        fh.setFormatter(logging.Formatter(fmt))
        root_logger.addHandler(fh)
    except OSError:
        pass


def main(
    argv: Sequence[str] | None = None,
    *,
    encoder=None,
    schtasks_runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    _configure_logging(verbose=bool(args.verbose), enable_file_log=(args.command == "run"))

    if args.command == "run":
        if args.debounce is not None:
            logger.warning(
                "--debounce is deprecated and ignored; Big-one uses a desired-state ledger with zero fixed-time debounce."
            )
        return run_background_monitor(
            db_path=args.db,
            lance_dir=args.lancedb,
            root_dir=args.root,
            debounce_seconds=0.0,
            reconciliation_interval=args.interval,
            once=args.once,
            encoder=encoder,
        )

    if args.command == "setup":
        validator = PathValidator(root_dir=args.root)
        try:
            with ProcessOwnershipLock(args.db):
                store = FolderStore(db_path=args.db, validator=validator)
                try:
                    res = store.configure_initial_root(args.path)
                    if not res.valid:
                        print(f"Rejected initial root '{args.path}': {res.reason}", file=sys.stderr)
                        return 2
                    print(f"Configured initial root: {res.resolved_path}")
                    return 0
                finally:
                    store.close()
        except ProcessLockError as exc:
            print(str(exc), file=sys.stderr)
            return 3

    if args.command == "recover":
        validator = PathValidator(root_dir=args.root)
        try:
            with ProcessOwnershipLock(args.db):
                store = FolderStore(db_path=args.db, validator=validator)
                try:
                    if args.initiate and store.has_configured_root():
                        store.initiate_recovery("user_requested")
                    if args.path is None:
                        print(json.dumps(store.get_recovery_info(), indent=2))
                        return 0
                    res = store.begin_root_recovery(args.path)
                    if not res.ok:
                        print(f"Recovery rejected for '{args.path}': {res.reason}", file=sys.stderr)
                        return 2
                finally:
                    store.close()

                payload = {
                    "ok": res.ok,
                    "recovery_state": res.recovery_state,
                    "same_volume": res.same_volume,
                    "selected_root": res.validation.root_path,
                    "root_generation": res.root_generation,
                    "previous_root": res.previous_root,
                }
                if args.apply:
                    mgr = MonitorManager(
                        db_path=args.db,
                        lance_dir=args.lancedb,
                        root_dir=args.root,
                        encoder=encoder,
                        acquire_process_lock=False,
                    )
                    try:
                        report = mgr.reconciler.reconcile_all(apply_directly=True)
                        payload["reconcile"] = report.__dict__
                        payload["recovery_state"] = mgr.folder_store.get_recovery_state()
                    finally:
                        mgr.close()
                print(json.dumps(payload, indent=2))
                return 0
        except ProcessLockError as exc:
            print(str(exc), file=sys.stderr)
            return 3

    if args.command == "root":
        validator = PathValidator(root_dir=args.root)
        store = FolderStore(db_path=args.db, validator=validator, read_only=True)
        try:
            if args.root_cmd == "show":
                try:
                    current = store.get_root()
                except AmbiguousRootMigrationError as exc:
                    print(
                        json.dumps(
                            {
                                "selected_root": None,
                                "migration_required": True,
                                "pending_migration_roots": exc.roots,
                                "error": str(exc),
                            },
                            indent=2,
                        ),
                        file=sys.stderr,
                    )
                    return 3
                print(
                    json.dumps(
                        {
                            "selected_root": str(current) if current is not None else None,
                            "configured": store.has_configured_root(),
                            "selection_version": store.get_selection_version(),
                            "daemon_running": is_process_lock_held(args.db),
                            **store.get_recovery_info(),
                        },
                        indent=2,
                    )
                )
                return 0
        finally:
            store.close()

    if args.command == "failed":
        validator = PathValidator(root_dir=args.root)
        store = FolderStore(db_path=args.db, validator=validator, read_only=True)
        try:
            print(json.dumps(store.list_failed_files(), indent=2))
            return 0
        finally:
            store.close()

    if args.command == "reconcile":
        validator = PathValidator(root_dir=args.root)
        try:
            with ProcessOwnershipLock(args.db):
                mem = sqlite3.connect(":memory:")
                bm25 = Bm25Search(mem)
                semantic = SemanticSearch(db_path=args.lancedb, encoder=encoder)
                idx_mgr = IndexManager(
                    bm25_obj=bm25,
                    semantic_obj=semantic,
                    db_path=args.db,
                    validator=validator,
                )
                if bm25.conn is not mem:
                    mem.close()
                store = FolderStore(conn=idx_mgr.conn, validator=validator)
                try:
                    idx_mgr.recover_operation_journal()
                    report = Reconciler(store, idx_mgr, validator=validator).reconcile_all(
                        apply_directly=True
                    )
                    print(json.dumps(report.__dict__, indent=2))
                    return 0
                finally:
                    store.close()
                    idx_mgr.close()
        except ProcessLockError as exc:
            print(str(exc), file=sys.stderr)
            return 3

    if args.command == "status":
        return _cmd_read_only_status(args)

    if args.command == "search":
        return _cmd_read_only_search(args, encoder=encoder)

    if args.command == "startup":
        if os.name != "nt" and schtasks_runner is subprocess.run:
            print("Windows Task Scheduler is only supported on Windows.", file=sys.stderr)
            return 1
        if args.startup_cmd == "install":
            res = install_startup_task(
                task_name=args.task_name,
                db_path=args.db if args.db != SEARCH_DB_PATH else None,
                lance_dir=args.lancedb if args.lancedb != LANCEDB_DIR else None,
                root_dir=args.root if args.root != INDEX_ROOT_DIR else None,
                interval_seconds=args.interval,
                runner=schtasks_runner,
            )
        elif args.startup_cmd == "uninstall":
            res = uninstall_startup_task(
                task_name=args.task_name, runner=schtasks_runner
            )
        else:
            res = query_startup_task(
                task_name=args.task_name, runner=schtasks_runner
            )
        output = res.stdout or res.stderr
        if output:
            print(output, file=sys.stdout if res.ok else sys.stderr)
        return 0 if res.ok else 1

    return 2


class _CliNullProfiler:
    def checkpoint(self, _label: str) -> None:
        return None


def _cmd_read_only_status(args) -> int:
    validator = PathValidator(root_dir=args.root)
    store = FolderStore(db_path=args.db, validator=validator, read_only=True)
    semantic = SemanticSearch(db_path=args.lancedb, read_only=True)
    try:
        pending_migration = store.get_pending_migration_roots()
        recovery = store.get_recovery_info()
        selected_root = None if pending_migration else store.get_root()
        doc_count = 0
        last_reconciled_at = store.get_state("last_reconciled_at")
        if store.conn is not None:
            row_tbl = store.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'doc_info'"
            ).fetchone()
            if row_tbl is not None:
                elig = resolve_search_eligibility(store.conn)
                if elig.enforced and elig.searchable_generation is not None:
                    cols = {
                        r[1]
                        for r in store.conn.execute("PRAGMA table_info(doc_info)").fetchall()
                    }
                    col = "search_generation" if "search_generation" in cols else "root_generation"
                    doc_count = int(
                        store.conn.execute(
                            f"SELECT COUNT(*) FROM doc_info WHERE {col} = ?",
                            (int(elig.searchable_generation),),
                        ).fetchone()[0]
                    )
                else:
                    doc_count = int(
                        store.conn.execute("SELECT COUNT(*) FROM doc_info").fetchone()[0]
                    )
        payload = {
            "daemon_running": is_process_lock_held(args.db),
            "selected_root": str(selected_root) if selected_root is not None else None,
            "pending_migration_roots": pending_migration,
            "selection_version": store.get_selection_version(),
            **recovery,
            "indexed_documents": doc_count,
            "vector_chunks": semantic.count(),
            "failed_files": store.list_failed_files(),
            "last_reconciled_at": float(last_reconciled_at) if last_reconciled_at else None,
        }
        print(json.dumps(payload, indent=2))
        return 0
    finally:
        store.close()


def _cmd_read_only_search(args, *, encoder=None) -> int:
    if not Path(args.db).exists():
        print("[]")
        return 0
    conn = sqlite3.connect(
        f"{Path(args.db).resolve(strict=False).as_uri()}?mode=ro",
        uri=True,
        timeout=5.0,
        check_same_thread=False,
    )
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA query_only=ON")
        bm25 = Bm25Search(conn=conn, read_only=True)
        semantic = SemanticSearch(db_path=args.lancedb, encoder=encoder, read_only=True)
        engine = SearchEngine(bm25, semantic, _CliNullProfiler())
        hits = engine.search(args.query, LIMIT=args.limit)
        print(json.dumps(hits, indent=2))
        return 0
    except SearchUnavailableError as exc:
        print(
            json.dumps(
                {
                    "error": exc.reason,
                    "recovery_state": exc.recovery_state,
                    "message": exc.message,
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 3
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())

