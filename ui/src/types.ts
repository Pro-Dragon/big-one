export type RecoveryState =
  | "UNCONFIGURED"
  | "ACTIVE"
  | "TEMPORARILY_UNAVAILABLE"
  | "RECOVERY_REQUIRED"
  | "RECOVERING_SAME_VOLUME"
  | "RECOVERING_CROSS_VOLUME"
  | "CLEANING_OBSOLETE";

export interface ReconcileReport {
  scope?: string;
  scanned_files?: number;
  created?: number;
  modified?: number;
  deleted?: number;
  renamed?: number;
  skipped_errors?: number;
  protected_paths?: string[];
  clean_scan?: boolean;
  duration_seconds?: number;
}

export interface DaemonStatus {
  ok?: boolean;
  ready?: boolean;
  starting_up?: boolean;
  running?: boolean;
  daemon_pid?: number;
  watcher_running?: boolean;
  worker_running?: boolean;
  selected_root?: string | null;
  previous_root?: string | null;
  migration_required?: boolean;
  pending_migration_roots?: string[];
  recovery_state?: RecoveryState;
  recovery_prompt?: string | null;
  last_health_reason?: string | null;
  search_message?: string | null;
  message?: string | null;
  root_generation?: number;
  searchable_generation?: number;
  indexed_documents?: number;
  vector_chunks?: number;
  reconcile_active?: boolean;
  reconcile_pending?: number;
  watchdog_pending?: number;
  watchdog_in_flight?: number;
  live_dispatch_held?: boolean;
  current_file?: string | null;
  current_chunk_done?: number | null;
  current_chunk_total?: number | null;
  exhausted_count?: number;
  active_journal_ops?: number;
  pending_cleanup_count?: number;
  model_loaded?: boolean;
  model_loading?: boolean;
  last_reconciled_at?: number | null;
  last_reconcile_report?: ReconcileReport | null;
  worker_processed_count?: number;
  failed_files?: string[];
}

export interface SearchHit {
  document_id?: number | null;
  chunk_id?: number | null;
  score?: number | null;
  title?: string;
  path: string;
  extension?: string;
  size?: number | null;
  modified_time?: number | null;
  is_failed?: boolean;
  source?: string;
}

export interface JournalEntry {
  op_id?: number | string;
  op_type?: string;
  phase?: string;
  target_path?: string | null;
  source_path?: string | null;
  staged_doc_id?: number | null;
  staged_chunk_start?: number | null;
  staged_chunk_end?: number | null;
  superseded_doc_ids?: number[];
  last_error?: string | null;
  root_generation?: number | null;
  created_at?: number | null;
  updated_at?: number | null;
}

export type ThemePreference = "system" | "light" | "dark";
export type FilterKey = "all" | "pdf" | "docx" | "txt" | "md" | "failed";

export interface UiSettings {
  theme: ThemePreference;
  defaultLimit: number;
  autoStartDaemon: boolean;
}

export const SEARCH_DISABLED_STATES = new Set<string>([
  "RECOVERY_REQUIRED",
  "RECOVERING_SAME_VOLUME",
  "RECOVERING_CROSS_VOLUME",
  "CLEANING_OBSOLETE",
]);

export function formatBytes(bytes: number | null | undefined): string {
  if (bytes == null || bytes < 0) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let i = 0;
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024;
    i += 1;
  }
  return i === 0 ? `${Math.round(value)} B` : `${value.toFixed(1)} ${units[i]}`;
}

export function formatTimestamp(ts: number | null | undefined): string {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  return d.toLocaleString(undefined, {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function describeValidationReason(reason?: string | null): string {
  const map: Record<string, string> = {
    invalid_path: "That path is empty, invalid, or uses an unsupported format.",
    excluded_directory: "That folder is internally excluded (.git, node_modules, dot/system folder).",
    reparse_point: "Symlinks, junctions, and reparse points cannot be monitored.",
    inaccessible: "Big-one does not have permission to read that folder.",
    not_found: "That folder does not exist.",
    not_a_directory: "Please choose a folder, not a file.",
    root_already_configured: "A folder is already configured. Use Relocate in Recovery or Settings.",
    in_flight_timeout: "Timed out waiting for active work to finish. Please retry.",
    recovery_not_active: "Root recovery is not active in the current state.",
    missing_path: "Please choose a folder first.",
  };
  return (reason && map[reason]) || `Rejected folder (${reason ?? "unknown"}).`;
}

