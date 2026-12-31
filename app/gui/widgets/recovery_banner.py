from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton


class RecoveryBanner(QFrame):
    """Contextual non-intrusive top banner for model load, startup catch-up, and health alerts."""

    action_clicked = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("bannerInfo")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(10)

        self.message_label = QLabel("")
        self.message_label.setWordWrap(True)
        layout.addWidget(self.message_label, 1)

        self.action_btn = QPushButton("")
        self.action_btn.clicked.connect(self._on_clicked)
        self.action_btn.hide()
        layout.addWidget(self.action_btn)

        self._action_key = ""
        self.hide()

    def _on_clicked(self) -> None:
        if self._action_key:
            self.action_clicked.emit(self._action_key)

    def set_banner(
        self,
        *,
        tone: str,
        message: str,
        action_text: str | None = None,
        action_key: str = "",
    ) -> None:
        obj = {"warn": "bannerWarn", "error": "bannerError"}.get(tone, "bannerInfo")
        if self.objectName() != obj:
            self.setObjectName(obj)
            self.style().unpolish(self)
            self.style().polish(self)
        self.message_label.setText(message)
        self._action_key = action_key
        if action_text and action_key:
            self.action_btn.setText(action_text)
            self.action_btn.show()
        else:
            self.action_btn.hide()
        self.show()

    def clear(self) -> None:
        self._action_key = ""
        self.hide()

