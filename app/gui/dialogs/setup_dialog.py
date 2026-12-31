from __future__ import annotations

from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QVBoxLayout,
)

from app.gui.viewmodels import describe_validation_reason


class SetupDialog(QDialog):
    """First-time single parent folder picker (and legacy migration notice)."""

    def __init__(
        self,
        bridge,
        *,
        pending_migration_roots: list[str] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Big-one — Choose Folder to Index")
        self.setMinimumWidth(560)
        self._bridge = bridge
        self._pending_migration_roots = list(pending_migration_roots or ())
        self._waiting = False

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.setContentsMargins(20, 20, 20, 20)

        title = QLabel(
            "Resolve Legacy Folders"
            if self._pending_migration_roots
            else "Welcome to Big-one"
        )
        title.setStyleSheet("font-size: 20px; font-weight: 700;")
        layout.addWidget(title)

        if self._pending_migration_roots:
            desc = QLabel(
                "Older data contains multiple non-nested folders. Big-one preserves your existing "
                "records and now monitors exactly one parent folder. Choose the folder to keep "
                "via recovery or CLI:"
            )
            desc.setWordWrap(True)
            layout.addWidget(desc)
            roots_list = QListWidget()
            roots_list.addItems(self._pending_migration_roots)
            roots_list.setMaximumHeight(120)
            layout.addWidget(roots_list)
        else:
            desc = QLabel(
                "Select one parent folder on your PC. Big-one indexes files offline and privately — "
                "nothing leaves your computer."
            )
            desc.setWordWrap(True)
            layout.addWidget(desc)

        card = QFrame()
        card.setObjectName("card")
        card_l = QVBoxLayout(card)
        card_l.setContentsMargins(14, 12, 14, 12)
        card_l.setSpacing(4)
        for line in (
            "Supported files:  .pdf,  .docx,  .txt,  .md",
            "Automatically ignored:  Office ~$ lock files, dot-folders, .git, node_modules, symlinks & junctions",
            "Privacy:  Local SQLite + LanceDB only. No cloud upload, no stored text snippets.",
        ):
            lbl = QLabel(line)
            lbl.setObjectName("mutedLabel")
            lbl.setStyleSheet("background: transparent;")
            lbl.setWordWrap(True)
            card_l.addWidget(lbl)
        layout.addWidget(card)

        pick_row = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText(r"e.g. C:\Users\You\Documents")
        pick_row.addWidget(self.path_edit, 1)

        browse_btn = QPushButton("Browse…")
        browse_btn.clicked.connect(self._browse)
        pick_row.addWidget(browse_btn)
        layout.addLayout(pick_row)

        self.error_label = QLabel("")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet("color: #dc2626;")
        self.error_label.hide()
        layout.addWidget(self.error_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        self.cancel_btn = QPushButton("Close Window" if self._pending_migration_roots else "Quit")
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.cancel_btn)

        self.submit_btn = QPushButton("Start Indexing")
        self.submit_btn.setObjectName("primaryButton")
        self.submit_btn.clicked.connect(self._submit)
        self.submit_btn.setEnabled(not bool(self._pending_migration_roots))
        btn_row.addWidget(self.submit_btn)
        layout.addLayout(btn_row)

        self._bridge.action_completed.connect(self._on_action_completed)

    def _browse(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select Folder to Index")
        if folder:
            self.path_edit.setText(folder)
            self.error_label.hide()

    def _submit(self) -> None:
        raw = self.path_edit.text().strip()
        if not raw:
            self._show_error(describe_validation_reason("missing_path"))
            return
        self._waiting = True
        self.submit_btn.setEnabled(False)
        self.error_label.hide()
        self._bridge.call_action("setup", path=raw)

    def _show_error(self, msg: str) -> None:
        self.error_label.setText(msg)
        self.error_label.show()

    def _on_action_completed(self, op: str, ok: bool, payload: dict) -> None:
        if not self._waiting or op != "setup":
            return
        self._waiting = False
        self.submit_btn.setEnabled(True)
        if ok and payload.get("valid"):
            self.accept()
        else:
            reason = payload.get("reason") or payload.get("error")
            self._show_error(
                str(payload.get("message") or describe_validation_reason(reason))
            )

    def closeEvent(self, event) -> None:
        try:
            self._bridge.action_completed.disconnect(self._on_action_completed)
        except (RuntimeError, TypeError):
            pass
        super().closeEvent(event)

