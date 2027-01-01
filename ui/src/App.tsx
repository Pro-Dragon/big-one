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
import { FileActionDrawer } from "./components/FileActionDrawer";
import { HoverPreviewNav } from "./components/HoverPreviewNav";
import { RecoveryModal } from "./components/RecoveryModal";
import { ResultCard } from "./components/ResultCard";
import { SettingsModal } from "./components/SettingsModal";
import { SetupView } from "./components/SetupView";
import { SpaceCanvas3D } from "./components/SpaceCanvas3D";
import { StartupActivityToast } from "./components/StartupActivityToast";
import {
  StartupSplash,
  loadSavedSplashEntry,
  saveSplashEntry,
  type SplashEntryMode,
} from "./components/StartupSplash";
import { StatusBar } from "./components/StatusBar";
import {
  SEARCH_DISABLED_STATES,
  type DaemonStatus,
  type FilterKey,
  type SearchHit,
  type ThemePreference,
  type UiSettings,
} from "./types";

const SETTINGS_KEY = "bigone.settings.v1";
const DEFAULT_SETTINGS: UiSettings = {
  theme: "dark",
  defaultLimit: 10,
  autoStartDaemon: true,
};

const SCOPE_OPTIONS: Array<{ key: FilterKey; label: string; dot: string }> = [
  { key: "all", label: "All Files", dot: "#a1a1aa" },
  { key: "pdf", label: "PDF", dot: "#f87171" },
  { key: "docx", label: "Word", dot: "#60a5fa" },
  { key: "txt", label: "Text", dot: "#94a3b8" },
  { key: "md", label: "Markdown", dot: "#a78bfa" },
  { key: "failed", label: "Unindexed", dot: "#fbbf24" },
];

