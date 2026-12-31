from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from app.gui.daemon_bridge import DaemonBridge
from app.gui.dialogs.diagnostics_dialog import DiagnosticsDialog
from app.gui.dialogs.recovery_dialog import RecoveryDialog
from app.gui.dialogs.settings_dialog import SettingsDialog
from app.gui.dialogs.setup_dialog import SetupDialog
from app.gui.settings_store import GuiSettings, VALID_LIMITS, save_settings
from app.gui.theme import build_stylesheet
from app.gui.tray import BigOneTray, build_state_icon
from app.gui.viewmodels import (
    filter_results,
    is_search_disabled_state,
    recommended_poll_ms,
    split_results,
)
from app.gui.widgets.recovery_banner import RecoveryBanner
from app.gui.widgets.result_delegate import ResultRowWidget
from app.gui.widgets.status_bar import BigOneStatusBar
from open_files import open_in_explorer, reveal_in_explorer


class BigOneMainWindow(QMainWindow):
    """Thin PySide6 desktop search client connected strictly to the daemon pipe."""

    def __init__(
        self,
        bridge: DaemonBridge,
        settings: GuiSettings,
        *,
        settings_path: Path | None = None,
        daemon_exit_notice_ms: int = 1500,
        enable_tray: bool = True,
    ):
        super().__init__()
        self._bridge = bridge
        self._settings = settings.normalized()
        self._settings_path = settings_path
        self._daemon_exit_notice_ms = max(0, int(daemon_exit_notice_ms))
        self._status: dict = {}
        self._raw_results: list[dict] = []
        self._active_filter = "all"
        self._latest_search_seq = 0
        self._setup_shown = False
        self._force_quit = False
        self._exiting_for_daemon = False

        self.setWindowTitle("Big-one")
        self.setWindowIcon(build_state_icon("info"))
        self.resize(self._settings.window_width, self._settings.window_height)
        if self._settings.window_x is not None and self._settings.window_y is not None:
            self.move(self._settings.window_x, self._settings.window_y)

        self._build_menu()
        self._build_ui()
        self._build_shortcuts()
        self._apply_theme()

        self._tray: BigOneTray | None = None
        if enable_tray and QSystemTrayIcon.isSystemTrayAvailable():
            self._tray = BigOneTray(self)
            self._tray.open_requested.connect(self.bring_to_front)
            self._tray.reconcile_requested.connect(lambda: self._bridge.call_action("reconcile"))
            self._tray.diagnostics_requested.connect(self.open_diagnostics)
            self._tray.settings_requested.connect(self.open_settings)
            self._tray.close_gui_requested.connect(self.close_keep_daemon)
            self._tray.stop_engine_requested.connect(self.stop_engine_and_quit)
            self._tray.show()

        self._debounce_timer = QTimer(self)
        self._debounce_timer.setSingleShot(True)
        self._debounce_timer.setInterval(200)
        self._debounce_timer.timeout.connect(self._execute_search)

        self._poll_timer = QTimer(self)
        self._poll_timer.setSingleShot(True)
        self._poll_timer.timeout.connect(self._on_poll_tick)

        self._bridge.startup_progress.connect(self._on_startup_progress)
        self._bridge.connected.connect(self._on_connected)
        self._bridge.connection_failed.connect(self._on_connection_failed)
        self._bridge.status_updated.connect(self._on_status_updated)
        self._bridge.search_completed.connect(self._on_search_completed)
        self._bridge.action_completed.connect(self._on_action_completed)
        self._bridge.daemon_exited.connect(self._on_daemon_exited)

    def _build_menu(self) -> None:
        mb = self.menuBar()

        file_m = mb.addMenu("&File")
        a_rec = QAction("Reconcile Now", self)
        a_rec.triggered.connect(lambda: self._bridge.call_action("reconcile"))
        file_m.addAction(a_rec)

        a_health = QAction("Folder Health && Recovery…", self)
        a_health.triggered.connect(self.open_recovery)
        file_m.addAction(a_health)

        a_diag = QAction("Failed Files && Diagnostics…", self)
        a_diag.triggered.connect(self.open_diagnostics)
        file_m.addAction(a_diag)

        a_set = QAction("Settings…", self)
        a_set.triggered.connect(self.open_settings)
        file_m.addAction(a_set)

        file_m.addSeparator()
        a_close = QAction("Close Window (Keep Engine Running)", self)
        a_close.triggered.connect(self.close_keep_daemon)
        file_m.addAction(a_close)

        a_stop = QAction("Stop Engine && Quit", self)
        a_stop.triggered.connect(self.stop_engine_and_quit)
        file_m.addAction(a_stop)

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(18, 14, 18, 10)
        root.setSpacing(10)

        self.banner = RecoveryBanner(self)
        self.banner.action_clicked.connect(self._on_banner_action)
        root.addWidget(self.banner)

        # Search header row
        s_row = QHBoxLayout()
        s_row.setSpacing(8)
        self.search_input = QLineEdit()
        self.search_input.setObjectName("searchInput")
        self.search_input.setPlaceholderText("Search your files offline…  (Ctrl+K)")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._on_search_text_changed)
        self.search_input.returnPressed.connect(self._execute_search_now)
        s_row.addWidget(self.search_input, 1)

        self.limit_combo = QComboBox()
        for lim in VALID_LIMITS:
            self.limit_combo.addItem(f"Top {lim}", lim)
        l_idx = self.limit_combo.findData(self._settings.default_limit)
        self.limit_combo.setCurrentIndex(max(0, l_idx))
        self.limit_combo.currentIndexChanged.connect(self._execute_search_now)
        s_row.addWidget(self.limit_combo)

        self.search_btn = QPushButton("Search")
        self.search_btn.setObjectName("primaryButton")
        self.search_btn.clicked.connect(self._execute_search_now)
        s_row.addWidget(self.search_btn)

        self.diag_btn = QPushButton("Diagnostics")
        self.diag_btn.clicked.connect(self.open_diagnostics)
        s_row.addWidget(self.diag_btn)

        self.settings_btn = QPushButton("Settings")
        self.settings_btn.clicked.connect(self.open_settings)
        s_row.addWidget(self.settings_btn)
        root.addLayout(s_row)

        # Filter pills
        pill_row = QHBoxLayout()
        pill_row.setSpacing(6)
        self._filter_group = QButtonGroup(self)
        self._filter_group.setExclusive(True)
        for key, label in (
            ("all", "All"),
            ("pdf", "PDF"),
            ("docx", "DOCX"),
            ("txt", "TXT"),
            ("md", "MD"),
            ("failed", "Failed Only"),
        ):
            btn = QPushButton(label)
            btn.setObjectName("pillButton")
            btn.setCheckable(True)
            btn.setProperty("filterKey", key)
            if key == "all":
                btn.setChecked(True)
            btn.clicked.connect(lambda _c=False, k=key: self._set_filter(k))
            self._filter_group.addButton(btn)
            pill_row.addWidget(btn)
        pill_row.addStretch(1)
        self.summary_label = QLabel("")
        self.summary_label.setObjectName("mutedLabel")
        pill_row.addWidget(self.summary_label)
        root.addLayout(pill_row)

        # Content stack: results list | placeholder | search disabled panel
        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)

        self.results_list = QListWidget()
        self.results_list.setUniformItemSizes(False)
        self.results_list.setSpacing(4)
        self.results_list.itemDoubleClicked.connect(self._open_selected_result)
        self.stack.addWidget(self.results_list)  # index 0

        self.empty_panel = QFrame()
        self.empty_panel.setObjectName("card")
        el = QVBoxLayout(self.empty_panel)
        el.addStretch(1)
        self.empty_title = QLabel("Connecting to Big-one engine…")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_title.setStyleSheet("font-size: 16px; font-weight: 600; background: transparent;")
        self.empty_sub = QLabel(
            "Local hybrid search (BM25 + semantic vectors). Your files never leave this PC."
        )
        self.empty_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_sub.setObjectName("mutedLabel")
        self.empty_sub.setStyleSheet("background: transparent;")
        self.empty_sub.setWordWrap(True)
        self.retry_connect_btn = QPushButton("Start Engine & Retry")
        self.retry_connect_btn.setObjectName("primaryButton")
        self.retry_connect_btn.clicked.connect(lambda: self._bridge.start(auto_start=True))
        self.retry_connect_btn.hide()
        el.addWidget(self.empty_title)
        el.addWidget(self.empty_sub)
        el.addWidget(self.retry_connect_btn, 0, Qt.AlignmentFlag.AlignCenter)
        el.addStretch(1)
        self.stack.addWidget(self.empty_panel)  # index 1

        self.disabled_panel = QFrame()
        self.disabled_panel.setObjectName("bannerError")
        dl = QVBoxLayout(self.disabled_panel)
        dl.addStretch(1)
        self.disabled_title = QLabel("Search Temporarily Disabled")
        self.disabled_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.disabled_title.setStyleSheet("font-size: 17px; font-weight: 700; background: transparent;")
        self.disabled_msg = QLabel("")
        self.disabled_msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.disabled_msg.setWordWrap(True)
        self.disabled_msg.setStyleSheet("background: transparent;")
        self.go_recovery_btn = QPushButton("Go to Recovery")
        self.go_recovery_btn.setObjectName("primaryButton")
        self.go_recovery_btn.clicked.connect(self.open_recovery)
        dl.addWidget(self.disabled_title)
        dl.addWidget(self.disabled_msg)
        dl.addWidget(self.go_recovery_btn, 0, Qt.AlignmentFlag.AlignCenter)
        dl.addStretch(1)
        self.stack.addWidget(self.disabled_panel)  # index 2

        self.stack.setCurrentIndex(1)

        self.status_bar = BigOneStatusBar(self)
        self.status_bar.root_clicked.connect(self.open_recovery)
        self.status_bar.failed_clicked.connect(self.open_diagnostics)
        self.setStatusBar(self.status_bar)

    def _build_shortcuts(self) -> None:
        for seq in ("Ctrl+K", "Ctrl+F"):
            sc = QShortcut(QKeySequence(seq), self)
            sc.activated.connect(self._focus_search)
        QShortcut(QKeySequence("Escape"), self).activated.connect(self._on_escape)
        QShortcut(QKeySequence("Ctrl+Shift+E"), self).activated.connect(self._reveal_selected_result)
        QShortcut(QKeySequence("Ctrl+R"), self).activated.connect(
            lambda: self._bridge.call_action("reconcile")
        )
        QShortcut(QKeySequence("Ctrl+C"), self.results_list).activated.connect(
            self._copy_selected_result
        )
        QShortcut(QKeySequence("Return"), self.results_list).activated.connect(
            self._open_selected_result
        )

    def _apply_theme(self) -> None:
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(build_stylesheet(self._settings.theme))

    def _focus_search(self) -> None:
        self.search_input.setFocus()
        self.search_input.selectAll()

    def _on_escape(self) -> None:
        if self.search_input.text():
            self.search_input.clear()
            self._raw_results = []
            self.results_list.clear()
            self.summary_label.setText("")
            self.stack.setCurrentIndex(1)

    def _set_filter(self, key: str) -> None:
        self._active_filter = key
        self._render_results()

    def _on_search_text_changed(self, text: str) -> None:
        if not text.strip():
            self._debounce_timer.stop()
            self._raw_results = []
            self.results_list.clear()
            self.summary_label.setText("")
            if not is_search_disabled_state(self._status.get("recovery_state")):
                self.stack.setCurrentIndex(1)
            return
        self._debounce_timer.start()

    def _execute_search_now(self) -> None:
        self._debounce_timer.stop()
        self._execute_search()

    def _execute_search(self) -> None:
        query = self.search_input.text().strip()
        if not query:
            return
        if is_search_disabled_state(self._status.get("recovery_state")):
            return
        limit = int(self.limit_combo.currentData() or self._settings.default_limit)
        self._latest_search_seq = self._bridge.request_search(query, limit)
        self.summary_label.setText("Searching…")

    def _on_startup_progress(self, msg: str) -> None:
        self.empty_title.setText(msg)
        self.retry_connect_btn.hide()

    def _on_connected(self, hello: dict) -> None:
        self.retry_connect_btn.hide()
        self.empty_title.setText("Type to search your indexed documents")
        self._schedule_next_poll(250)

    def _on_connection_failed(self, msg: str) -> None:
        self.empty_title.setText("Engine Not Running")
        self.empty_sub.setText(msg)
        self.retry_connect_btn.show()
        self.stack.setCurrentIndex(1)

    def _schedule_next_poll(self, override_ms: int | None = None) -> None:
        if self._exiting_for_daemon or self._force_quit:
            return
        ms = (
            override_ms
            if override_ms is not None
            else recommended_poll_ms(self._status, window_visible=self.isVisible())
        )
        if ms > 0:
            self._poll_timer.start(ms)
        else:
            self._poll_timer.stop()

    def _on_poll_tick(self) -> None:
        if self.isVisible() and not self._exiting_for_daemon:
            self._bridge.request_status()

    def _on_status_updated(self, status: dict) -> None:
        self._status = dict(status or {})
        self.status_bar.update_status(self._status)
        if self._tray is not None:
            self._tray.update_status(self._status)

        state = str(self._status.get("recovery_state") or "UNCONFIGURED")
        migration_req = bool(self._status.get("migration_required"))

        if migration_req and not self._setup_shown:
            self._setup_shown = True
            QTimer.singleShot(
                0,
                lambda: self._open_setup(list(self._status.get("pending_migration_roots") or ())),
            )
        elif state == "UNCONFIGURED" and self._status.get("ready") and not self._setup_shown:
            self._setup_shown = True
            QTimer.singleShot(0, lambda: self._open_setup(None))

        # Contextual banner (non-blocking)
        if self._status.get("live_dispatch_held"):
            self.banner.set_banner(
                tone="info",
                message="Catching up on startup changes… live file events are captured and queued.",
            )
        elif self._status.get("model_loading"):
            self.banner.set_banner(
                tone="info",
                message="Loading local embedding model (all-MiniLM-L6-v2) inside the background engine…",
            )
        elif state == "TEMPORARILY_UNAVAILABLE":
            reason = str(self._status.get("last_health_reason") or "access issue")
            self.banner.set_banner(
                tone="warn",
                message=f"Folder is temporarily unavailable ({reason}). Existing index is safe and search stays enabled.",
                action_text="Re-check",
                action_key="check_health",
            )
        elif state == "RECOVERING_SAME_VOLUME":
            self.banner.set_banner(
                tone="info",
                message="Same-volume recovery in progress — reusing existing vectors where possible.",
                action_text="Manage",
                action_key="open_recovery",
            )
        else:
            self.banner.clear()

        disabled = is_search_disabled_state(state) or migration_req
        self.search_input.setEnabled(not disabled)
        self.search_btn.setEnabled(not disabled)
        if disabled and state != "UNCONFIGURED":
            msg = str(
                self._status.get("search_message")
                or self._status.get("message")
                or self._status.get("recovery_prompt")
                or "Search is paused during root recovery."
            )
            self.disabled_msg.setText(msg)
            self.stack.setCurrentIndex(2)
        elif self.stack.currentIndex() == 2:
            self.stack.setCurrentIndex(0 if self._raw_results else 1)

        self._schedule_next_poll()

    def _on_banner_action(self, key: str) -> None:
        if key == "check_health":
            self._bridge.call_action("check_health")
        elif key == "open_recovery":
            self.open_recovery()

    def _on_search_completed(self, seq: int, query: str, ok: bool, payload: dict) -> None:
        if seq != self._latest_search_seq:
            return
        if not ok:
            if payload.get("recovery_state") and is_search_disabled_state(payload.get("recovery_state")):
                self.disabled_msg.setText(str(payload.get("message") or "Search disabled."))
                self.stack.setCurrentIndex(2)
                self.summary_label.setText("Search paused")
                return
            self.summary_label.setText(str(payload.get("message") or payload.get("error") or "Search failed"))
            return
        self._raw_results = list(payload.get("results") or ())
        self._render_results()

    def _render_results(self) -> None:
        filtered = filter_results(self._raw_results, self._active_filter)
        indexed, failed = split_results(filtered)
        self.results_list.clear()
        selected_root = self._status.get("selected_root")

        if not indexed and not failed:
            self.empty_title.setText("No matching files found")
            self.empty_sub.setText("Try different keywords or clear the active filter.")
            self.summary_label.setText("0 matches")
            self.stack.setCurrentIndex(1)
            return

        if indexed:
            self._add_section_header(f"INDEXED MATCHES ({len(indexed)})")
            for item in indexed:
                self._add_result_row(item, selected_root)

        if failed:
            self._add_section_header(f"FAILED / UNINDEXED FILENAME MATCHES ({len(failed)})")
            for item in failed:
                self._add_result_row(item, selected_root)

        self.summary_label.setText(f"{len(indexed)} indexed  ·  {len(failed)} failed")
        self.stack.setCurrentIndex(0)

    def _add_section_header(self, text: str) -> None:
        item = QListWidgetItem()
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        lbl = QLabel(text)
        lbl.setObjectName("sectionHeader")
        item.setSizeHint(lbl.sizeHint())
        self.results_list.addItem(item)
        self.results_list.setItemWidget(item, lbl)

    def _add_result_row(self, data: dict, selected_root: str | None) -> None:
        item = QListWidgetItem()
        item.setData(Qt.ItemDataRole.UserRole, data)
        row = ResultRowWidget(data, selected_root=selected_root, parent=self.results_list)
        row.open_requested.connect(self._safe_open)
        row.reveal_requested.connect(reveal_in_explorer)
        row.copy_requested.connect(lambda p: QApplication.clipboard().setText(p))
        row.retry_requested.connect(lambda p: self._bridge.call_action("retry_failed", path=p))
        item.setSizeHint(row.sizeHint())
        self.results_list.addItem(item)
        self.results_list.setItemWidget(item, row)

    def _safe_open(self, path: str) -> None:
        if path and os.path.exists(path):
            open_in_explorer(path)
        else:
            QMessageBox.information(self, "File Not Found", f"Could not find:\n{path}")

    def _selected_result_path(self) -> str | None:
        cur = self.results_list.currentItem()
        if cur is None:
            return None
        data = cur.data(Qt.ItemDataRole.UserRole)
        if not isinstance(data, dict):
            return None
        return str(data.get("path") or "") or None

    def _open_selected_result(self, _item=None) -> None:
        p = self._selected_result_path()
        if p:
            self._safe_open(p)

    def _reveal_selected_result(self) -> None:
        p = self._selected_result_path()
        if p:
            reveal_in_explorer(p)

    def _copy_selected_result(self) -> None:
        p = self._selected_result_path()
        if p:
            QApplication.clipboard().setText(p)

    def _on_action_completed(self, op: str, ok: bool, payload: dict) -> None:
        if op == "reconcile":
            self.statusBar().showMessage(
                "Reconciliation started." if ok else str(payload.get("message") or "Reconcile failed."),
                3000,
            )
            self._bridge.request_status()
        elif op == "retry_failed" and ok:
            self.statusBar().showMessage(
                f"Queued {int(payload.get('retried') or 0)} failed path(s) for retry.",
                3000,
            )

    def _open_setup(self, pending_roots: list[str] | None) -> None:
        dlg = SetupDialog(
            self._bridge,
            pending_migration_roots=pending_roots,
            parent=self,
        )
        res = dlg.exec()
        if res == SetupDialog.DialogCode.Accepted:
            self._bridge.request_status()

    def open_recovery(self) -> None:
        dlg = RecoveryDialog(self._bridge, status=self._status, parent=self)
        dlg.exec()
        self._bridge.request_status()

    def open_diagnostics(self) -> None:
        dlg = DiagnosticsDialog(self._bridge, status=self._status, parent=self)
        dlg.exec()
        self._bridge.request_status()

    def open_settings(self) -> None:
        dlg = SettingsDialog(
            self._settings,
            selected_root=self._status.get("selected_root"),
            parent=self,
        )
        dlg.settings_saved.connect(self._on_settings_saved)
        dlg.relocate_requested.connect(self.open_recovery)
        dlg.exec()

    def _on_settings_saved(self, new_settings: GuiSettings) -> None:
        self._settings = new_settings.normalized()
        save_settings(self._settings, self._settings_path)
        self._apply_theme()
        idx = self.limit_combo.findData(self._settings.default_limit)
        if idx >= 0:
            self.limit_combo.setCurrentIndex(idx)

    def bring_to_front(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self._schedule_next_poll(100)

    def _persist_geometry(self) -> None:
        pos = self.pos()
        updated = GuiSettings(
            theme=self._settings.theme,
            default_limit=self._settings.default_limit,
            close_behavior=self._settings.close_behavior,
            auto_start_daemon=self._settings.auto_start_daemon,
            window_width=self.width(),
            window_height=self.height(),
            window_x=pos.x(),
            window_y=pos.y(),
            last_db_path=str(self._bridge.db_path),
        )
        try:
            save_settings(updated, self._settings_path)
        except OSError:
            pass

    def close_keep_daemon(self) -> None:
        """Close the GUI window only; background daemon stays alive."""
        self._force_quit = True
        self._poll_timer.stop()
        self._persist_geometry()
        self._bridge.detach()
        if self._tray is not None:
            self._tray.hide()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def stop_engine_and_quit(self) -> None:
        """Explicitly stop the daemon process and close the GUI."""
        self._force_quit = True
        self._poll_timer.stop()
        self._persist_geometry()
        self._bridge.request_daemon_shutdown()
        QTimer.singleShot(3000, self._finish_quit)

    def _on_daemon_exited(self, reason: str) -> None:
        if self._force_quit and reason == "explicit_shutdown":
            self._finish_quit()
            return
        if self._exiting_for_daemon:
            return
        self._exiting_for_daemon = True
        self._poll_timer.stop()
        self._debounce_timer.stop()
        self._persist_geometry()

        if reason == "explicit_shutdown" or self._daemon_exit_notice_ms == 0:
            self._finish_quit()
            return

        msg = QMessageBox(self)
        msg.setIcon(QMessageBox.Icon.Information)
        msg.setWindowTitle("Big-one Engine Stopped")
        msg.setText("The Big-one background engine has stopped.\nClosing the GUI window.")
        msg.setStandardButtons(QMessageBox.StandardButton.Ok)
        QTimer.singleShot(self._daemon_exit_notice_ms, msg.accept)
        msg.exec()
        self._finish_quit()

    def _finish_quit(self) -> None:
        self._force_quit = True
        self._bridge.detach()
        app = QApplication.instance()
        if app is not None:
            for w in list(app.topLevelWidgets()):
                if w is not self:
                    try:
                        w.close()
                    except Exception:
                        pass
        if self._tray is not None:
            self._tray.hide()
        if app is not None:
            app.quit()

    def hideEvent(self, event) -> None:
        self._poll_timer.stop()
        super().hideEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._schedule_next_poll(200)

    def closeEvent(self, event) -> None:
        if (
            not self._force_quit
            and not self._exiting_for_daemon
            and self._settings.close_behavior == "tray"
            and self._tray is not None
        ):
            event.ignore()
            self.hide()
            return
        self._force_quit = True
        self._poll_timer.stop()
        self._persist_geometry()
        self._bridge.detach()
        if self._tray is not None:
            self._tray.hide()
        event.accept()
        app = QApplication.instance()
        if app is not None:
            app.quit()
