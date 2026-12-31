from __future__ import annotations

import os

from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from app.gui.viewmodels import describe_validation_reason


class RecoveryDialog(QDialog):
    """Root health, relocation, recovery cancellation, and cleanup retry dialog."""

    def __init__(self, bridge, status: dict | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Big-one — Folder Health & Recovery")
        self.setMinimumWidth(600)
        self._bridge = bridge
        self._status = dict(status or {})

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        self.state_label = QLabel("")
        self.state_label.setStyleSheet("font-size: 18px; font-weight: 700;")
        layout.addWidget(self.state_label)

        info_card = QFrame()
        info_card.setObjectName("card")
        info_l = QVBoxLayout(info_card)
        info_l.setContentsMargins(14, 12, 14, 12)
        info_l.setSpacing(6)

        self.detail_label = QLabel("")
        self.detail_label.setWordWrap(True)
        self.detail_label.setStyleSheet("background: transparent;")
        info_l.addWidget(self.detail_label)

        self.paths_label = QLabel("")
        self.paths_label.setObjectName("mutedLabel")
        self.paths_label.setWordWrap(True)
        self.paths_label.setStyleSheet("background: transparent;")
        info_l.addWidget(self.paths_label)

        layout.addWidget(info_card)

        # Quick state actions row
        quick_row = QHBoxLayout()
        self.recheck_btn = QPushButton("Re-check Now")
        self.recheck_btn.clicked.connect(lambda: self._bridge.call_action("check_health"))
        quick_row.addWidget(self.recheck_btn)

        self.open_btn = QPushButton("Open Current Folder")
        self.open_btn.clicked.connect(self._open_current_folder)
        quick_row.addWidget(self.open_btn)

        self.retry_cleanup_btn = QPushButton("Retry Cleanup")
        self.retry_cleanup_btn.clicked.connect(lambda: self._bridge.call_action("retry_cleanup"))
        quick_row.addWidget(self.retry_cleanup_btn)

        self.cancel_recovery_btn = QPushButton("Cancel Recovery")
        self.cancel_recovery_btn.setObjectName("dangerButton")
        self.cancel_recovery_btn.clicked.connect(self._confirm_cancel_recovery)
        quick_row.addWidget(self.cancel_recovery_btn)

        quick_row.addStretch(1)
        layout.addLayout(quick_row)

        # Select / relocate folder section
        reloc_label = QLabel("Select or Relocate Monitored Folder")
        reloc_label.setStyleSheet("font-weight: 600; margin-top: 8px;")
        layout.addWidget(reloc_label)

        reloc_note = QLabel(
            "Moving to another folder on the same drive reuses your existing index vectors. "
            "Moving to a different drive builds a new index generation and pauses search until ready."
        )
        reloc_note.setObjectName("mutedLabel")
        reloc_note.setWordWrap(True)
        layout.addWidget(reloc_note)

        pick_row = QHBoxLayout()
        self.new_path_edit = QLineEdit()
        self.new_path_edit.setPlaceholderText("Choose replacement folder…")
        pick_row.addWidget(self.new_path_edit, 1)
        browse_btn = QPushButton("Browse…")
        browse_btn.clicked.connect(self._browse)
        pick_row.addWidget(browse_btn)
        layout.addLayout(pick_row)

        self.feedback_label = QLabel("")
        self.feedback_label.setWordWrap(True)
        self.feedback_label.hide()
        layout.addWidget(self.feedback_label)

        footer = QHBoxLayout()
        footer.addStretch(1)
        self.relocate_btn = QPushButton("Apply Folder Change")
        self.relocate_btn.setObjectName("primaryButton")
        self.relocate_btn.clicked.connect(self._apply_relocate)
        footer.addWidget(self.relocate_btn)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        layout.addLayout(footer)

        self._bridge.status_updated.connect(self.update_status)
        self._bridge.action_completed.connect(self._on_action_completed)
        self.update_status(self._status)

    def update_status(self, status: dict) -> None:
        self._status = dict(status or {})
        state = str(self._status.get("recovery_state") or "UNCONFIGURED")
        self.state_label.setText(f"State: {state.replace('_', ' ')}")

        prompt = str(self._status.get("recovery_prompt") or "")
        reason = str(self._status.get("last_health_reason") or "")
        search_msg = str(self._status.get("search_message") or "")
        details: list[str] = []
        if state == "ACTIVE":
            details.append("Your monitored folder is healthy and search is active.")
        elif state == "TEMPORARILY_UNAVAILABLE":
            details.append(
                f"Folder is temporarily unavailable ({reason or 'access issue'}). "
                "Your existing index is preserved and search remains enabled."
            )
        elif state == "RECOVERY_REQUIRED":
            details.append(prompt or f"Root recovery required ({reason or 'missing'}). Search is paused.")
        elif state == "RECOVERING_SAME_VOLUME":
            details.append("Same-volume recovery in progress. Existing vectors are being matched and reused.")
        elif state == "RECOVERING_CROSS_VOLUME":
            details.append(
                "Cross-volume recovery in progress. A new index generation is being built; "
                "your old index stays safe if you cancel."
            )
        elif state == "CLEANING_OBSOLETE":
            cnt = int(self._status.get("pending_cleanup_count") or 0)
            details.append(f"Removing {cnt} obsolete document records before resuming normal search.")
        if search_msg and state != "ACTIVE":
            details.append(search_msg)
        self.detail_label.setText("\n".join(details) or "—")

        selected = self._status.get("selected_root") or "None"
        previous = self._status.get("previous_root") or "None"
        gen = self._status.get("root_generation", 0)
        sgen = self._status.get("searchable_generation", gen)
        self.paths_label.setText(
            f"Current root: {selected}\nPrevious root: {previous}  ·  "
            f"Generation: {gen} (searchable: {sgen})"
        )

        self.recheck_btn.setVisible(state in ("ACTIVE", "TEMPORARILY_UNAVAILABLE"))
        self.open_btn.setEnabled(bool(self._status.get("selected_root")))
        self.retry_cleanup_btn.setVisible(state == "CLEANING_OBSOLETE")
        self.cancel_recovery_btn.setVisible(
            state in ("RECOVERING_SAME_VOLUME", "RECOVERING_CROSS_VOLUME")
        )
        self.relocate_btn.setEnabled(state != "UNCONFIGURED")

    def _browse(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select Replacement Folder")
        if folder:
            self.new_path_edit.setText(folder)

    def _open_current_folder(self) -> None:
        root = self._status.get("selected_root")
        if root and os.path.exists(str(root)):
            os.startfile(str(root))

    def _confirm_cancel_recovery(self) -> None:
        ans = QMessageBox.question(
            self,
            "Cancel Recovery",
            "Cancel the current recovery operation? Any partial cross-volume generation "
            "will be removed and your original index will stay preserved.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self._bridge.call_action("cancel_recovery", reason="user_cancelled")

    def _apply_relocate(self) -> None:
        raw = self.new_path_edit.text().strip()
        if not raw:
            self._show_feedback(describe_validation_reason("missing_path"), error=True)
            return
        state = str(self._status.get("recovery_state") or "")
        initiate_if_active = state in ("ACTIVE", "CLEANING_OBSOLETE")
        if initiate_if_active:
            ans = QMessageBox.warning(
                self,
                "Confirm Folder Relocation",
                f"Relocate monitoring to:\n{raw}\n\n"
                "Big-one will pause watching the old folder and temporarily pause search "
                "while recovery transitions safely.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        self.relocate_btn.setEnabled(False)
        self._bridge.call_action(
            "recover_root",
            path=raw,
            initiate_if_active=initiate_if_active,
        )

    def _show_feedback(self, text: str, *, error: bool = False) -> None:
        color = "#dc2626" if error else "#16a34a"
        self.feedback_label.setStyleSheet(f"color: {color};")
        self.feedback_label.setText(text)
        self.feedback_label.show()

    def _on_action_completed(self, op: str, ok: bool, payload: dict) -> None:
        if op not in ("check_health", "recover_root", "cancel_recovery", "retry_cleanup"):
            return
        if op == "recover_root":
            self.relocate_btn.setEnabled(True)
            if ok:
                mode = "same-volume (reusing vectors)" if payload.get("same_volume") else "cross-volume (rebuilding index)"
                self._show_feedback(f"Recovery started: {mode}.")
            else:
                self._show_feedback(
                    str(payload.get("message") or describe_validation_reason(payload.get("reason"))),
                    error=True,
                )
        elif op == "check_health":
            self._show_feedback(f"Health checked — state is {payload.get('recovery_state')}.")
        elif op == "cancel_recovery":
            self._show_feedback("Recovery cancelled. Original index preserved." if ok else str(payload.get("message")), error=not ok)
        elif op == "retry_cleanup":
            self._show_feedback("Cleanup finished." if ok else "Cleanup still has pending records; try again shortly.", error=not ok)
        self._bridge.request_status()

    def closeEvent(self, event) -> None:
        try:
            self._bridge.status_updated.disconnect(self.update_status)
        except (RuntimeError, TypeError):
            pass
        try:
            self._bridge.action_completed.disconnect(self._on_action_completed)
        except (RuntimeError, TypeError):
            pass
        super().closeEvent(event)

