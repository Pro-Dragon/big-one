from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QStatusBar

from app.gui.viewmodels import badge_for_status, format_status_metrics, format_timestamp


class BigOneStatusBar(QStatusBar):
    """Compact status bar showing monitored root, state badge, and live metrics."""

    root_clicked = Signal()
    failed_clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSizeGripEnabled(True)

        self.badge_label = QLabel("CONNECTING")
        self.badge_label.setProperty("badgeTone", "muted")

        self.root_button = QPushButton("No folder selected")
        self.root_button.setFlat(True)
        self.root_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.root_button.clicked.connect(self.root_clicked.emit)

        self.metrics_label = QLabel("")
        self.metrics_label.setObjectName("mutedLabel")

        self.current_file_label = QLabel("")
        self.current_file_label.setObjectName("mutedLabel")
        self.current_file_label.setMaximumWidth(240)

        self.failed_button = QPushButton("0 failed")
        self.failed_button.setFlat(True)
        self.failed_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.failed_button.clicked.connect(self.failed_clicked.emit)
        self.failed_button.hide()

        self.addWidget(self.badge_label)
        self.addWidget(self.root_button)
        self.addWidget(self.current_file_label, 1)
        self.addPermanentWidget(self.failed_button)
        self.addPermanentWidget(self.metrics_label)

    def update_status(self, status: dict) -> None:
        badge = badge_for_status(status)
        self.badge_label.setText(badge.label)
        self.badge_label.setProperty("badgeTone", badge.tone)
        self.badge_label.style().unpolish(self.badge_label)
        self.badge_label.style().polish(self.badge_label)

        root = status.get("selected_root")
        self.root_button.setText(str(root) if root else "Select folder…")
        self.root_button.setToolTip(
            f"Last reconciled: {format_timestamp(status.get('last_reconciled_at'))}"
        )

        cur_file = status.get("current_file")
        if cur_file:
            import os

            self.current_file_label.setText(f"Indexing: {os.path.basename(str(cur_file))}")
            self.current_file_label.setToolTip(str(cur_file))
        elif status.get("model_loading"):
            self.current_file_label.setText("Loading local model…")
        else:
            self.current_file_label.setText("")
            self.current_file_label.setToolTip("")

        failed_count = len(status.get("failed_files") or ())
        if failed_count > 0:
            self.failed_button.setText(f"{failed_count} failed")
            self.failed_button.show()
        else:
            self.failed_button.hide()

        self.metrics_label.setText(format_status_metrics(status))

