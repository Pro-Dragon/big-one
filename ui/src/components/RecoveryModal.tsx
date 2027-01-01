import { useState } from "react";
import {
  cancelRecovery,
  checkHealth,
  pickFolder,
  recoverRoot,
  retryCleanup,
} from "../api";
import { describeValidationReason, type DaemonStatus } from "../types";

interface RecoveryModalProps {
  status: DaemonStatus;
  onRefresh: () => void;
  onClose: () => void;
}

export function RecoveryModal({ status, onRefresh, onClose }: RecoveryModalProps) {
  const [newPath, setNewPath] = useState("");
  const [feedback, setFeedback] = useState<{ text: string; isError: boolean } | null>(null);
  const [busy, setBusy] = useState(false);

  const state = status.recovery_state || "UNCONFIGURED";
  const badgeTone =
    state === "ACTIVE"
      ? "ok"
      : state === "TEMPORARILY_UNAVAILABLE"
        ? "warn"
        : state === "RECOVERING_SAME_VOLUME" ||
            state === "RECOVERING_CROSS_VOLUME" ||
            state === "CLEANING_OBSOLETE"
          ? "info"
          : "error";

  async function runAction(fn: () => Promise<void>) {
    setBusy(true);
    try {
      await fn();
      onRefresh();
    } catch (err) {
      setFeedback({ text: String(err), isError: true });
    } finally {
      setBusy(false);
    }
  }

  async function handleBrowse() {
    try {
      const picked = await pickFolder("Select Replacement Folder");
      if (picked) setNewPath(picked);
    } catch (err) {
      setFeedback({ text: String(err), isError: true });
    }
  }

  async function handleRelocate() {
    const trimmed = newPath.trim();
    if (!trimmed) {
      setFeedback({ text: describeValidationReason("missing_path"), isError: true });
      return;
    }
    const initiateIfActive = state === "ACTIVE" || state === "CLEANING_OBSOLETE";
    if (
      initiateIfActive &&
      !window.confirm(
        `Relocate monitoring to:\n${trimmed}\n\nSearch will pause briefly while recovery transitions safely.`,
      )
    ) {
      return;
    }
    await runAction(async () => {
      const res = await recoverRoot(trimmed, initiateIfActive);
      if (res.ok) {
        setFeedback({
          text: res.same_volume
            ? "Recovery started (same volume — reusing existing vectors)."
            : "Recovery started (cross volume — rebuilding index generation).",
          isError: false,
        });
      } else {
        setFeedback({
          text: res.message || describeValidationReason(res.reason),
          isError: true,
        });
      }
    });
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal modal-md" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <div>
            <h2>Folder Health &amp; Recovery</h2>
            <p className="modal-subtitle">
              Manage your single monitored root safely with generation isolation.
            </p>
          </div>
          <span className={`badge ${badgeTone}`}>{state.replace(/_/g, " ")}</span>
        </div>

        <div className="modal-body">
          <div className="card metrics-grid">
            <div className="metric-item">
              <span className="metric-label">Current Root</span>
              <span className="metric-value mono">{status.selected_root || "None"}</span>
            </div>
            <div className="metric-item">
              <span className="metric-label">Previous Root</span>
              <span className="metric-value mono">{status.previous_root || "None"}</span>
            </div>
            <div className="metric-item">
              <span className="metric-label">Generation</span>
              <span className="metric-value mono">
                root={status.root_generation ?? 0} · searchable={status.searchable_generation ?? 0}
              </span>
            </div>
            <div className="metric-item">
              <span className="metric-label">Pending Cleanup</span>
              <span className="metric-value mono">
                {status.pending_cleanup_count ?? 0} records
              </span>
            </div>
            {status.last_health_reason && (
              <div className="metric-item span-2">
                <span className="metric-label">Last Health Reason</span>
                <span className="metric-value mono">{status.last_health_reason}</span>
              </div>
            )}
            {(status.recovery_prompt || (status.search_message && state !== "ACTIVE")) && (
              <div className="metric-item span-2" style={{ borderBottom: "none", paddingBottom: 0 }}>
                <span className="metric-label">Status Detail</span>
                <span className="muted" style={{ marginTop: 2 }}>
                  {status.recovery_prompt || status.search_message}
                </span>
              </div>
            )}
          </div>

          <div className="row-wrap">
            {(state === "ACTIVE" || state === "TEMPORARILY_UNAVAILABLE") && (
              <button
                disabled={busy}
                onClick={() =>
                  runAction(async () => {
                    const res = await checkHealth();
                    setFeedback({
                      text: res.ok
                        ? `Health checked — state is ${String(res.recovery_state ?? state)}.`
                        : String(res.message || res.error || "Health check failed."),
                      isError: !res.ok,
                    });
                  })
                }
              >
                Re-check Now
              </button>
            )}
            {state === "CLEANING_OBSOLETE" && (
              <button
                disabled={busy}
                onClick={() =>
                  runAction(async () => {
                    const res = await retryCleanup();
                    setFeedback({
                      text: res.ok
                        ? "Cleanup completed."
                        : res.message || "Cleanup still has pending records; retry shortly.",
                      isError: !res.ok,
                    });
                  })
                }
              >
                Retry Cleanup
              </button>
            )}
            {(state === "RECOVERING_SAME_VOLUME" || state === "RECOVERING_CROSS_VOLUME") && (
              <button
                className="danger"
                disabled={busy}
                onClick={() => {
                  if (
                    window.confirm(
                      "Cancel recovery? Partial cross-volume rows will be removed and your original index preserved.",
                    )
                  ) {
                    void runAction(async () => {
                      const res = await cancelRecovery("user_cancelled");
                      setFeedback({
                        text: res.ok
                          ? "Recovery cancelled. Original index preserved."
                          : res.message || "Cancel failed.",
                        isError: !res.ok,
                      });
                    });
                  }
                }}
              >
                Cancel Recovery
              </button>
            )}
          </div>

          <div
            style={{
              display: "flex",
              flexDirection: "column",
              gap: 8,
              paddingTop: 12,
              borderTop: "1px solid var(--border)",
            }}
          >
            <div style={{ fontSize: 12.5, fontWeight: 600 }}>
              Relocate / Replace Monitored Folder
            </div>
            <div className="muted">
              Moving on the same drive reuses existing vectors. Moving to a different drive builds a
              new generation and pauses search until ready. This may take some time — you can close
              this window and Big-one will keep working in the background.
            </div>
            <div className="row">
              <input
                type="text"
                className="spacer mono"
                value={newPath}
                onChange={(e) => setNewPath(e.target.value)}
                placeholder="Choose replacement folder…"
              />
              <button onClick={handleBrowse}>Browse…</button>
            </div>
          </div>

          {feedback && (
            <div className={`banner ${feedback.isError ? "error" : "info"}`}>{feedback.text}</div>
          )}
        </div>

        <div className="modal-footer">
          <span className="spacer" />
          <button onClick={onClose}>Close</button>
          <button
            className="primary"
            disabled={busy || state === "UNCONFIGURED"}
            onClick={handleRelocate}
          >
            Apply Folder Change
          </button>
        </div>
      </div>
    </div>
  );
}