function loadSettings(): UiSettings {
  try {
    const raw = JSON.parse(localStorage.getItem(SETTINGS_KEY) || "null");
    if (!raw || typeof raw !== "object") return DEFAULT_SETTINGS;
    return {
      theme: ["system", "light", "dark"].includes(raw.theme) ? raw.theme : "dark",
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
  const [scopeOpen, setScopeOpen] = useState(false);
  const [results, setResults] = useState<SearchHit[]>([]);
  const [selectedHit, setSelectedHit] = useState<SearchHit | null>(null);
  const [summary, setSummary] = useState("");
  const [searchError, setSearchError] = useState<string | null>(null);
  const [isSearching, setIsSearching] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const [splashEntry, setSplashEntry] = useState<SplashEntryMode>(() => loadSavedSplashEntry());
  const [introDone, setIntroDone] = useState(false);
  const [modal, setModal] = useState<"none" | "recovery" | "diagnostics" | "settings">("none");

  const searchDockRef = useRef<HTMLDivElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const scopeMenuRef = useRef<HTMLDivElement>(null);
  const latestSearchSeq = useRef(0);
  const debounceTimer = useRef<number | null>(null);
  const warmedPidRef = useRef<number | null>(null);
  const warmupInFlightRef = useRef(false);
  const prevStartingUpRef = useRef<boolean>(false);

  const handleSelectSplashEntry = useCallback((mode: SplashEntryMode) => {
    setSplashEntry(mode);
    saveSplashEntry(mode);
  }, []);

  // Apply light/dark/system glass theme to document root.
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

  // Close scope lens popover when clicking outside.
  useEffect(() => {
    if (!scopeOpen) return;
    const onPointerDown = (e: MouseEvent) => {
      if (scopeMenuRef.current && !scopeMenuRef.current.contains(e.target as Node)) {
        setScopeOpen(false);
      }
    };
    document.addEventListener("mousedown", onPointerDown);
    return () => document.removeEventListener("mousedown", onPointerDown);
  }, [scopeOpen]);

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
          if (!warmupInFlightRef.current && warmedPidRef.current !== pid) {
            warmupInFlightRef.current = true;
            void warmupModel()
              .then((w) => {
                if (w.ok && (w.started || w.model_loaded || w.model_loading)) {
                  warmedPidRef.current = pid;
                  void refreshStatus();
                }
              })
              .catch(() => {})
              .finally(() => {
                warmupInFlightRef.current = false;
              });
          }
        }
        setStatus((prev) =>
          prev ?? {
            ok: true,
            ready: Boolean(hello.ready),
            starting_up: !Boolean(hello.ready),
            model_loaded:
              typeof hello.model_loaded === "boolean" ? hello.model_loaded : undefined,
            model_loading:
              typeof hello.model_loading === "boolean" ? hello.model_loading : undefined,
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

    const register = (start: () => Promise<() => void>) => {
      try {
        void start()
          .then((fn) => {
            if (cancelled) fn();
            else unlisteners.push(fn);
          })
          .catch(() => {});
      } catch {
        // Ignore when running outside Tauri (e.g. browser preview).
      }
    };

    register(() =>
      onDaemonExited((reason) => {
        if (reason === "explicit_shutdown") {
          void closeGuiOnly();
          return;
        }
        setEngineStopped(true);
        exitTimer = window.setTimeout(() => void closeGuiOnly(), 1500);
      }),
    );
    register(() => onTrayReconcile(() => void refreshStatus()));

    return () => {
      cancelled = true;
      if (exitTimer != null) window.clearTimeout(exitTimer);
      for (const fn of unlisteners) fn();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Fallback warmup trigger for cold auto-starts.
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
          void refreshStatus();
        }
      })
      .catch(() => {})
      .finally(() => {
        warmupInFlightRef.current = false;
      });
  }, [
    status?.daemon_pid,
    status?.model_loaded,
    status?.model_loading,
    status?.ready,
    status?.starting_up,
    engineStopped,
    refreshStatus,
  ]);

  // Adaptive status polling: 500 ms busy / 2000 ms idle, survives minimize/hide.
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
        if (document.hidden) schedule();
        else void refreshStatus();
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
        setSelectedHit(null);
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
        setSelectedHit(null);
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
        if (seq !== latestSearchSeq.current) return;
        setIsSearching(false);
        if (!res.ok) {
          const msg = res.message || res.error || "Search unavailable.";
          setResults([]);
          setSelectedHit(null);
          setSearchError(msg);
          setSummary(msg);
          return;
        }
        const hits = res.results ?? [];
        setResults(hits);
        setSelectedHit((prev) =>
          prev && hits.some((h) => h.path === prev.path) ? prev : null,
        );
        setSearchError(null);
        setSummary("");
      } catch (err) {
        if (seq === latestSearchSeq.current) {
          const msg = String(err);
          setIsSearching(false);
          setResults([]);
          setSelectedHit(null);
          setSearchError(msg);
          setSummary(msg);
        }
      }
    },
    [status?.recovery_state, status?.starting_up],
  );

  // 200 ms typing debounce.
  useEffect(() => {
    if (debounceTimer.current != null) window.clearTimeout(debounceTimer.current);
    if (!query.trim()) {
      latestSearchSeq.current += 1;
      setIsSearching(false);
      setResults([]);
      setSelectedHit(null);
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

  // Auto-rerun search when `status.starting_up` flips true -> false.
  useEffect(() => {
    const isStarting = Boolean(status?.starting_up);
    const wasStarting = prevStartingUpRef.current;
    prevStartingUpRef.current = isStarting;
    if (wasStarting && !isStarting && query.trim()) {
      if (debounceTimer.current != null) window.clearTimeout(debounceTimer.current);
      void runSearch(query, limit);
    }
  }, [status?.starting_up, query, limit, runSearch]);

  const handleOpen = useCallback((p: string) => {
    void openFile(p)
      .then(() => setActionError(null))
      .catch((e) => setActionError(String(e)));
  }, []);

  const handleReveal = useCallback((p: string) => {
    void revealFile(p)
      .then(() => setActionError(null))
      .catch((e) => setActionError(String(e)));
  }, []);

  const handleCopy = useCallback((p: string) => {
    void navigator.clipboard
      .writeText(p)
      .then(() => setActionError(null))
      .catch((e) => setActionError(String(e)));
  }, []);

  const handleRetry = useCallback(
    (p: string) => {
      void retryFailed(p)
        .then((res) => {
          if (!res.ok) setActionError(res.message || "Could not queue retry for file.");
          else {
            setActionError(null);
            void refreshStatus();
          }
        })
        .catch((e) => setActionError(String(e)));
    },
    [refreshStatus],
  );

  const handleReconcile = useCallback(() => {
    void triggerReconcile()
      .then((res) => {
        if (!res.ok) {
          setActionError(String(res.message || res.error || "Could not start reconciliation."));
        } else {
          setActionError(null);
        }
        void refreshStatus();
      })
      .catch((err) => setActionError(String(err)));
  }, [refreshStatus]);

  const handleCheckHealth = useCallback(() => {
    void checkHealth()
      .then((res) => {
        if (!res.ok) setActionError(String(res.message || res.error || "Health check failed."));
        else setActionError(null);
        void refreshStatus();
      })
      .catch((err) => setActionError(String(err)));
  }, [refreshStatus]);

  const handleRetryAllFailed = useCallback(() => {
    void retryFailed()
      .then((res) => {
        if (!res.ok) setActionError(res.message || "Could not queue retries.");
        else {
          setActionError(null);
          void refreshStatus();
        }
      })
      .catch((err) => setActionError(String(err)));
  }, [refreshStatus]);

  // Global keyboard shortcuts (including Enter to open inspected file & clean Esc layering).
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (
        (e.ctrlKey || e.metaKey) &&
        (e.key.toLowerCase() === "k" || (e.key.toLowerCase() === "f" && modal === "none"))
      ) {
        e.preventDefault();
        searchInputRef.current?.focus();
        searchInputRef.current?.select();
      } else if (e.key === "Escape") {
        if (scopeOpen) setScopeOpen(false);
        else if (modal !== "none") setModal("none");
        else if (selectedHit) setSelectedHit(null);
        else if (query) setQuery("");
      } else if (
        e.key === "Enter" &&
        selectedHit &&
        modal === "none" &&
        document.activeElement !== searchInputRef.current
      ) {
        e.preventDefault();
        handleOpen(selectedHit.path);
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "r") {
        e.preventDefault();
        handleReconcile();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [scopeOpen, modal, selectedHit, query, handleOpen, handleReconcile]);

  const filterCounts = useMemo(() => {
    return {
      all: results.length,
      pdf: results.filter((h) => !h.is_failed && (h.extension || "").toLowerCase() === ".pdf")
        .length,
      docx: results.filter((h) => !h.is_failed && (h.extension || "").toLowerCase() === ".docx")
        .length,
      txt: results.filter((h) => !h.is_failed && (h.extension || "").toLowerCase() === ".txt")
        .length,
      md: results.filter((h) => !h.is_failed && (h.extension || "").toLowerCase() === ".md")
        .length,
      failed: results.filter((h) => Boolean(h.is_failed)).length,
    };
  }, [results]);

  const { indexedHits, failedHits, topScore } = useMemo(() => {
    const filtered = results.filter((hit) => {
      if (filter === "all") return true;
      if (filter === "failed") return Boolean(hit.is_failed);
      return !hit.is_failed && (hit.extension || "").toLowerCase() === `.${filter}`;
    });
    const indexed = filtered.filter((h) => !h.is_failed);
    const maxSc = indexed.reduce(
      (max, h) => (h.score != null && h.score > max ? h.score : max),
      0,
    );
    return {
      indexedHits: indexed,
      failedHits: filtered.filter((h) => h.is_failed),
      topScore: maxSc,
    };
  }, [results, filter]);

  const state = status?.recovery_state || "UNCONFIGURED";
  const searchDisabled = SEARCH_DISABLED_STATES.has(state) || Boolean(status?.migration_required);
  const needsSetup =
    Boolean(status?.migration_required) || (state === "UNCONFIGURED" && Boolean(status?.ready));
  const failedCount = status?.failed_files?.length ?? 0;
  const activeScopeMeta = SCOPE_OPTIONS.find((s) => s.key === filter) || SCOPE_OPTIONS[0];

  function saveUiSettings(next: UiSettings) {
    setSettings(next);
    setLimit(next.defaultLimit);
    localStorage.setItem(SETTINGS_KEY, JSON.stringify(next));
  }

  function handleQuickTheme(nextTheme: ThemePreference) {
    saveUiSettings({ ...settings, theme: nextTheme });
  }

  function triggerImmediateSearch() {
    if (debounceTimer.current != null) window.clearTimeout(debounceTimer.current);
    void runSearch(query, limit);
  }

  const isIdleCenter =
    !query.trim() && !connectError && !(searchDisabled && state !== "UNCONFIGURED");

  return (
    <>
      <SpaceCanvas3D />

      <div className={`app-shell ${introDone ? "" : "intro-hidden"}`}>
        <header className="top-bar">
          <div className="brand-group">
            <span className="brand-mark" aria-hidden="true">
              <img src="/favicon.png" width={20} height={20} alt="" />
            </span>
            <span className="brand-title">Big-one</span>
          </div>

          <HoverPreviewNav
            status={status}
            failedCount={failedCount}
            limit={limit}
            theme={settings.theme}
            autoStartDaemon={settings.autoStartDaemon}
            splashEntry={splashEntry}
            onFocusSearch={() => {
              searchInputRef.current?.focus();
              searchInputRef.current?.select();
            }}
            onSelectFilter={(nextFilter) => setFilter(nextFilter)}
            onOpenRecovery={() => setModal("recovery")}
            onOpenDiagnostics={() => setModal("diagnostics")}
            onOpenSettings={() => setModal("settings")}
            onCheckHealth={handleCheckHealth}
            onReconcile={handleReconcile}
            onRetryAllFailed={handleRetryAllFailed}
            onSelectTheme={handleQuickTheme}
            onSelectSplashEntry={handleSelectSplashEntry}
            onStopEngine={() => void stopEngineAndQuit()}
          />

          <span className={`badge ${engineStopped || connectError ? "error" : "ok"}`}>
            <span className={`badge-dot ${engineStopped || connectError ? "" : "pulse"}`} />
            {engineStopped || connectError ? "Stopped" : "Offline"}
          </span>
        </header>

        <main className={`main-area ${isIdleCenter ? "is-idle-center" : ""}`}>
          <div className={`workspace-layout ${selectedHit ? "has-drawer" : ""}`}>
            <div className="workspace-core">
              {engineStopped && (
                <div className="banner error">
                  <strong>Big-one background engine stopped.</strong> Closing window…
                </div>
              )}

              {!engineStopped && state === "TEMPORARILY_UNAVAILABLE" && (
                <div className="banner warn">
                  <span className="spacer">
                    Folder is temporarily unavailable (
                    {status?.last_health_reason || "access issue"}). Index preserved; search stays
                    enabled.
                  </span>
                  <button className="btn-sm" onClick={handleCheckHealth}>
                    Re-check
                  </button>
                </div>
              )}

              {!engineStopped && state === "RECOVERING_SAME_VOLUME" && (
                <div className="banner info">
                  <span className="spacer">
                    Same-volume recovery in progress — reusing existing vectors. This may take some
                    time; you can close this window and it will keep working in the background.
                  </span>
                  <button className="btn-sm" onClick={() => setModal("recovery")}>
                    Manage
                  </button>
                </div>
              )}

              {isIdleCenter && (
                <div className="idle-hero">
                  <h1 className="hero-title">Search your files.</h1>
                  <p className="hero-sub">
                    {!status
                      ? "Connecting to local Big-one engine…"
                      : status.starting_up
                        ? status.message || "Scanning your folder for offline changes…"
                        : "Instant private hybrid search across your local folders. Nothing leaves this PC."}
                  </p>
                </div>
              )}

              {/* Unified Floating Command Dock with Integrated Scope Lens (NO pill row clutter!) */}
              <div
                ref={searchDockRef}
                className="command-dock"
                data-disabled={String(!status || searchDisabled || engineStopped)}
              >
                <div className="dock-inner">
                <svg
                  className="search-icon"
                  width="19"
                  height="19"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  aria-hidden="true"
                >
                  <circle cx="11" cy="11" r="7" />
                  <path d="M20 20l-3.6-3.6" />
                </svg>

                <input
                  ref={searchInputRef}
                  type="search"
                  className="search-input"
                  placeholder="Search documents, notes, or concepts…"
                  value={query}
                  disabled={!status || searchDisabled || engineStopped}
                  onChange={(e) => setQuery(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      triggerImmediateSearch();
                    }
                  }}
                />

                {/* Minimal Integrated Scope Popover Lens */}
                <div className="scope-wrap" ref={scopeMenuRef}>
                  <button
                    type="button"
                    className={`scope-trigger ${filter !== "all" ? "is-filtered" : ""}`}
                    onClick={() => setScopeOpen((v) => !v)}
                    aria-haspopup="menu"
                    aria-expanded={scopeOpen}
                    title="Filter file type"
                  >
                    <span
                      className="scope-dot"
                      style={{ background: activeScopeMeta.dot }}
                    />
                    <span>{activeScopeMeta.label}</span>
                    <svg
                      width="12"
                      height="12"
                      viewBox="0 0 16 16"
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="1.8"
                      aria-hidden="true"
                    >
                      <path d="M4 6l4 4 4-4" strokeLinecap="round" strokeLinejoin="round" />
                    </svg>
                  </button>

                  {scopeOpen && (
                    <div className="scope-popover glass-strong" role="menu">
                      {SCOPE_OPTIONS.map((opt) => {
                        const count = filterCounts[opt.key];
                        const isActive = filter === opt.key;
                        return (
                          <button
                            key={opt.key}
                            type="button"
                            role="menuitem"
                            className={`scope-option ${isActive ? "is-active" : ""}`}
                            onClick={() => {
                              setFilter(opt.key);
                              setScopeOpen(false);
                            }}
                          >
                            <span
                              className="scope-dot"
                              style={{ background: opt.dot }}
                            />
                            <span className="spacer">{opt.label}</span>
                            {results.length > 0 && (
                              <span className="mono scope-count">{count}</span>
                            )}
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>

                <select
                  className="limit-select"
                  value={limit}
                  aria-label="Result limit"
                  onChange={(e) => setLimit(Number(e.target.value))}
                >
                  {[5, 10, 20, 50].map((lim) => (
                    <option key={lim} value={lim}>
                      {lim}
                    </option>
                  ))}
                </select>

                <button
                  className="primary dock-go-btn"
                  disabled={!status || searchDisabled || engineStopped}
                  onClick={triggerImmediateSearch}
                  aria-label="Run search"
                >
                  Go
                </button>
                </div>
              </div>

              {(isSearching || actionError || (results.length > 0 && !isIdleCenter) || summary) && (
                <div className="meta-strip">
                  <span className={`status-strip mono ${actionError ? "is-error" : ""}`}>
                    {isSearching
                      ? "Searching…"
                      : actionError
                        ? actionError
                        : results.length > 0
                          ? `${indexedHits.length} indexed · ${failedHits.length} unindexed`
                          : summary}
                  </span>
                  {selectedHit && (
                    <span className="subtle">
                      Press <span className="kbd">Enter</span> to open ·{" "}
                      <span className="kbd">Esc</span> to dismiss
                    </span>
                  )}
                </div>
              )}

              {connectError ? (
                <div className="card empty-state reveal" style={{ borderColor: "var(--err-bd)" }}>
                  <div className="empty-title">Engine Not Running</div>
                  <div className="empty-sub">{connectError}</div>
                  <button className="primary" onClick={() => void connect(true)}>
                    Start Engine &amp; Retry
                  </button>
                </div>
              ) : searchDisabled && state !== "UNCONFIGURED" ? (
                <div className="card empty-state reveal" style={{ borderColor: "var(--err-bd)" }}>
                  <div className="empty-title">Search Temporarily Disabled</div>
                  <div className="empty-sub">
                    {status?.search_message ||
                      status?.message ||
                      status?.recovery_prompt ||
                      "Search is paused during root recovery."}{" "}
                    This may take some time — you can close this window and it will keep working in
                    the background.
                  </div>
                  <button className="primary" onClick={() => setModal("recovery")}>
                    Go to Recovery
                  </button>
                </div>
              ) : !query.trim() ? (
                <div className="shortcut-hints">
                  <span>
                    <span className="kbd">Ctrl+K</span> Focus
                  </span>
                  <span>
                    <span className="kbd">Click</span> Inspect card
                  </span>
                  <span>
                    <span className="kbd">Double-click</span> Open file
                  </span>
                  <span>
                    <span className="kbd">Ctrl+R</span> Reconcile
                  </span>
                </div>
              ) : status?.starting_up ? (
                <div className="card empty-state reveal">
                  <span className="spinner lg" style={{ color: "var(--accent-bright)" }} />
                  <div className="empty-title">Starting up — scanning for offline changes…</div>
                  <div className="empty-sub">
                    {status.message ||
                      "Your search will run automatically as soon as startup finishes."}{" "}
                    This may take some time — you can close this window and it will keep working in
                    the background.
                  </div>
                </div>
              ) : searchError ? (
                <div className="card empty-state reveal" style={{ borderColor: "var(--err-bd)" }}>
                  <div className="empty-title">Search unavailable</div>
                  <div className="empty-sub">{searchError}</div>
                </div>
              ) : isSearching && results.length === 0 ? (
                <div className="card empty-state">
                  <span className="spinner lg" style={{ color: "var(--accent-bright)" }} />
                  <div className="empty-title">Searching…</div>
                </div>
              ) : indexedHits.length === 0 && failedHits.length === 0 ? (
                <div className="card empty-state reveal">
                  <div className="empty-title">No matching files found</div>
                  <div className="empty-sub">
                    Try different keywords or switch the Scope lens back to All Files.
                  </div>
                </div>
              ) : (
                <div className="results-scroll">
                  {indexedHits.length > 0 && (
                    <>
                      <div className="section-header">
                        INDEXED · {indexedHits.length}
                      </div>
                      <div className="results-grid">
                        {indexedHits.map((hit, idx) => (
                          <ResultCard
                            key={hit.path}
                            hit={hit}
                            topScore={topScore}
                            index={idx}
                            selected={selectedHit?.path === hit.path}
                            selectedRoot={status?.selected_root}
                            onSelect={setSelectedHit}
                            onOpen={handleOpen}
                          />
                        ))}
                      </div>
                    </>
                  )}
                  {failedHits.length > 0 && (
                    <>
                      <div className="section-header warn">
                        UNINDEXED · {failedHits.length}
                      </div>
                      <div className="results-grid">
                        {failedHits.map((hit, idx) => (
                          <ResultCard
                            key={hit.path}
                            hit={hit}
                            index={indexedHits.length + idx}
                            selected={selectedHit?.path === hit.path}
                            selectedRoot={status?.selected_root}
                            onSelect={setSelectedHit}
                            onOpen={handleOpen}
                          />
                        ))}
                      </div>
                    </>
                  )}
                </div>
              )}
            </div>

            {selectedHit && (
              <FileActionDrawer
                hit={selectedHit}
                topScore={topScore}
                selectedRoot={status?.selected_root}
                onClose={() => setSelectedHit(null)}
                onOpen={handleOpen}
                onReveal={handleReveal}
                onCopy={handleCopy}
                onRetry={handleRetry}
              />
            )}
          </div>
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
            onClose={() => setModal("none")}
          />
        )}

        <StartupActivityToast
          visible={introDone}
          status={status}
          engineStopped={engineStopped}
        />

        <StartupSplash
          status={status}
          connectError={connectError}
          engineStopped={engineStopped}
          needsSetup={needsSetup}
          targetRef={searchDockRef}
          entryMode={splashEntry}
          onComplete={() => setIntroDone(true)}
        />
      </div>
    </>
  );
}
