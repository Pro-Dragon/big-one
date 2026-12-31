from __future__ import annotations

import argparse
from pathlib import Path
import sys
from typing import Sequence

from PySide6.QtWidgets import QApplication

from app.config import INDEX_ROOT_DIR, LANCEDB_DIR, SEARCH_DB_PATH
from app.gui.daemon_bridge import DaemonBridge
from app.gui.main_window import BigOneMainWindow
from app.gui.settings_store import load_settings
from app.gui.single_instance import SingleInstanceGuard, single_instance_server_name


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bigone-gui",
        description="Big-one lightweight PySide6 desktop GUI client.",
    )
    parser.add_argument("--db", type=Path, default=SEARCH_DB_PATH, help="Daemon SQLite DB path")
    parser.add_argument("--lancedb", type=Path, default=LANCEDB_DIR, help="Daemon LanceDB path")
    parser.add_argument("--root", type=Path, default=INDEX_ROOT_DIR, help="Default parent root")
    parser.add_argument("--no-autostart", action="store_true", help="Do not auto-start daemon")
    parser.add_argument("--no-tray", action="store_true", help="Disable system tray icon")
    parser.add_argument(
        "--daemon-exit-notice-ms",
        type=int,
        default=1500,
        help="Auto-close delay for the daemon-stopped notice (0 for immediate close).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)

    app = QApplication(sys.argv[:1])
    app.setApplicationName("Big-one")
    app.setQuitOnLastWindowClosed(False)

    guard_name = single_instance_server_name(args.db)
    window_ref: list[BigOneMainWindow] = []

    guard = SingleInstanceGuard(
        guard_name,
        lambda: window_ref[0].bring_to_front() if window_ref else None,
    )
    if guard.try_notify_existing():
        return 0
    guard.start_listening()

    settings = load_settings()
    auto_start = False if args.no_autostart else settings.auto_start_daemon
    bridge = DaemonBridge(
        db_path=args.db,
        lance_dir=args.lancedb,
        root_dir=args.root,
        auto_start=auto_start,
    )
    win = BigOneMainWindow(
        bridge,
        settings,
        daemon_exit_notice_ms=args.daemon_exit_notice_ms,
        enable_tray=not args.no_tray,
    )
    window_ref.append(win)
    win.show()
    bridge.start()

    try:
        return app.exec()
    finally:
        bridge.detach()
        guard.close()


if __name__ == "__main__":
    raise SystemExit(main())

