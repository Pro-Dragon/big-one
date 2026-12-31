from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.gui.viewmodels import (
    display_relative_path,
    format_file_size,
    format_timestamp,
)


class ResultRowWidget(QWidget):
    """Rich card row for a single indexed or failed-file search match."""

    open_requested = Signal(str)
    reveal_requested = Signal(str)
    copy_requested = Signal(str)
    retry_requested = Signal(str)

    def __init__(self, item: dict, selected_root: str | None = None, parent=None):
        super().__init__(parent)
        self.item = dict(item)
        self.path = str(item.get("path") or "")
        is_failed = bool(item.get("is_failed"))

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(3)

        top = QHBoxLayout()
        top.setSpacing(8)

        ext = str(item.get("extension") or "").lstrip(".").upper() or "FILE"
        ext_badge = QLabel("FAILED" if is_failed else ext)
        ext_badge.setProperty("badgeTone", "warn" if is_failed else "info")
        top.addWidget(ext_badge)

        title = QLabel(str(item.get("title") or self.path))
        title.setStyleSheet("font-weight: 600; font-size: 14px; background: transparent;")
        title.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        top.addWidget(title, 1)

        if not is_failed and item.get("score") is not None:
            score_lbl = QLabel(f"score {float(item['score']):.4f}")
            score_lbl.setObjectName("mutedLabel")
            score_lbl.setStyleSheet("background: transparent;")
            top.addWidget(score_lbl)

        btn_open = QPushButton("Open")
        btn_open.clicked.connect(lambda: self.open_requested.emit(self.path))
        top.addWidget(btn_open)

        btn_reveal = QPushButton("Reveal")
        btn_reveal.clicked.connect(lambda: self.reveal_requested.emit(self.path))
        top.addWidget(btn_reveal)

        btn_copy = QPushButton("Copy")
        btn_copy.clicked.connect(lambda: self.copy_requested.emit(self.path))
        top.addWidget(btn_copy)

        if is_failed:
            btn_retry = QPushButton("Retry")
            btn_retry.clicked.connect(lambda: self.retry_requested.emit(self.path))
            top.addWidget(btn_retry)

        outer.addLayout(top)

        rel = display_relative_path(self.path, selected_root)
        path_lbl = QLabel(rel)
        path_lbl.setObjectName("mutedLabel")
        path_lbl.setStyleSheet("background: transparent;")
        path_lbl.setToolTip(self.path)
        outer.addWidget(path_lbl)

        if is_failed:
            meta_text = "Filename-only match — this file could not be fully indexed yet."
        else:
            meta_text = (
                f"{format_file_size(item.get('size'))}  ·  "
                f"Modified {format_timestamp(item.get('modified_time'))}"
            )
        meta_lbl = QLabel(meta_text)
        meta_lbl.setObjectName("mutedLabel")
        meta_lbl.setStyleSheet("background: transparent; font-size: 11px;")
        outer.addWidget(meta_lbl)

