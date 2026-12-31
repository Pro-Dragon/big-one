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
    const picked = await pickFolder("Select Replacement Folder");
    if (picked) setNewPath(picked);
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
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <h2>Folder Health &amp; Recovery</h2>

        <div className="card">
          <div>
            <strong>State:</strong> {state.replace(/_/g, " ")}
          </div>
          {status.recovery_prompt && (
            <div className="muted" style={{ marginTop: 4 }}>
              {status.recovery_prompt}
            </div>
          )}
          {status.search_message && state !== "ACTIVE" && (
            <div className="muted" style={{ marginTop: 4 }}>
              {status.search_message}
            </div>
          )}
          <div className="muted" style={{ marginTop: 6 }}>
            Current root: {status.selected_root || "None"} · Previous: {status.previous_root || "None"} ·
            Generation: {status.root_generation ?? 0} (searchable: {status.searchable_generation ?? 0})
          </div>
        </div>

        <div className="row">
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
                      : "Cleanup still has pending records; retry shortly.",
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

        <div className="muted">
          Moving on the same drive reuses existing vectors. Moving to a different drive builds a new
          generation and pauses search until ready.
        </div>

        <div className="row">
          <input
            type="text"
            className="spacer"
            value={newPath}
            onChange={(e) => setNewPath(e.target.value)}
            placeholder="Choose replacement folder…"
          />
          <button onClick={handleBrowse}>Browse…</button>
        </div>

        {feedback && (
          <div className={`banner ${feedback.isError ? "error" : "info"}`}>{feedback.text}</div>
        )}

        <div className="row">
          <span className="spacer" />
          <button className="primary" disabled={busy || state === "UNCONFIGURED"} onClick={handleRelocate}>
            Apply Folder Change
          </button>
          <button onClick={onClose}>Close</button>
        </div>
      </div>
    </div>
  );
}

