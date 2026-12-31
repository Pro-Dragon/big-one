from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from app.gui.viewmodels import badge_for_status

_TONE_COLORS = {
    "ok": "#16a34a",
    "info": "#2563eb",
    "warn": "#d97706",
    "error": "#dc2626",
    "muted": "#64748b",
}


def build_state_icon(tone: str = "info") -> QIcon:
    color = QColor(_TONE_COLORS.get(tone, "#2563eb"))
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(color)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(6, 6, 52, 52, 14, 14)
    painter.setPen(QColor("#ffffff"))
    font = painter.font()
    font.setBold(True)
    font.setPointSize(26)
    painter.setFont(font)
    painter.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "B")
    painter.end()
    return QIcon(pm)


class BigOneTray(QSystemTrayIcon):
    """Quick-access system tray icon separating GUI close from daemon stop."""

    open_requested = Signal()
    reconcile_requested = Signal()
    diagnostics_requested = Signal()
    settings_requested = Signal()
    close_gui_requested = Signal()
    stop_engine_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(build_state_icon("muted"), parent)
        self.setToolTip("Big-one — Connecting…")

        menu = QMenu()
        a_open = menu.addAction("Open Big-one")
        a_open.triggered.connect(self.open_requested.emit)

        menu.addSeparator()
        a_rec = menu.addAction("Reconcile Now")
        a_rec.triggered.connect(self.reconcile_requested.emit)

        a_diag = menu.addAction("Failed Files & Diagnostics…")
        a_diag.triggered.connect(self.diagnostics_requested.emit)

        a_set = menu.addAction("Settings…")
        a_set.triggered.connect(self.settings_requested.emit)

        menu.addSeparator()
        a_close = menu.addAction("Close Window (Keep Engine Running)")
        a_close.triggered.connect(self.close_gui_requested.emit)

        a_stop = menu.addAction("Stop Engine & Quit")
        a_stop.triggered.connect(self.stop_engine_requested.emit)

        self.setContextMenu(menu)
        self.activated.connect(self._on_activated)

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.open_requested.emit()

    def update_status(self, status: dict) -> None:
        badge = badge_for_status(status)
        self.setIcon(build_state_icon(badge.tone))
        docs = int(status.get("indexed_documents") or 0)
        self.setToolTip(f"Big-one — {badge.label} ({docs} docs)")

