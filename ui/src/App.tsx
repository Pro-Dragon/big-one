import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  checkHealth,
  closeGuiOnly,
  connectDaemon,
  getStatus,
  onDaemonExited,
  onTrayReconcile,
  openFile,
  revealFile,
  retryFailed,
  searchFiles,
  stopEngineAndQuit,
  triggerReconcile,
  warmupModel,
} from "./api";
import { DiagnosticsModal } from "./components/DiagnosticsModal";
import { RecoveryModal } from "./components/RecoveryModal";
import { ResultCard } from "./components/ResultCard";
import { SettingsModal } from "./components/SettingsModal";
import { SetupView } from "./components/SetupView";
import { StatusBar } from "./components/StatusBar";
import {
  SEARCH_DISABLED_STATES,
  type DaemonStatus,
  type FilterKey,
  type SearchHit,
  type UiSettings,
} from "./types";

const SETTINGS_KEY = "bigone.settings.v1";
const DEFAULT_SETTINGS: UiSettings = {
  theme: "system",
  defaultLimit: 10,
  autoStartDaemon: true,
};

function loadSettings(): UiSettings {
  try {
    const raw = JSON.parse(localStorage.getItem(SETTINGS_KEY) || "null");
    if (!raw || typeof raw !== "object") return DEFAULT_SETTINGS;
    return {
      theme: ["system", "light", "dark"].includes(raw.theme) ? raw.theme : "system",
      defaultLimit: [5, 10, 20, 50].includes(raw.defaultLimit) ? raw.defaultLimit : 10,
      autoStartDaemon: typeof raw.autoStartDaemon === "boolean" ? raw.autoStartDaemon : true,
    };
  } catch {
    return DEFAULT_SETTINGS;
  }
}

