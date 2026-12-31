from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from app.config import PROJECT_ROOT
from app.gui.settings_store import GuiSettings, VALID_LIMITS

_TASK_NAME = "BigOneUserMonitor"


def _query_logon_task() -> bool:
    if os.name != "nt":
        return False
    proc = subprocess.run(
        ["schtasks.exe", "/Query", "/TN", _TASK_NAME],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def _set_logon_task(enabled: bool) -> tuple[bool, str]:
    if os.name != "nt":
        return False, "Windows Task Scheduler is only available on Windows."
    if not enabled:
        proc = subprocess.run(
            ["schtasks.exe", "/Delete", "/TN", _TASK_NAME, "/F"],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0, (proc.stdout or proc.stderr).strip()

    venv_dir = PROJECT_ROOT / ".venv" / "Scripts"
    py_exe = venv_dir / "pythonw.exe"
    if not py_exe.exists():
        py_exe = venv_dir / "python.exe"
    if not py_exe.exists():
        py_exe = Path(sys.executable)
    script = PROJECT_ROOT / "app" / "monitoring" / "background.py"
    task_run = f'"{py_exe}" "{script}" run'
    proc = subprocess.run(
        [
            "schtasks.exe",
            "/Create",
            "/TN",
            _TASK_NAME,
            "/TR",
            task_run,
            "/SC",
            "ONLOGON",
            "/RL",
            "LIMITED",
            "/F",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0, (proc.stdout or proc.stderr).strip()


class SettingsDialog(QDialog):
    """GUI preferences, Windows logon startup task, and privacy info."""

    settings_saved = Signal(object)
    relocate_requested = Signal()

    def __init__(self, settings: GuiSettings, selected_root: str | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Big-one — Settings")
        self.setMinimumWidth(520)
        self._settings = settings.normalized()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(10)

        root_row = QHBoxLayout()
        root_lbl = QLabel(selected_root or "Not configured")
        root_lbl.setObjectName("mutedLabel")
        root_lbl.setWordWrap(True)
        root_row.addWidget(root_lbl, 1)
        reloc_btn = QPushButton("Relocate…")
        reloc_btn.clicked.connect(self._open_relocate)
        root_row.addWidget(reloc_btn)
        form.addRow("Monitored Folder", root_row)

        self.theme_combo = QComboBox()
        for key, label in (("system", "System"), ("light", "Light"), ("dark", "Dark")):
            self.theme_combo.addItem(label, key)
        idx = self.theme_combo.findData(self._settings.theme)
        self.theme_combo.setCurrentIndex(max(0, idx))
        form.addRow("Theme", self.theme_combo)

        self.limit_combo = QComboBox()
        for lim in VALID_LIMITS:
            self.limit_combo.addItem(f"{lim} results", lim)
        l_idx = self.limit_combo.findData(self._settings.default_limit)
        self.limit_combo.setCurrentIndex(max(0, l_idx))
        form.addRow("Default Search Limit", self.limit_combo)

        self.close_combo = QComboBox()
        self.close_combo.addItem("Close GUI (Engine keeps running)", "close")
        self.close_combo.addItem("Minimize to system tray", "tray")
        c_idx = self.close_combo.findData(self._settings.close_behavior)
        self.close_combo.setCurrentIndex(max(0, c_idx))
        form.addRow("Window Close Button", self.close_combo)

        self.auto_start_cb = QCheckBox("Automatically start background engine if stopped when GUI opens")
        self.auto_start_cb.setChecked(self._settings.auto_start_daemon)
        form.addRow("Engine Launch", self.auto_start_cb)

        self._initial_logon = _query_logon_task()
        self.logon_cb = QCheckBox("Run background engine at Windows logon (BigOneUserMonitor)")
        self.logon_cb.setChecked(self._initial_logon)
        form.addRow("Windows Startup", self.logon_cb)

        layout.addLayout(form)

        priv = QFrame()
        priv.setObjectName("card")
        pl = QVBoxLayout(priv)
        pl.setContentsMargins(14, 10, 14, 10)
        p_title = QLabel("Offline & Privacy Architecture")
        p_title.setStyleSheet("font-weight: 600; background: transparent;")
        pl.addWidget(p_title)
        p_body = QLabel(
            "All indexing, embeddings (single all-MiniLM-L6-v2 instance inside the daemon), "
            "SQLite BM25, and LanceDB vectors stay strictly on your PC. "
            "Closing this window keeps the background engine running."
        )
        p_body.setObjectName("mutedLabel")
        p_body.setStyleSheet("background: transparent;")
        p_body.setWordWrap(True)
        pl.addWidget(p_body)
        layout.addWidget(priv)

        footer = QHBoxLayout()
        footer.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        footer.addWidget(cancel_btn)

        save_btn = QPushButton("Save Settings")
        save_btn.setObjectName("primaryButton")
        save_btn.clicked.connect(self._save)
        footer.addWidget(save_btn)
        layout.addLayout(footer)

    def _open_relocate(self) -> None:
        self.relocate_requested.emit()
        self.reject()

    def _save(self) -> None:
        want_logon = self.logon_cb.isChecked()
        if want_logon != self._initial_logon:
            ok, msg = _set_logon_task(want_logon)
            if not ok:
                QMessageBox.warning(
                    self,
                    "Startup Task Error",
                    f"Could not update Windows logon task:\n{msg}",
                )
                return

        updated = GuiSettings(
            theme=str(self.theme_combo.currentData()),
            default_limit=int(self.limit_combo.currentData()),
            close_behavior=str(self.close_combo.currentData()),
            auto_start_daemon=self.auto_start_cb.isChecked(),
            window_width=self._settings.window_width,
            window_height=self._settings.window_height,
            window_x=self._settings.window_x,
            window_y=self._settings.window_y,
            last_db_path=self._settings.last_db_path,
        ).normalized()
        self.settings_saved.emit(updated)
        self.accept()

