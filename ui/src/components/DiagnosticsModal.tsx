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
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <div className="row">
          <h2>Diagnostics &amp; Sync</h2>
          <span className="spacer" />
          <button
            className="primary"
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
          <button onClick={refreshAll}>Refresh</button>
        </div>

        <div className="tabs">
          <button className={`pill ${tab === "failed" ? "active" : ""}`} onClick={() => setTab("failed")}>
            Failed Files ({failed.length})
          </button>
          <button className={`pill ${tab === "metrics" ? "active" : ""}`} onClick={() => setTab("metrics")}>
            Engine Metrics
          </button>
          <button className={`pill ${tab === "journal" ? "active" : ""}`} onClick={() => setTab("journal")}>
            Operation Journal
          </button>
        </div>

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
            <table>
              <thead>
                <tr>
                  <th>File Path</th>
                  <th style={{ width: 210 }}>Actions</th>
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
                      <td style={{ wordBreak: "break-all" }}>{p}</td>
                      <td>
                        <div className="row">
                          <button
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
                            onClick={() => void revealFile(p).catch((e) => setNotice(String(e)))}
                          >
                            Reveal
                          </button>
                          <button onClick={() => void navigator.clipboard.writeText(p)}>Copy</button>
                        </div>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </>
        )}

        {tab === "metrics" && (
          <div className="card form-grid">
            <span className="muted">Daemon PID</span>
            <span>{status.daemon_pid ?? "—"}</span>
            <span className="muted">Embedding Model</span>
            <span>
              {status.model_loading
                ? "Loading…"
                : status.model_loaded
                  ? "Loaded (single daemon instance)"
                  : "Idle (lazy-loaded on first embed/search)"}
            </span>
            <span className="muted">Recovery State</span>
            <span>{status.recovery_state ?? "—"}</span>
            <span className="muted">Generations</span>
            <span>
              root={status.root_generation ?? 0} / searchable={status.searchable_generation ?? 0}
            </span>
            <span className="muted">Threads</span>
            <span>
              Watcher={status.watcher_running ? "ON" : "OFF"} · Worker=
              {status.worker_running ? "ON" : "OFF"}
            </span>
            <span className="muted">Queues</span>
            <span>
              reconcile_active={String(Boolean(status.reconcile_active))} ({status.reconcile_pending ?? 0} pending)
              · watchdog={status.watchdog_pending ?? 0} pending / {status.watchdog_in_flight ?? 0} active
            </span>
            <span className="muted">Startup Dispatch Gate</span>
            <span>{status.live_dispatch_held ? "HELD (startup catch-up)" : "OPEN"}</span>
            <span className="muted">Exhausted Entries</span>
            <span>{status.exhausted_count ?? 0}</span>
            <span className="muted">Active Journal Ops</span>
            <span>{status.active_journal_ops ?? 0}</span>
            <span className="muted">Processed Count</span>
            <span>{status.worker_processed_count ?? 0}</span>
            <span className="muted">Current File</span>
            <span style={{ wordBreak: "break-all" }}>
              {status.current_file
                ? `${status.current_file}${
                    status.current_chunk_total != null && status.current_chunk_total > 0
                      ? ` (${status.current_chunk_done ?? 0}/${status.current_chunk_total} chunks)`
                      : ""
                  }`
                : "—"}
            </span>
            <span className="muted">Last Reconciled</span>
            <span>{formatTimestamp(status.last_reconciled_at)}</span>
            <span className="muted">Last Reconcile Report</span>
            <span>
              {report
                ? `scope=${report.scope} · scanned=${report.scanned_files ?? 0} · created=${report.created ?? 0} · modified=${report.modified ?? 0} · deleted=${report.deleted ?? 0} · renamed=${report.renamed ?? 0} · skipped_errors=${report.skipped_errors ?? 0} · protected=${report.protected_paths?.length ?? 0}`
                : "None yet"}
            </span>
          </div>
        )}

        {tab === "journal" && (
          <div style={{ overflowX: "auto" }}>
            <table>
              <thead>
                <tr>
                  <th>Op ID</th>
                  <th>Type</th>
                  <th>Phase</th>
                  <th>Path</th>
                  <th>Gen</th>
                  <th>Updated</th>
                </tr>
              </thead>
              <tbody>
                {journal.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="muted">
                      No journal entries.
                    </td>
                  </tr>
                ) : (
                  journal.map((entry, idx) => (
                    <tr key={String(entry.op_id ?? idx)} title={entry.last_error || undefined}>
                      <td>{String(entry.op_id ?? "")}</td>
                      <td>{entry.op_type ?? ""}</td>
                      <td>{entry.phase ?? ""}</td>
                      <td style={{ wordBreak: "break-all" }}>
                        {entry.target_path || entry.source_path || ""}
                      </td>
                      <td>{entry.root_generation ?? ""}</td>
                      <td>{formatTimestamp(entry.updated_at)}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        )}

        <div className="row">
          <span className="muted spacer">{notice}</span>
          <button onClick={onClose}>Close</button>
        </div>
      </div>
    </div>
  );
}

