import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { open as openDialog } from "@tauri-apps/plugin-dialog";
import type { DaemonStatus, JournalEntry, SearchHit } from "./types";

export async function connectDaemon(autoStart: boolean): Promise<Record<string, unknown>> {
  return invoke("connect_daemon", { autoStart });
}

export async function rpc<T = Record<string, unknown>>(
  op: string,
  params: Record<string, unknown> = {},
): Promise<T> {
  return invoke<T>("daemon_rpc", { op, params });
}

export const getStatus = () => rpc<DaemonStatus>("status");
export const warmupModel = () =>
  rpc<{ ok: boolean; started?: boolean; model_loaded?: boolean; model_loading?: boolean }>("warmup");

export const searchFiles = (query: string, limit: number) =>
  rpc<{ ok: boolean; results?: SearchHit[]; error?: string; recovery_state?: string; message?: string }>(
    "search",
    { query, limit },
  );

export const setupRoot = (path: string) =>
  rpc<{ ok: boolean; valid?: boolean; reason?: string; resolved_path?: string; message?: string }>(
    "setup",
    { path },
  );

export const triggerReconcile = () => rpc("reconcile");
export const checkHealth = () => rpc("check_health");
export const retryFailed = (path?: string) =>
  rpc<{ ok: boolean; retried?: number; message?: string }>("retry_failed", path ? { path } : {});
export const getFailedList = () => rpc<{ ok: boolean; failed_files?: string[] }>("failed_list");
export const getJournalHistory = (limit = 50) =>
  rpc<{ ok: boolean; entries?: JournalEntry[] }>("journal_history", { limit });
export const recoverRoot = (path: string, initiateIfActive: boolean) =>
  rpc<{ ok: boolean; same_volume?: boolean; reason?: string; message?: string }>("recover_root", {
    path,
    initiate_if_active: initiateIfActive,
  });
export const cancelRecovery = (reason = "user_cancelled") =>
  rpc<{ ok: boolean; message?: string }>("cancel_recovery", { reason });
export const retryCleanup = () => rpc<{ ok: boolean; message?: string }>("retry_cleanup");

export const openFile = (path: string) => invoke<void>("open_file", { path });
export const revealFile = (path: string) => invoke<void>("reveal_file", { path });
export const getLogonTaskEnabled = () => invoke<boolean>("get_logon_task_enabled");
export const setLogonTaskEnabled = (enabled: boolean) =>
  invoke<void>("set_logon_task_enabled", { enabled });
export const closeGuiOnly = () => invoke<void>("close_gui_only");
export const stopEngineAndQuit = () => invoke<void>("stop_engine_and_quit");

export async function pickFolder(title = "Select Folder"): Promise<string | null> {
  const chosen = await openDialog({ directory: true, multiple: false, title });
  return typeof chosen === "string" ? chosen : null;
}

export const onDaemonExited = (cb: (reason: string) => void): Promise<UnlistenFn> =>
  listen<string>("daemon-exited", (e) => cb(e.payload));

export const onTrayReconcile = (cb: () => void): Promise<UnlistenFn> =>
  listen("tray-reconcile", () => cb());

export const onTrayStopEngine = (cb: () => void): Promise<UnlistenFn> =>
  listen("tray-stop-engine", () => cb());

