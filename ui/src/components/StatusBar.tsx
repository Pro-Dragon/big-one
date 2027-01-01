import type { DaemonStatus } from "../types";

export function getStatusBadge(status: DaemonStatus | null): { label: string; tone: string } {
  if (!status) return { label: "CONNECTING", tone: "muted" };
  if (status.migration_required) return { label: "MIGRATION NEEDED", tone: "error" };
  if (status.starting_up) return { label: "STARTING UP", tone: "info" };
  if (status.live_dispatch_held) return { label: "CATCHING UP", tone: "info" };
  switch (status.recovery_state) {
    case "UNCONFIGURED":
      return { label: "SETUP NEEDED", tone: "muted" };
    case "TEMPORARILY_UNAVAILABLE":
      return { label: "TEMP UNAVAILABLE", tone: "warn" };
    case "RECOVERY_REQUIRED":
      return { label: "RECOVERY REQUIRED", tone: "error" };
    case "RECOVERING_SAME_VOLUME":
    case "RECOVERING_CROSS_VOLUME":
      return { label: "RECOVERING", tone: "info" };
    case "CLEANING_OBSOLETE":
      return { label: "CLEANING", tone: "info" };
    default: {
      const busy =
        status.reconcile_active ||
        (status.watchdog_pending ?? 0) > 0 ||
        (status.watchdog_in_flight ?? 0) > 0;
      return busy ? { label: "SYNCING", tone: "info" } : { label: "ACTIVE", tone: "ok" };
    }
  }
}

interface StatusBarProps {
  status: DaemonStatus | null;
  onRootClick: () => void;
  onFailedClick: () => void;
}

export function StatusBar({
  status,
  onRootClick,
  onFailedClick,
}: StatusBarProps) {
  const badge = getStatusBadge(status);
  const docs = status?.indexed_documents ?? 0;
  const chunks = status?.vector_chunks ?? 0;
  const failed = status?.failed_files?.length ?? 0;
  const queued = (status?.watchdog_pending ?? 0) + (status?.reconcile_pending ?? 0);
  const curName = status?.current_file ? status.current_file.split(/[\\/]/).pop() : "";
  const chunkText =
    curName && status?.current_chunk_total != null && status.current_chunk_total > 0
      ? ` (${status.current_chunk_done ?? 0}/${status.current_chunk_total} chunks)`
      : "";
  const curFile = curName
    ? `Indexing: ${curName}${chunkText}`
    : status?.model_loading
      ? "Loading model…"
      : "";

  const modelLabel = status?.model_loading
    ? "Loading"
    : status?.model_loaded
      ? "Ready"
      : "Cold";
  const modelClass = status?.model_loading
    ? "status-model-loading"
    : status?.model_loaded
      ? "status-model-ready"
      : "";

  return (
    <footer className="status-bar">
      <span className={`badge ${badge.tone}`}>
        <span className={`badge-dot ${badge.tone === "ok" ? "pulse" : ""}`} />
        {badge.label}
      </span>

      <button
        className="link-btn status-root mono"
        onClick={onRootClick}
        title={status?.selected_root || "Folder Health & Recovery"}
      >
        {status?.selected_root || "Select folder…"}
      </button>

      <span className="status-current mono spacer" title={status?.current_file || ""}>
        {curFile}
      </span>

      <span className="status-world mono">Graphite Studio</span>

      {failed > 0 && (
        <button className="link-btn warn-link" onClick={onFailedClick}>
          {failed} failed
        </button>
      )}

      <span className="status-metrics mono">
        {docs.toLocaleString()} docs · {chunks.toLocaleString()} chunks
        {queued > 0 ? ` · ${queued} queued` : ""}
        {status?.daemon_pid ? ` · PID ${status.daemon_pid}` : ""}
        {" · "}
        <span className={modelClass}>Model: {modelLabel}</span>
      </span>
    </footer>
  );
}
