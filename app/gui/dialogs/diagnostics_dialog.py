from __future__ import annotations

import os

from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app.gui.viewmodels import format_timestamp
from open_files import reveal_in_explorer


class DiagnosticsDialog(QDialog):
    """Failed files, sync actions, live metrics, and operation_journal history."""

    def __init__(self, bridge, status: dict | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Big-one — Failed Files & Diagnostics")
        self.resize(860, 560)
        self._bridge = bridge
        self._status = dict(status or {})
        self._all_failed: list[str] = list(self._status.get("failed_files") or ())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        top_bar = QHBoxLayout()
        title = QLabel("Diagnostics & Sync")
        title.setStyleSheet("font-size: 18px; font-weight: 700;")
        top_bar.addWidget(title)
        top_bar.addStretch(1)

        self.reconcile_btn = QPushButton("Reconcile Now")
        self.reconcile_btn.setObjectName("primaryButton")
        self.reconcile_btn.clicked.connect(lambda: self._bridge.call_action("reconcile"))
        top_bar.addWidget(self.reconcile_btn)

        refresh_btn = QPushButton("Refresh")
        refresh_btn.clicked.connect(self._refresh_all)
        top_bar.addWidget(refresh_btn)
        layout.addLayout(top_bar)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)

        # Tab 1: Failed Files
        failed_tab = QWidget()
        fl = QVBoxLayout(failed_tab)
        f_top = QHBoxLayout()
        self.failed_filter = QLineEdit()
        self.failed_filter.setPlaceholderText("Filter failed paths…")
        self.failed_filter.textChanged.connect(self._populate_failed)
        f_top.addWidget(self.failed_filter, 1)

        retry_all_btn = QPushButton("Retry All Failed")
        retry_all_btn.clicked.connect(lambda: self._bridge.call_action("retry_failed"))
        f_top.addWidget(retry_all_btn)
        fl.addLayout(f_top)

        self.failed_table = QTableWidget(0, 2)
        self.failed_table.setHorizontalHeaderLabels(["File Path", "Actions"])
        self.failed_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.failed_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.failed_table.verticalHeader().setVisible(False)
        self.failed_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        fl.addWidget(self.failed_table, 1)
        self.tabs.addTab(failed_tab, "Failed Files")

        # Tab 2: Live Metrics
        metrics_tab = QWidget()
        ml = QVBoxLayout(metrics_tab)
        self.metrics_form = QFormLayout()
        self.metric_labels: dict[str, QLabel] = {}
        for key, label in (
            ("daemon_pid", "Daemon PID"),
            ("model_state", "Embedding Model"),
            ("recovery_state", "Recovery State"),
            ("generations", "Root / Searchable Generation"),
            ("threads", "Watcher / Worker"),
            ("queues", "Reconcile / Watchdog Queue"),
            ("live_dispatch_held", "Startup Dispatch Gate"),
            ("exhausted_count", "Exhausted Retry Entries"),
            ("active_journal_ops", "Active Journal Ops"),
            ("worker_processed_count", "Worker Processed Count"),
            ("last_reconciled_at", "Last Reconciled"),
            ("last_reconcile_report", "Last Reconcile Report"),
        ):
            val = QLabel("—")
            val.setWordWrap(True)
            self.metric_labels[key] = val
            self.metrics_form.addRow(label, val)
        ml.addLayout(self.metrics_form)
        ml.addStretch(1)
        self.tabs.addTab(metrics_tab, "Engine Metrics")

        # Tab 3: Journal History
        journal_tab = QWidget()
        jl = QVBoxLayout(journal_tab)
        self.journal_table = QTableWidget(0, 6)
        self.journal_table.setHorizontalHeaderLabels(
            ["Op ID", "Kind", "Phase", "Path", "Gen", "Updated"]
        )
        self.journal_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.journal_table.verticalHeader().setVisible(False)
        self.journal_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        jl.addWidget(self.journal_table, 1)
        self.tabs.addTab(journal_tab, "Operation Journal")

        self.info_label = QLabel("")
        self.info_label.setObjectName("mutedLabel")
        layout.addWidget(self.info_label)

        footer = QHBoxLayout()
        footer.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        layout.addLayout(footer)

        self._bridge.status_updated.connect(self.update_status)
        self._bridge.action_completed.connect(self._on_action_completed)
        self.update_status(self._status)
        self._refresh_all()

    def _refresh_all(self) -> None:
        self._bridge.request_status()
        self._bridge.call_action("failed_list")
        self._bridge.call_action("journal_history", limit=50)

    def update_status(self, status: dict) -> None:
        self._status = dict(status or {})
        self._all_failed = list(self._status.get("failed_files") or ())
        self._populate_failed()

        model_str = (
            "Loading…"
            if status.get("model_loading")
            else ("Loaded (single instance)" if status.get("model_loaded") else "Idle (lazy-loaded on first embed/search)")
        )
        self.metric_labels["daemon_pid"].setText(str(status.get("daemon_pid") or "—"))
        self.metric_labels["model_state"].setText(model_str)
        self.metric_labels["recovery_state"].setText(str(status.get("recovery_state") or "—"))
        self.metric_labels["generations"].setText(
            f"{status.get('root_generation', 0)} / {status.get('searchable_generation', 0)}"
        )
        self.metric_labels["threads"].setText(
            f"Watcher={'ON' if status.get('watcher_running') else 'OFF'}  ·  "
            f"Worker={'ON' if status.get('worker_running') else 'OFF'}"
        )
        self.metric_labels["queues"].setText(
            f"reconcile_active={status.get('reconcile_active')} ({status.get('reconcile_pending', 0)} pending)  ·  "
            f"watchdog={status.get('watchdog_pending', 0)} pending / {status.get('watchdog_in_flight', 0)} active"
        )
        self.metric_labels["live_dispatch_held"].setText(
            "HELD (startup catch-up)" if status.get("live_dispatch_held") else "OPEN"
        )
        self.metric_labels["exhausted_count"].setText(str(status.get("exhausted_count", 0)))
        self.metric_labels["active_journal_ops"].setText(str(status.get("active_journal_ops", 0)))
        self.metric_labels["worker_processed_count"].setText(str(status.get("worker_processed_count", 0)))
        self.metric_labels["last_reconciled_at"].setText(format_timestamp(status.get("last_reconciled_at")))
        rep = status.get("last_reconcile_report")
        if isinstance(rep, dict):
            self.metric_labels["last_reconcile_report"].setText(
                f"scope={rep.get('scope')}  scanned={rep.get('scanned_files', 0)}  "
                f"created={rep.get('created', 0)}  modified={rep.get('modified', 0)}  "
                f"deleted={rep.get('deleted', 0)}  renamed={rep.get('renamed', 0)}  "
                f"skipped_errors={rep.get('skipped_errors', 0)}  "
                f"protected={len(rep.get('protected_paths') or ())}"
            )
        else:
            self.metric_labels["last_reconcile_report"].setText("None yet")

    def _populate_failed(self) -> None:
        query = self.failed_filter.text().strip().lower()
        rows = [p for p in self._all_failed if not query or query in str(p).lower()]
        self.failed_table.setRowCount(len(rows))
        for i, path in enumerate(rows):
            self.failed_table.setItem(i, 0, QTableWidgetItem(str(path)))
            wrap = QWidget()
            hl = QHBoxLayout(wrap)
            hl.setContentsMargins(4, 2, 4, 2)
            hl.setSpacing(4)
            btn_retry = QPushButton("Retry")
            btn_retry.clicked.connect(
                lambda _c=False, p=str(path): self._bridge.call_action("retry_failed", path=p)
            )
            btn_rev = QPushButton("Reveal")
            btn_rev.clicked.connect(lambda _c=False, p=str(path): reveal_in_explorer(p))
            btn_cp = QPushButton("Copy")
            btn_cp.clicked.connect(
                lambda _c=False, p=str(path): QApplication.clipboard().setText(p)
            )
            hl.addWidget(btn_retry)
            hl.addWidget(btn_rev)
            hl.addWidget(btn_cp)
            self.failed_table.setCellWidget(i, 1, wrap)
        self.tabs.setTabText(0, f"Failed Files ({len(self._all_failed)})")

    def _populate_journal(self, entries: list[dict]) -> None:
        self.journal_table.setRowCount(len(entries))
        for i, row in enumerate(entries):
            self.journal_table.setItem(i, 0, QTableWidgetItem(str(row.get("op_id") or "")))
            self.journal_table.setItem(i, 1, QTableWidgetItem(str(row.get("op_type") or "")))
            self.journal_table.setItem(i, 2, QTableWidgetItem(str(row.get("phase") or "")))
            path_val = str(row.get("target_path") or row.get("source_path") or "")
            self.journal_table.setItem(i, 3, QTableWidgetItem(path_val))
            self.journal_table.setItem(i, 4, QTableWidgetItem(str(row.get("root_generation") or "")))
            self.journal_table.setItem(i, 5, QTableWidgetItem(format_timestamp(row.get("updated_at"))))

    def _on_action_completed(self, op: str, ok: bool, payload: dict) -> None:
        if op == "failed_list" and ok:
            self._all_failed = list(payload.get("failed_files") or ())
            self._populate_failed()
        elif op == "journal_history" and ok:
            self._populate_journal(list(payload.get("entries") or ()))
        elif op == "retry_failed":
            if ok:
                cnt = int(payload.get("retried") or 0)
                self.info_label.setText(f"Queued {cnt} failed entries for retry.")
            else:
                self.info_label.setText(str(payload.get("message") or "Retry failed."))
            self._bridge.request_status()
        elif op == "reconcile":
            self.info_label.setText(
                "Reconciliation started in background." if ok else str(payload.get("message") or "Reconcile failed.")
            )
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

