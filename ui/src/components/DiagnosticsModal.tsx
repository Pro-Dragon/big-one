import { useEffect, useState } from "react";
import {
  getFailedList,
  getJournalHistory,
  revealFile,
  retryFailed,
  triggerReconcile,
} from "../api";
import { formatTimestamp, type DaemonStatus, type JournalEntry } from "../types";

interface DiagnosticsModalProps {
  status: DaemonStatus;
  onRefresh: () => void;
  onClose: () => void;
}

export function DiagnosticsModal({ status, onRefresh, onClose }: DiagnosticsModalProps) {
  const [tab, setTab] = useState<"failed" | "metrics" | "journal">("failed");
  const [failed, setFailed] = useState<string[]>(status.failed_files ?? []);
  const [filter, setFilter] = useState("");
  const [journal, setJournal] = useState<JournalEntry[]>([]);
  const [notice, setNotice] = useState("");

  async function refreshAll() {
    onRefresh();
    try {
      const [fl, jh] = await Promise.all([getFailedList(), getJournalHistory(50)]);
      if (fl.ok && fl.failed_files) setFailed(fl.failed_files);
      if (jh.ok && jh.entries) setJournal(jh.entries);
    } catch (err) {
      setNotice(String(err));
    }
  }

  useEffect(() => {
    void refreshAll();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Keep failed list synchronized with live status polling updates.
  useEffect(() => {
    if (status.failed_files) {
      setFailed(status.failed_files);
    }
  }, [status.failed_files]);

  const visibleFailed = failed.filter(
    (p) => !filter.trim() || p.toLowerCase().includes(filter.trim().toLowerCase()),
  );
  const report = status.last_reconcile_report;

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div
        className="modal"
        style={{ height: "min(600px, 90vh)" }}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="modal-header">
          <div>
            <h2>Diagnostics &amp; Sync</h2>
            <p className="modal-subtitle">
              Inspect failed files, live engine telemetry, and durable operation journal.
            </p>
          </div>
          <div className="row">
            <button
              className="primary btn-sm"
              onClick={async () => {
                try {
                  const res = await triggerReconcile();
                  setNotice(
                    res.ok
                      ? "Reconciliation started in background."
                      : String(res.message || res.error || "Could not start reconciliation."),
                  );
                  onRefresh();
                } catch (err) {
                  setNotice(String(err));
                }
              }}
            >
              Reconcile Now
            </button>
            <button className="btn-sm" onClick={refreshAll}>
              Refresh
            </button>
          </div>
        </div>

        <div className="modal-tabs">
          <button
            className={`pill ${tab === "failed" ? "active" : ""}`}
            onClick={() => setTab("failed")}
          >
            Failed Files ({failed.length})
          </button>
          <button
            className={`pill ${tab === "metrics" ? "active" : ""}`}
            onClick={() => setTab("metrics")}
          >
            Engine Metrics
          </button>
          <button
            className={`pill ${tab === "journal" ? "active" : ""}`}
            onClick={() => setTab("journal")}
          >
            Operation Journal ({journal.length})
          </button>
        </div>

        <div className="modal-body">
          {tab === "failed" && (
            <>
              <div className="row">
                <input
                  type="text"
                  className="spacer"
                  value={filter}
                  onChange={(e) => setFilter(e.target.value)}
                  placeholder="Filter failed paths…"
                />
                <button
                  onClick={async () => {
                    try {
                      const res = await retryFailed();
                      setNotice(
                        res.ok
                          ? `Queued ${res.retried ?? 0} failed path(s) for retry.`
                          : String(res.message || "Could not queue retries."),
                      );
                      void refreshAll();
                    } catch (err) {
                      setNotice(String(err));
                    }
                  }}
                >
                  Retry All Failed
                </button>
              </div>
              <div className="table-card">
                <table>
                  <thead>
                    <tr>
                      <th>File Path</th>
                      <th style={{ width: 205 }}>Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {visibleFailed.length === 0 ? (
                      <tr>
                        <td colSpan={2} className="muted">
                          No failed files.
                        </td>
                      </tr>
                    ) : (
                      visibleFailed.map((p) => (
                        <tr key={p}>
                          <td className="mono" style={{ wordBreak: "break-all" }}>
                            {p}
                          </td>
                          <td>
                            <div className="row" style={{ gap: 6 }}>
                              <button
                                className="btn-sm"
                                onClick={async () => {
                                  try {
                                    const res = await retryFailed(p);
                                    setNotice(
                                      res.ok
                                        ? `Queued ${res.retried ?? 0} retry for file.`
                                        : String(res.message || "Could not queue retry."),
                                    );
                                    void refreshAll();
                                  } catch (err) {
                                    setNotice(String(err));
                                  }
                                }}
                              >
                                Retry
                              </button>
                              <button
                                className="btn-sm"
                                onClick={() =>
                                  void revealFile(p).catch((e) => setNotice(String(e)))
                                }
                              >
                                Reveal
                              </button>
                              <button
                                className="btn-sm"
                                onClick={async () => {
                                  try {
                                    await navigator.clipboard.writeText(p);
                                    setNotice("Copied path to clipboard.");
                                  } catch (err) {
                                    setNotice(String(err));
                                  }
                                }}
                              >
                                Copy
                              </button>
                            </div>
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </>
          )}

          {tab === "metrics" && (
            <div className="card metrics-grid">
              <div className="metric-item">
                <span className="metric-label">Daemon PID</span>
                <span className="metric-value mono">{status.daemon_pid ?? "—"}</span>
              </div>
              <div className="metric-item">
                <span className="metric-label">Embedding Model</span>
                <span className="metric-value">
                  {status.model_loading
                    ? "Loading…"
                    : status.model_loaded
                      ? "Loaded (single daemon instance)"
                      : "Idle (cold until warmup/search)"}
                </span>
              </div>
              <div className="metric-item">
                <span className="metric-label">Recovery State</span>
                <span className="metric-value mono">{status.recovery_state ?? "—"}</span>
              </div>
              <div className="metric-item">
                <span className="metric-label">Generations</span>
                <span className="metric-value mono">
                  root={status.root_generation ?? 0} / searchable=
                  {status.searchable_generation ?? 0}
                </span>
              </div>
              <div className="metric-item">
                <span className="metric-label">Threads</span>
                <span className="metric-value mono">
                  Watcher={status.watcher_running ? "ON" : "OFF"} · Worker=
                  {status.worker_running ? "ON" : "OFF"}
                </span>
              </div>
              <div className="metric-item">
                <span className="metric-label">Queues</span>
                <span className="metric-value mono">
                  reconcile_active={String(Boolean(status.reconcile_active))} (
                  {status.reconcile_pending ?? 0} pending) · watchdog=
                  {status.watchdog_pending ?? 0} pending / {status.watchdog_in_flight ?? 0} active
                </span>
              </div>
              <div className="metric-item">
                <span className="metric-label">Startup Dispatch Gate</span>
                <span className="metric-value mono">
                  {status.live_dispatch_held ? "HELD (startup catch-up)" : "OPEN"}
                </span>
              </div>
              <div className="metric-item">
                <span className="metric-label">Exhausted Entries</span>
                <span className="metric-value mono">{status.exhausted_count ?? 0}</span>
              </div>
              <div className="metric-item">
                <span className="metric-label">Active Journal Ops</span>
                <span className="metric-value mono">{status.active_journal_ops ?? 0}</span>
              </div>
              <div className="metric-item">
                <span className="metric-label">Processed Count</span>
                <span className="metric-value mono">{status.worker_processed_count ?? 0}</span>
              </div>
              <div className="metric-item span-2">
                <span className="metric-label">Current File</span>
                <span className="metric-value mono">
                  {status.current_file
                    ? `${status.current_file}${
                        status.current_chunk_total != null && status.current_chunk_total > 0
                          ? ` (${status.current_chunk_done ?? 0}/${status.current_chunk_total} chunks)`
                          : ""
                      }`
                    : "—"}
                </span>
              </div>
              <div className="metric-item">
                <span className="metric-label">Last Reconciled</span>
                <span className="metric-value mono">
                  {formatTimestamp(status.last_reconciled_at)}
                </span>
              </div>
              <div className="metric-item span-2" style={{ borderBottom: "none", paddingBottom: 0 }}>
                <span className="metric-label">Last Reconcile Report</span>
                <span className="metric-value mono">
                  {report
                    ? `scope=${report.scope} · scanned=${report.scanned_files ?? 0} · created=${report.created ?? 0} · modified=${report.modified ?? 0} · deleted=${report.deleted ?? 0} · renamed=${report.renamed ?? 0} · skipped_errors=${report.skipped_errors ?? 0} · protected=${report.protected_paths?.length ?? 0}`
                    : "None yet"}
                </span>
              </div>
            </div>
          )}

          {tab === "journal" && (
            <div className="table-card">
              <table>
                <thead>
                  <tr>
                    <th>Op ID</th>
                    <th>Type</th>
                    <th>Phase</th>
                    <th>Target / Source Path</th>
                    <th>Staged / Superseded</th>
                    <th>Gen</th>
                    <th>Updated</th>
                  </tr>
                </thead>
                <tbody>
                  {journal.length === 0 ? (
                    <tr>
                      <td colSpan={7} className="muted">
                        No journal entries.
                      </td>
                    </tr>
                  ) : (
                    journal.map((entry, idx) => {
                      const phase = entry.phase ?? "";
                      const phaseTone =
                        phase === "DONE"
                          ? "ok"
                          : phase === "ROLLED_BACK"
                            ? "warn"
                            : "info";
                      const staged =
                        entry.staged_doc_id != null ? `new=${entry.staged_doc_id}` : "";
                      const superseded =
                        entry.superseded_doc_ids && entry.superseded_doc_ids.length > 0
                          ? `old=[${entry.superseded_doc_ids.join(",")}]`
                          : "";
                      const docRefs = [staged, superseded].filter(Boolean).join(" · ") || "—";
                      return (
                        <tr
                          key={String(entry.op_id ?? idx)}
                          title={entry.last_error || undefined}
                        >
                          <td className="mono">{String(entry.op_id ?? "")}</td>
                          <td className="mono">{entry.op_type ?? ""}</td>
                          <td>
                            <span className={`badge ${phaseTone}`}>{phase || "—"}</span>
                          </td>
                          <td className="mono" style={{ wordBreak: "break-all" }}>
                            <div>{entry.target_path || entry.source_path || ""}</div>
                            {entry.last_error && (
                              <div
                                style={{
                                  fontSize: 11,
                                  color: "var(--err-fg)",
                                  marginTop: 2,
                                }}
                              >
                                {entry.last_error}
                              </div>
                            )}
                          </td>
                          <td className="mono" style={{ whiteSpace: "nowrap" }}>
                            {docRefs}
                          </td>
                          <td className="mono">{entry.root_generation ?? ""}</td>
                          <td className="mono" style={{ whiteSpace: "nowrap" }}>
                            {formatTimestamp(entry.updated_at)}
                          </td>
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            </div>
          )}
        </div>

        <div className="modal-footer">
          <span className="muted spacer">{notice}</span>
          <button className="btn-sm" onClick={onClose}>
            Close
          </button>
        </div>
      </div>
    </div>
  );
}