export default function App() {
  const [settings, setSettings] = useState<UiSettings>(loadSettings);
  const [status, setStatus] = useState<DaemonStatus | null>(null);
  const [connectError, setConnectError] = useState<string | null>(null);
  const [engineStopped, setEngineStopped] = useState(false);

  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState(settings.defaultLimit);
  const [filter, setFilter] = useState<FilterKey>("all");
  const [results, setResults] = useState<SearchHit[]>([]);
  const [summary, setSummary] = useState("");
  const [searchError, setSearchError] = useState<string | null>(null);
  const [isSearching, setIsSearching] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const [modal, setModal] = useState<"none" | "recovery" | "diagnostics" | "settings">("none");
  const searchInputRef = useRef<HTMLInputElement>(null);
  const latestSearchSeq = useRef(0);
  const debounceTimer = useRef<number | null>(null);
  const warmedPidRef = useRef<number | null>(null);
  const warmupInFlightRef = useRef(false);

  // Apply light/dark/system theme to document root.
  useEffect(() => {
    const apply = () => {
      const resolved =
        settings.theme === "system"
          ? window.matchMedia("(prefers-color-scheme: dark)").matches
            ? "dark"
            : "light"
          : settings.theme;
      document.documentElement.dataset.theme = resolved;
    };
    apply();
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    mq.addEventListener("change", apply);
    return () => mq.removeEventListener("change", apply);
  }, [settings.theme]);

  const refreshStatus = useCallback(async () => {
    try {
      const next = await getStatus();
      if (next.ok !== false) setStatus(next);
    } catch {
      // Pipe disconnect is handled centrally by `daemon-exited`.
    }
  }, []);

  const connect = useCallback(
    async (autoStart: boolean) => {
      setConnectError(null);
      try {
        const hello = await connectDaemon(autoStart);
        // Trigger non-blocking model warmup on GUI open (once per daemon PID, never unloads).
        if (typeof hello.daemon_pid === "number" && hello.model_loaded !== true) {
          const pid = hello.daemon_pid;
          if (!warmupInFlightRef.current) {
            warmupInFlightRef.current = true;
            void warmupModel()
              .then((w) => {
                if (w.ok && (w.started || w.model_loaded || w.model_loading)) {
                  warmedPidRef.current = pid;
                }
              })
              .catch(() => {})
              .finally(() => {
                warmupInFlightRef.current = false;
              });
          }
        }
        // Show real daemon state immediately from `hello` before `status` finishes.
        setStatus((prev) =>
          prev ?? {
            ok: true,
            ready: Boolean(hello.ready),
            starting_up: !Boolean(hello.ready),
            daemon_pid: typeof hello.daemon_pid === "number" ? hello.daemon_pid : undefined,
            recovery_state:
              typeof hello.recovery_state === "string"
                ? (hello.recovery_state as DaemonStatus["recovery_state"])
                : undefined,
            live_dispatch_held: !Boolean(hello.ready),
          },
        );
        await refreshStatus();
      } catch (err) {
        setConnectError(String(err));
      }
    },
    [refreshStatus],
  );

  // Initial connection + Tauri OS event listeners (safe under React StrictMode double-mount).
  useEffect(() => {
    void connect(settings.autoStartDaemon);

    let cancelled = false;
    let exitTimer: number | null = null;
    const unlisteners: Array<() => void> = [];

    const register = (promise: Promise<() => void>) => {
      void promise.then((fn) => {
        if (cancelled) {
          fn();
        } else {
          unlisteners.push(fn);
        }
      });
    };

    register(
      onDaemonExited((reason) => {
        if (reason === "explicit_shutdown") {
          void closeGuiOnly();
          return;
        }
        setEngineStopped(true);
        exitTimer = window.setTimeout(() => void closeGuiOnly(), 1500);
      }),
    );
    // Rust handles tray reconcile/stop_all directly; this refreshes status after reconcile.
    register(onTrayReconcile(() => void refreshStatus()));

    return () => {
      cancelled = true;
      if (exitTimer != null) window.clearTimeout(exitTimer);
      for (const fn of unlisteners) fn();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Fallback warmup trigger for cold auto-starts where daemon `mgr` was still initializing.
  useEffect(() => {
    const pid = status?.daemon_pid;
    if (
      !pid ||
      engineStopped ||
      status.model_loaded ||
      status.model_loading ||
      warmedPidRef.current === pid ||
      warmupInFlightRef.current
    ) {
      return;
    }
    warmupInFlightRef.current = true;
    void warmupModel()
      .then((w) => {
        if (w.ok && (w.started || w.model_loaded || w.model_loading)) {
          warmedPidRef.current = pid;
        }
      })
      .catch(() => {})
      .finally(() => {
        warmupInFlightRef.current = false;
      });
  }, [status?.daemon_pid, status?.model_loaded, status?.model_loading, engineStopped]);

  // Adaptive status polling: 500 ms when active/starting/syncing/loading, 2000 ms when idle.
  // Reschedules cleanly across minimize/hide and refreshes immediately on visibilitychange.
  useEffect(() => {
    if (!status || engineStopped) return;
    const busy =
      status.starting_up ||
      !status.ready ||
      status.live_dispatch_held ||
      Boolean(status.current_file) ||
      status.model_loading ||
      status.reconcile_active ||
      (status.watchdog_pending ?? 0) > 0 ||
      (status.watchdog_in_flight ?? 0) > 0 ||
      status.recovery_state === "RECOVERING_SAME_VOLUME" ||
      status.recovery_state === "RECOVERING_CROSS_VOLUME" ||
      status.recovery_state === "CLEANING_OBSOLETE";
    let timer: number | null = null;
    const schedule = () => {
      if (timer != null) window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        if (document.hidden) {
          schedule();
        } else {
          void refreshStatus();
        }
      }, busy ? 500 : 2000);
    };
    const onVisibility = () => {
      if (!document.hidden) {
        if (timer != null) window.clearTimeout(timer);
        void refreshStatus();
      }
    };
    schedule();
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      if (timer != null) window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [status, engineStopped, refreshStatus]);

  const runSearch = useCallback(
    async (rawQuery: string, searchLimit: number) => {
      const trimmed = rawQuery.trim();
      if (!trimmed) {
        latestSearchSeq.current += 1;
        setIsSearching(false);
        setResults([]);
        setSummary("");
        setSearchError(null);
        return;
      }
      if (SEARCH_DISABLED_STATES.has(status?.recovery_state || "")) {
        latestSearchSeq.current += 1;
        setIsSearching(false);
        return;
      }
      if (status?.starting_up) {
        latestSearchSeq.current += 1;
        setIsSearching(false);
        setResults([]);
        setSearchError(null);
        setSummary("Waiting for startup scan…");
        return;
      }

      const seq = latestSearchSeq.current + 1;
      latestSearchSeq.current = seq;
      setSearchError(null);
      setActionError(null);
      setIsSearching(true);
      setSummary("Searching…");
      try {
        const res = await searchFiles(trimmed, searchLimit);
        // Drop stale out-of-order responses from slower earlier queries.
        if (seq !== latestSearchSeq.current) return;
        setIsSearching(false);
        if (!res.ok) {
          const msg = res.message || res.error || "Search unavailable.";
          setResults([]);
          setSearchError(msg);
          setSummary(msg);
          return;
        }
        setResults(res.results ?? []);
        setSearchError(null);
        setSummary("");
      } catch (err) {
        if (seq === latestSearchSeq.current) {
          const msg = String(err);
          setIsSearching(false);
          setResults([]);
          setSearchError(msg);
          setSummary(msg);
        }
      }
    },
    [status?.recovery_state, status?.starting_up],
  );

  // 200 ms UI-only typing debounce.
  useEffect(() => {
    if (debounceTimer.current != null) window.clearTimeout(debounceTimer.current);
    if (!query.trim()) {
      latestSearchSeq.current += 1;
      setIsSearching(false);
      setResults([]);
      setSummary("");
      setSearchError(null);
      return;
    }
    debounceTimer.current = window.setTimeout(() => {
      void runSearch(query, limit);
    }, 200);
    return () => {
      if (debounceTimer.current != null) window.clearTimeout(debounceTimer.current);
    };
  }, [query, limit, runSearch]);

  // Global keyboard shortcuts.
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && (e.key.toLowerCase() === "k" || e.key.toLowerCase() === "f")) {
        e.preventDefault();
        searchInputRef.current?.focus();
        searchInputRef.current?.select();
      } else if (e.key === "Escape") {
        if (modal !== "none") {
          setModal("none");
        } else if (query) {
          setQuery("");
        }
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "r") {
        e.preventDefault();
        void triggerReconcile()
          .then(refreshStatus)
          .catch((err) => setActionError(String(err)));
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [modal, query, refreshStatus]);

  const { indexedHits, failedHits } = useMemo(() => {
    const filtered = results.filter((hit) => {
      if (filter === "all") return true;
      if (filter === "failed") return Boolean(hit.is_failed);
      return (hit.extension || "").toLowerCase() === `.${filter}`;
    });
    return {
      indexedHits: filtered.filter((h) => !h.is_failed),
      failedHits: filtered.filter((h) => h.is_failed),
    };
  }, [results, filter]);

  const state = status?.recovery_state || "UNCONFIGURED";
  const searchDisabled = SEARCH_DISABLED_STATES.has(state) || Boolean(status?.migration_required);
  const needsSetup = Boolean(status?.migration_required) || (state === "UNCONFIGURED" && Boolean(status?.ready));

  function saveUiSettings(next: UiSettings) {
    setSettings(next);
    setLimit(next.defaultLimit);
    localStorage.setItem(SETTINGS_KEY, JSON.stringify(next));
  }

  return (
    <div className="app-shell">
      <main className="main-area">
        {engineStopped && (
          <div className="banner error">
            <strong>Big-one background engine stopped.</strong> Closing window…
          </div>
        )}

        {!engineStopped && status?.starting_up && (
          <div className="banner info">
            {status.message || "Starting up — scanning monitored folder for offline changes…"}
          </div>
        )}

        {!engineStopped && !status?.starting_up && status?.live_dispatch_held && (
          <div className="banner info">
            Catching up on startup changes… live file events are being captured safely.
          </div>
        )}

        {!engineStopped && !status?.live_dispatch_held && status?.model_loading && (
          <div className="banner info">
            Loading local embedding model (all-MiniLM-L6-v2) inside the background engine…
          </div>
        )}

        {!engineStopped && state === "TEMPORARILY_UNAVAILABLE" && (
          <div className="banner warn">
            <span className="spacer">
              Folder is temporarily unavailable ({status?.last_health_reason || "access issue"}). Index
              is preserved and search stays enabled.
            </span>
            <button
              onClick={() =>
                void checkHealth()
                  .then(refreshStatus)
                  .catch((err) => setActionError(String(err)))
              }
            >
              Re-check
            </button>
          </div>
        )}

        {!engineStopped && state === "RECOVERING_SAME_VOLUME" && (
          <div className="banner info">
            <span className="spacer">
              Same-volume recovery in progress — reusing existing vectors where possible.
            </span>
            <button onClick={() => setModal("recovery")}>Manage</button>
          </div>
        )}

        <div className="row">
          <input
            ref={searchInputRef}
            type="search"
            className="search-input"
            placeholder="Search your files offline…  (Ctrl+K)"
            value={query}
            disabled={!status || searchDisabled || engineStopped}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                if (debounceTimer.current != null) window.clearTimeout(debounceTimer.current);
                void runSearch(query, limit);
              }
            }}
          />
          <select value={limit} onChange={(e) => setLimit(Number(e.target.value))}>
            {[5, 10, 20, 50].map((lim) => (
              <option key={lim} value={lim}>
                Top {lim}
              </option>
            ))}
          </select>
          <button
            className="primary"
            disabled={!status || searchDisabled || engineStopped}
            onClick={() => {
              if (debounceTimer.current != null) window.clearTimeout(debounceTimer.current);
              void runSearch(query, limit);
            }}
          >
            Search
          </button>
          <button onClick={() => setModal("diagnostics")} disabled={!status}>
            Diagnostics
          </button>
          <button onClick={() => setModal("settings")}>Settings</button>
        </div>

        <div className="row">
          {(["all", "pdf", "docx", "txt", "md", "failed"] as FilterKey[]).map((key) => (
            <button
              key={key}
              className={`pill ${filter === key ? "active" : ""}`}
              onClick={() => setFilter(key)}
            >
              {key === "all" ? "All" : key === "failed" ? "Failed Only" : key.toUpperCase()}
            </button>
          ))}
          <span className="spacer" />
          <span className="muted">
            {isSearching
              ? "Searching…"
              : actionError
                ? actionError
                : results.length > 0
                  ? `${indexedHits.length} indexed · ${failedHits.length} failed`
                  : summary}
          </span>
        </div>

        {connectError ? (
          <div className="card empty-state">
            <strong>Engine Not Running</strong>
            <div className="muted">{connectError}</div>
            <button className="primary" onClick={() => void connect(true)}>
              Start Engine &amp; Retry
            </button>
          </div>
        ) : searchDisabled && state !== "UNCONFIGURED" ? (
          <div className="card empty-state" style={{ borderColor: "var(--err-fg)" }}>
            <strong>Search Temporarily Disabled</strong>
            <div className="muted">
              {status?.search_message ||
                status?.message ||
                status?.recovery_prompt ||
                "Search is paused during root recovery."}
            </div>
            <button className="primary" onClick={() => setModal("recovery")}>
              Go to Recovery
            </button>
          </div>
        ) : !query.trim() ? (
          <div className="card empty-state">
            <strong>
              {!status
                ? "Connecting to Big-one engine…"
                : status.starting_up
                  ? "Starting up Big-one engine…"
                  : "Type to search your indexed documents"}
            </strong>
            <div className="muted">
              {status?.starting_up
                ? status.message || "Scanning your monitored folder for changes made offline…"
                : "Local hybrid search (BM25 + semantic vectors). Your files never leave this PC."}
            </div>
          </div>
        ) : status?.starting_up ? (
          <div className="card empty-state">
            <strong>Starting up — scanning for offline changes…</strong>
            <div className="muted">
              {status.message || "Your search will run automatically as soon as startup finishes."}
            </div>
          </div>
        ) : searchError ? (
          <div className="card empty-state" style={{ borderColor: "var(--err-fg)" }}>
            <strong>Search unavailable</strong>
            <div className="muted">{searchError}</div>
          </div>
        ) : indexedHits.length === 0 && failedHits.length === 0 ? (
          <div className="card empty-state">
            <strong>{summary === "Searching…" ? "Searching…" : "No matching files found"}</strong>
            <div className="muted">Try different keywords or clear the active filter.</div>
          </div>
        ) : (
          <div className="results-scroll">
            {indexedHits.length > 0 && (
              <>
                <div className="section-header">INDEXED MATCHES ({indexedHits.length})</div>
                {indexedHits.map((hit) => (
                  <ResultCard
                    key={hit.path}
                    hit={hit}
                    selectedRoot={status?.selected_root}
                    onOpen={(p) =>
                      void openFile(p)
                        .then(() => setActionError(null))
                        .catch((e) => setActionError(String(e)))
                    }
                    onReveal={(p) =>
                      void revealFile(p)
                        .then(() => setActionError(null))
                        .catch((e) => setActionError(String(e)))
                    }
                    onCopy={(p) => void navigator.clipboard.writeText(p)}
                    onRetry={(p) =>
                      void retryFailed(p)
                        .then(() => setActionError(null))
                        .catch((e) => setActionError(String(e)))
                    }
                  />
                ))}
              </>
            )}
            {failedHits.length > 0 && (
              <>
                <div className="section-header">
                  FAILED / UNINDEXED FILENAME MATCHES ({failedHits.length})
                </div>
                {failedHits.map((hit) => (
                  <ResultCard
                    key={hit.path}
                    hit={hit}
                    selectedRoot={status?.selected_root}
                    onOpen={(p) =>
                      void openFile(p)
                        .then(() => setActionError(null))
                        .catch((e) => setActionError(String(e)))
                    }
                    onReveal={(p) =>
                      void revealFile(p)
                        .then(() => setActionError(null))
                        .catch((e) => setActionError(String(e)))
                    }
                    onCopy={(p) => void navigator.clipboard.writeText(p)}
                    onRetry={(p) =>
                      void retryFailed(p)
                        .then(() => setActionError(null))
                        .catch((e) => setActionError(String(e)))
                    }
                  />
                ))}
              </>
            )}
          </div>
        )}
      </main>

      <StatusBar
        status={status}
        onRootClick={() => setModal("recovery")}
        onFailedClick={() => setModal("diagnostics")}
      />

      {needsSetup && (
        <SetupView
          pendingMigrationRoots={status?.pending_migration_roots}
          onDone={() => void refreshStatus()}
        />
      )}

      {modal === "recovery" && status && (
        <RecoveryModal
          status={status}
          onRefresh={() => void refreshStatus()}
          onClose={() => setModal("none")}
        />
      )}

      {modal === "diagnostics" && status && (
        <DiagnosticsModal
          status={status}
          onRefresh={() => void refreshStatus()}
          onClose={() => setModal("none")}
        />
      )}

      {modal === "settings" && (
        <SettingsModal
          settings={settings}
          selectedRoot={status?.selected_root}
          onSave={saveUiSettings}
          onOpenRecovery={() => setModal("recovery")}
          onStopEngine={() => void stopEngineAndQuit()}
          onClose={() => setModal("none")}
        />
      )}
    </div>
  );
}

