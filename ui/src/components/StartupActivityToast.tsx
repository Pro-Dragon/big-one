import { useEffect, useRef, useState } from "react";
import type { DaemonStatus } from "../types";

interface StartupActivityToastProps {
  visible: boolean;
  status: DaemonStatus | null;
  engineStopped: boolean;
}

interface ToastState {
  phase: "hidden" | "active" | "done";
  dismissed: boolean;
}

/**
 * Bottom-right frosted-glass pop-ups displayed strictly AFTER the 5-column startup
 * morph finishes. Surfaces real daemon startup reconciliation / catch-up and local
 * embedding model loading without obstructing the centered search dock.
 */
export function StartupActivityToast({
  visible,
  status,
  engineStopped,
}: StartupActivityToastProps) {
  const [reconcileToast, setReconcileToast] = useState<ToastState>({
    phase: "hidden",
    dismissed: false,
  });
  const [modelToast, setModelToast] = useState<ToastState>({
    phase: "hidden",
    dismissed: false,
  });
  const [modelElapsedSec, setModelElapsedSec] = useState(0);

  const recWasActiveRef = useRef(false);
  const modelWasActiveRef = useRef(false);
  const modelStartRef = useRef<number | null>(null);
  const recTimerRef = useRef<number | null>(null);
  const modelTimerRef = useRef<number | null>(null);

  const reconcileActive = Boolean(
    !engineStopped &&
      status &&
      (status.starting_up || status.live_dispatch_held || status.reconcile_active),
  );
  const modelActive = Boolean(
    !engineStopped && status && status.model_loading && !status.model_loaded,
  );

  useEffect(() => {
    return () => {
      if (recTimerRef.current != null) window.clearTimeout(recTimerRef.current);
      if (modelTimerRef.current != null) window.clearTimeout(modelTimerRef.current);
    };
  }, []);

  // Track startup reconciliation / live catch-up / manual reconcile lifecycle.
  useEffect(() => {
    if (!visible) return;
    if (reconcileActive) {
      recWasActiveRef.current = true;
      if (recTimerRef.current != null) {
        window.clearTimeout(recTimerRef.current);
        recTimerRef.current = null;
      }
      setReconcileToast((prev) =>
        prev.phase === "active" ? prev : { phase: "active", dismissed: false },
      );
    } else if (recWasActiveRef.current) {
      recWasActiveRef.current = false;
      setReconcileToast((prev) =>
        prev.dismissed ? prev : { phase: "done", dismissed: false },
      );
      recTimerRef.current = window.setTimeout(() => {
        setReconcileToast({ phase: "hidden", dismissed: false });
      }, 3200);
    }
  }, [visible, reconcileActive]);

  // Track local AI model loading lifecycle.
  useEffect(() => {
    if (!visible) return;
    if (modelActive) {
      modelWasActiveRef.current = true;
      if (modelStartRef.current == null) {
        modelStartRef.current = Date.now();
        setModelElapsedSec(0);
      }
      if (modelTimerRef.current != null) {
        window.clearTimeout(modelTimerRef.current);
        modelTimerRef.current = null;
      }
      setModelToast((prev) =>
        prev.phase === "active" ? prev : { phase: "active", dismissed: false },
      );
    } else if (modelWasActiveRef.current) {
      modelWasActiveRef.current = false;
      modelStartRef.current = null;
      setModelToast((prev) =>
        prev.dismissed ? prev : { phase: "done", dismissed: false },
      );
      modelTimerRef.current = window.setTimeout(() => {
        setModelToast({ phase: "hidden", dismissed: false });
      }, 3200);
    }
  }, [visible, modelActive]);

  // Live elapsed timer while the embedding model imports and warms up.
  useEffect(() => {
    if (!visible || !modelActive) return;
    const tick = () => {
      if (modelStartRef.current != null) {
        setModelElapsedSec(Math.max(0, Math.floor((Date.now() - modelStartRef.current) / 1000)));
      }
    };
    tick();
    const id = window.setInterval(tick, 1000);
    return () => window.clearInterval(id);
  }, [visible, modelActive]);

  if (!visible || engineStopped) return null;

  const showReconcile = reconcileToast.phase !== "hidden" && !reconcileToast.dismissed;
  const showModel = modelToast.phase !== "hidden" && !modelToast.dismissed;
  if (!showReconcile && !showModel) return null;

  const curFileShort = status?.current_file ? status.current_file.split(/[\\/]/).pop() : null;
  const hasRealChunks =
    status?.current_chunk_total != null && status.current_chunk_total > 0;
  const chunkDone = status?.current_chunk_done ?? 0;
  const chunkTotal = status?.current_chunk_total ?? 0;
  const chunkPct = hasRealChunks
    ? Math.max(4, Math.min(100, Math.round((chunkDone / chunkTotal) * 100)))
    : null;

  const reconcileTitle = status?.starting_up
    ? "Startup reconciliation"
    : status?.live_dispatch_held
      ? "Catching up on changes"
      : "Reconciling folder";

  const reconcileDesc = status?.starting_up
    ? status.message ||
      (curFileShort
        ? `Scanning ${curFileShort}${hasRealChunks ? ` · ${chunkDone}/${chunkTotal} chunks` : ""}`
        : "Scanning monitored folder for offline changes…")
    : curFileShort
      ? `${curFileShort}${hasRealChunks ? ` · ${chunkDone}/${chunkTotal} chunks` : ""}`
      : "Replaying queued file updates safely…";

  return (
    <div className="activity-stack" role="status" aria-live="polite">
      {showReconcile && (
        <div
          className={`activity-toast glass-strong ${
            reconcileToast.phase === "done" ? "is-done" : ""
          }`}
        >
          <div className="toast-ico" aria-hidden="true">
            {reconcileToast.phase === "done" ? (
              <svg
                width="14"
                height="14"
                viewBox="0 0 16 16"
                fill="none"
                stroke="currentColor"
                strokeWidth="2.2"
                strokeLinecap="round"
                strokeLinejoin="round"
              >
                <path d="M3 8.5l3.2 3.2L13 5" />
              </svg>
            ) : (
              <span className="toast-spinner" />
            )}
          </div>
          <div className="toast-body">
            <div className="toast-title">
              <span>
                {reconcileToast.phase === "done"
                  ? "Reconciliation complete"
                  : reconcileTitle}
              </span>
              <span className="toast-badge mono">
                {reconcileToast.phase === "done" ? "Done" : "Active"}
              </span>
            </div>
            <div className="toast-desc">
              {reconcileToast.phase === "done"
                ? "Index is up to date · live watcher active"
                : `${reconcileDesc} · May take a while — safe to close this window.`}
            </div>
            {reconcileToast.phase === "active" && chunkPct != null && (
              <div className="toast-progress">
                <div
                  className="toast-progress-fill"
                  style={{ width: `${chunkPct}%` }}
                />
              </div>
            )}
          </div>
          <button
            type="button"
            className="toast-close"
            aria-label="Dismiss notification"
            onClick={() =>
              setReconcileToast((prev) => ({ ...prev, dismissed: true }))
            }
          >
            ✕
          </button>
        </div>
      )}

      {showModel && (
        <div
          className={`activity-toast glass-strong is-model ${
            modelToast.phase === "done" ? "is-done" : ""
          }`}
        >
          <div className="toast-ico" aria-hidden="true">
            {modelToast.phase === "done" ? (
              <svg
                width="14"
                height="14"
                viewBox="0 0 16 16"
                fill="none"
                stroke="currentColor"
                strokeWidth="2.2"
                strokeLinecap="round"
                strokeLinejoin="round"
              >
                <path d="M3 8.5l3.2 3.2L13 5" />
              </svg>
            ) : (
              <span className="toast-spinner" />
            )}
          </div>
          <div className="toast-body">
            <div className="toast-title">
              <span>
                {modelToast.phase === "done"
                  ? "Search model ready"
                  : "Loading search model"}
              </span>
              <span className="toast-badge mono">
                {modelToast.phase === "done"
                  ? "Done"
                  : modelElapsedSec > 0
                    ? `CPU · ${modelElapsedSec}s`
                    : "CPU"}
              </span>
            </div>
            <div className="toast-desc">
              {modelToast.phase === "done"
                ? "Semantic + BM25 hybrid ranking active"
                : modelElapsedSec >= 30
                  ? "Still loading local AI runtime (first run after updates can take 1–2 min) — stays resident once ready."
                  : "Warming all-MiniLM-L6-v2 locally — stays resident for instant search"}
            </div>
          </div>
          <button
            type="button"
            className="toast-close"
            aria-label="Dismiss notification"
            onClick={() =>
              setModelToast((prev) => ({ ...prev, dismissed: true }))
            }
          >
            ✕
          </button>
        </div>
      )}
    </div>
  );
}
