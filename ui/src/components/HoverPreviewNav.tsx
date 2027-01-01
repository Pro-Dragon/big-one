import { useEffect, useRef, useState } from "react";
import type { DaemonStatus, FilterKey, ThemePreference } from "../types";
import type { SplashEntryMode } from "./StartupSplash";

export type NavPanelKey = "search" | "folder" | "diagnostics" | "settings";

interface HoverPreviewNavProps {
  status: DaemonStatus | null;
  failedCount: number;
  limit: number;
  theme: ThemePreference;
  autoStartDaemon: boolean;
  splashEntry: SplashEntryMode;
  onFocusSearch: () => void;
  onSelectFilter: (filter: FilterKey) => void;
  onOpenRecovery: () => void;
  onOpenDiagnostics: () => void;
  onOpenSettings: () => void;
  onCheckHealth: () => void;
  onReconcile: () => void;
  onRetryAllFailed: () => void;
  onSelectTheme: (theme: ThemePreference) => void;
  onSelectSplashEntry: (mode: SplashEntryMode) => void;
  onStopEngine: () => void;
}

const NAV_ITEMS: Array<{ key: NavPanelKey; label: string }> = [
  { key: "search", label: "Search" },
  { key: "folder", label: "Folder" },
  { key: "diagnostics", label: "Diagnostics" },
  { key: "settings", label: "Settings" },
];

export function HoverPreviewNav({
  status,
  failedCount,
  limit,
  theme,
  autoStartDaemon,
  splashEntry,
  onFocusSearch,
  onSelectFilter,
  onOpenRecovery,
  onOpenDiagnostics,
  onOpenSettings,
  onCheckHealth,
  onReconcile,
  onRetryAllFailed,
  onSelectTheme,
  onSelectSplashEntry,
  onStopEngine,
}: HoverPreviewNavProps) {
  const [activeKey, setActiveKey] = useState<NavPanelKey | null>(null);
  const [prevKey, setPrevKey] = useState<NavPanelKey | null>(null);
  const [direction, setDirection] = useState<"left" | "right">("right");
  const [glider, setGlider] = useState<{ left: number; width: number; visible: boolean }>({
    left: 0,
    width: 0,
    visible: false,
  });
  const [panelHeight, setPanelHeight] = useState<number | undefined>(undefined);

  const trackRef = useRef<HTMLElement>(null);
  const btnRefs = useRef<Record<NavPanelKey, HTMLButtonElement | null>>({
    search: null,
    folder: null,
    diagnostics: null,
    settings: null,
  });
  const slideRefs = useRef<Record<NavPanelKey, HTMLDivElement | null>>({
    search: null,
    folder: null,
    diagnostics: null,
    settings: null,
  });
  const closeTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (closeTimerRef.current != null) window.clearTimeout(closeTimerRef.current);
    };
  }, []);

  // Close on Esc when preview is open.
  useEffect(() => {
    if (!activeKey) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        closeNow();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [activeKey]);

  // Measure target slide height so the shared glass container morphs smoothly.
  useEffect(() => {
    if (!activeKey) return;
    const el = slideRefs.current[activeKey];
    if (!el) return;
    const raf = window.requestAnimationFrame(() => {
      setPanelHeight(el.scrollHeight);
    });
    return () => window.cancelAnimationFrame(raf);
  }, [activeKey, status, failedCount, theme, autoStartDaemon, splashEntry]);

  function openPanel(key: NavPanelKey) {
    if (closeTimerRef.current != null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }

    const track = trackRef.current;
    const btn = btnRefs.current[key];
    if (track && btn) {
      const tr = track.getBoundingClientRect();
      const br = btn.getBoundingClientRect();
      setGlider({ left: br.left - tr.left, width: br.width, visible: true });
    }

    if (activeKey && activeKey !== key) {
      const fromIdx = NAV_ITEMS.findIndex((item) => item.key === activeKey);
      const toIdx = NAV_ITEMS.findIndex((item) => item.key === key);
      setDirection(toIdx >= fromIdx ? "right" : "left");
      setPrevKey(activeKey);
    }
    setActiveKey(key);
  }

  function scheduleClose() {
    if (closeTimerRef.current != null) window.clearTimeout(closeTimerRef.current);
    closeTimerRef.current = window.setTimeout(() => {
      closeNow();
    }, 170);
  }

  function closeNow() {
    if (closeTimerRef.current != null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
    setActiveKey(null);
    setPrevKey(null);
    setGlider((g) => ({ ...g, visible: false }));
  }

  function handleTriggerClick(key: NavPanelKey) {
    closeNow();
    if (key === "search") onFocusSearch();
    else if (key === "folder") onOpenRecovery();
    else if (key === "diagnostics") onOpenDiagnostics();
    else onOpenSettings();
  }

  function slideClass(key: NavPanelKey): string {
    if (activeKey === key) return "hover-slide is-active";
    if (prevKey === key && activeKey !== null) {
      return direction === "right" ? "hover-slide exit-left" : "hover-slide exit-right";
    }
    return "hover-slide exit-right";
  }

  const recoveryState = status?.recovery_state || "UNCONFIGURED";
  const stateTone =
    recoveryState === "ACTIVE"
      ? "ok"
      : recoveryState === "TEMPORARILY_UNAVAILABLE"
        ? "warn"
        : recoveryState === "UNCONFIGURED"
          ? "muted"
          : "error";
  const modelLabel = status?.model_loading
    ? "Loading"
    : status?.model_loaded
      ? "Ready"
      : "Cold";

  return (
    <>
      <nav
        ref={trackRef}
        className="nav-track"
        aria-label="Workspace navigation"
        onMouseLeave={scheduleClose}
      >
        <div
          className={`nav-glider ${glider.visible ? "is-visible" : ""}`}
          style={{
            width: glider.width,
            transform: `translateX(${glider.left}px)`,
          }}
          aria-hidden="true"
        />
        {NAV_ITEMS.map((item) => {
          const isActive = activeKey === item.key;
          const isDisabled = item.key === "diagnostics" && !status;
          return (
            <button
              key={item.key}
              ref={(el) => {
                btnRefs.current[item.key] = el;
              }}
              type="button"
              disabled={isDisabled}
              className={`nav-trigger ${isActive ? "is-active" : ""}`}
              onMouseEnter={() => {
                if (!isDisabled) openPanel(item.key);
              }}
              onFocus={() => {
                if (!isDisabled) openPanel(item.key);
              }}
              onClick={() => handleTriggerClick(item.key)}
            >
              <span>{item.label}</span>
              {item.key === "diagnostics" && failedCount > 0 && (
                <span className="failed-dot" aria-label={`${failedCount} failed`} />
              )}
              <svg
                className="nav-chevron"
                viewBox="0 0 16 16"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.8"
                aria-hidden="true"
              >
                <path d="M4 6l4 4 4-4" strokeLinecap="round" strokeLinejoin="round" />
              </svg>
            </button>
          );
        })}
      </nav>

      <div className={`hover-veil ${activeKey ? "is-open" : ""}`} aria-hidden="true" />

      <div className="hover-panel-anchor">
        <div
          className={`hover-panel-shell glass-strong ${activeKey ? "is-open" : ""}`}
          onMouseEnter={() => {
            if (closeTimerRef.current != null) {
              window.clearTimeout(closeTimerRef.current);
              closeTimerRef.current = null;
            }
          }}
          onMouseLeave={scheduleClose}
        >
          <div
            className="hover-viewport"
            style={panelHeight != null ? { height: panelHeight } : undefined}
          >
            {/* Slide 0 — Search */}
            <div
              ref={(el) => {
                slideRefs.current.search = el;
              }}
              className={slideClass("search")}
            >
              <div className="preview-grid">
                <div className="preview-col">
                  <div className="preview-heading">FILE FILTERS</div>
                  {(["pdf", "docx", "md", "txt"] as FilterKey[]).map((ext) => (
                    <button
                      key={ext}
                      type="button"
                      className="preview-item"
                      onClick={() => {
                        closeNow();
                        onSelectFilter(ext);
                        onFocusSearch();
                      }}
                    >
                      <span className={`ext-tile sm ${ext}`}>{ext.toUpperCase()}</span>
                      <span className="preview-copy">
                        <strong>{ext.toUpperCase()} files</strong>
                        <span className="muted">Filter active search hits</span>
                      </span>
                    </button>
                  ))}
                </div>

                <div className="preview-col">
                  <div className="preview-heading">QUICK ACTIONS</div>
                  <button
                    type="button"
                    className="preview-item"
                    onClick={() => {
                      closeNow();
                      onSelectFilter("all");
                      onFocusSearch();
                    }}
                  >
                    <span className="preview-copy">
                      <strong>Show All Types</strong>
                      <span className="muted">Clear active filter pill</span>
                    </span>
                  </button>
                  <button
                    type="button"
                    className="preview-item"
                    onClick={() => {
                      closeNow();
                      onSelectFilter("failed");
                    }}
                  >
                    <span className="preview-copy">
                      <strong>Failed Matches Only</strong>
                      <span className="muted">{failedCount} unindexed file(s)</span>
                    </span>
                  </button>
                  <button
                    type="button"
                    className="preview-item"
                    onClick={() => {
                      closeNow();
                      onReconcile();
                    }}
                  >
                    <span className="preview-copy">
                      <strong>Manual Reconcile</strong>
                      <span className="muted">Non-blocking background scan</span>
                    </span>
                  </button>
                </div>

                <div className="preview-col">
                  <div className="preview-heading">SHORTCUTS</div>
                  <div className="preview-stat-box">
                    <div className="preview-stat-row">
                      <span className="muted">Focus search</span>
                      <span className="kbd">Ctrl+K</span>
                    </div>
                    <div className="preview-stat-row">
                      <span className="muted">Reconcile</span>
                      <span className="kbd">Ctrl+R</span>
                    </div>
                    <div className="preview-stat-row">
                      <span className="muted">Clear / Close</span>
                      <span className="kbd">Esc</span>
                    </div>
                  </div>
                  <div className="subtle">
                    Hybrid BM25 + <span className="mono">all-MiniLM-L6-v2</span> offline.
                  </div>
                </div>
              </div>
            </div>

            {/* Slide 1 — Folder & Recovery */}
            <div
              ref={(el) => {
                slideRefs.current.folder = el;
              }}
              className={slideClass("folder")}
            >
              <div className="preview-grid wide-left">
                <div className="preview-col">
                  <div className="preview-heading-row">
                    <span className="preview-heading">MONITORED ROOT</span>
                    <span className={`badge ${stateTone}`}>{recoveryState.replace(/_/g, " ")}</span>
                  </div>
                  <div className="preview-stat-box">
                    <div className="mono" style={{ fontSize: 12, wordBreak: "break-all" }}>
                      {status?.selected_root || "Not configured yet"}
                    </div>
                    <div className="preview-inline-stats muted mono">
                      <span>root={status?.root_generation ?? 0}</span>
                      <span>search={status?.searchable_generation ?? 0}</span>
                      <span>cleanup={status?.pending_cleanup_count ?? 0}</span>
                    </div>
                  </div>
                  <div className="preview-two-btns">
                    <button
                      type="button"
                      className="preview-item"
                      disabled={!status}
                      onClick={() => {
                        closeNow();
                        onCheckHealth();
                      }}
                    >
                      <span className="preview-copy">
                        <strong>Re-check Health</strong>
                        <span className="muted">Verify folder availability</span>
                      </span>
                    </button>
                    <button
                      type="button"
                      className="preview-item"
                      disabled={!status}
                      onClick={() => {
                        closeNow();
                        onOpenRecovery();
                      }}
                    >
                      <span className="preview-copy">
                        <strong>Open Recovery</strong>
                        <span className="muted">Relocate or manage root</span>
                      </span>
                    </button>
                  </div>
                </div>

                <div className="preview-col">
                  <div className="preview-heading">SCOPE &amp; PRIVACY</div>
                  <div className="preview-stat-box muted" style={{ gap: 6, lineHeight: 1.45 }}>
                    <div>
                      <strong style={{ color: "var(--text)" }}>Indexed:</strong> .pdf, .docx, .txt,
                      .md
                    </div>
                    <div>
                      <strong style={{ color: "var(--text)" }}>Private:</strong> No raw document
                      snippets stored.
                    </div>
                    <div>
                      <strong style={{ color: "var(--text)" }}>Docs:</strong>{" "}
                      {(status?.indexed_documents ?? 0).toLocaleString()} indexed ·{" "}
                      {(status?.vector_chunks ?? 0).toLocaleString()} chunks
                    </div>
                  </div>
                </div>
              </div>
            </div>

            {/* Slide 2 — Diagnostics */}
            <div
              ref={(el) => {
                slideRefs.current.diagnostics = el;
              }}
              className={slideClass("diagnostics")}
            >
              <div className="preview-grid">
                <div className="preview-col">
                  <div className="preview-heading-row">
                    <span className="preview-heading">ENGINE STATUS</span>
                    <span className="badge info mono">
                      PID {status?.daemon_pid ?? "—"}
                    </span>
                  </div>
                  <div className="preview-stat-box">
                    <div className="preview-stat-row">
                      <span className="muted">Watcher</span>
                      <span className={`mono ${status?.watcher_running ? "ok-text" : ""}`}>
                        {status?.watcher_running ? "ON" : "OFF"}
                      </span>
                    </div>
                    <div className="preview-stat-row">
                      <span className="muted">Worker</span>
                      <span className={`mono ${status?.worker_running ? "ok-text" : ""}`}>
                        {status?.worker_running ? "ON" : "OFF"}
                      </span>
                    </div>
                    <div className="preview-stat-row">
                      <span className="muted">Model</span>
                      <span className={`mono ${status?.model_loaded ? "ok-text" : ""}`}>
                        {modelLabel}
                      </span>
                    </div>
                    <div className="preview-stat-row">
                      <span className="muted">Dispatch Gate</span>
                      <span className="mono">{status?.live_dispatch_held ? "HELD" : "OPEN"}</span>
                    </div>
                  </div>
                </div>

                <div className="preview-col">
                  <div className="preview-heading-row">
                    <span className="preview-heading">FAILED FILES</span>
                    <span className={`badge ${failedCount > 0 ? "warn" : "ok"}`}>
                      {failedCount}
                    </span>
                  </div>
                  {failedCount === 0 ? (
                    <div className="preview-stat-box muted">
                      All monitored documents are cleanly indexed.
                    </div>
                  ) : (
                    (status?.failed_files ?? []).slice(0, 2).map((p) => (
                      <button
                        key={p}
                        type="button"
                        className="preview-item"
                        onClick={() => {
                          closeNow();
                          onOpenDiagnostics();
                        }}
                      >
                        <span className="preview-copy">
                          <strong className="truncate">{p.split(/[\\/]/).pop()}</strong>
                          <span className="muted">Click to inspect / retry</span>
                        </span>
                      </button>
                    ))
                  )}
                </div>

                <div className="preview-col">
                  <div className="preview-heading">ACTIONS</div>
                  <button
                    type="button"
                    className="preview-item"
                    onClick={() => {
                      closeNow();
                      onReconcile();
                    }}
                  >
                    <span className="preview-copy">
                      <strong>Reconcile Now</strong>
                      <span className="muted">Scan for missed changes</span>
                    </span>
                  </button>
                  <button
                    type="button"
                    className="preview-item"
                    disabled={failedCount === 0}
                    onClick={() => {
                      closeNow();
                      onRetryAllFailed();
                    }}
                  >
                    <span className="preview-copy">
                      <strong>Retry All Failed</strong>
                      <span className="muted">Queue {failedCount} path(s)</span>
                    </span>
                  </button>
                  <button
                    type="button"
                    className="preview-item"
                    onClick={() => {
                      closeNow();
                      onOpenDiagnostics();
                    }}
                  >
                    <span className="preview-copy">
                      <strong>Open Full Diagnostics</strong>
                      <span className="muted">Metrics &amp; Operation Journal</span>
                    </span>
                  </button>
                </div>
              </div>
            </div>

            {/* Slide 3 — Settings */}
            <div
              ref={(el) => {
                slideRefs.current.settings = el;
              }}
              className={slideClass("settings")}
            >
              <div className="preview-grid">
                <div className="preview-col">
                  <div className="preview-heading">SURFACE THEME</div>
                  <button
                    type="button"
                    className={`preview-item ${theme === "dark" ? "is-selected" : ""}`}
                    onClick={() => {
                      onSelectTheme("dark");
                      closeNow();
                    }}
                  >
                    <span className="preview-copy">
                      <strong>Graphite Studio</strong>
                      <span className="muted">Matte zinc-black (default)</span>
                    </span>
                  </button>
                  <button
                    type="button"
                    className={`preview-item ${theme === "light" ? "is-selected" : ""}`}
                    onClick={() => {
                      onSelectTheme("light");
                      closeNow();
                    }}
                  >
                    <span className="preview-copy">
                      <strong>Daylight Zinc</strong>
                      <span className="muted">Clean crisp light surface</span>
                    </span>
                  </button>
                  <button
                    type="button"
                    className={`preview-item ${theme === "system" ? "is-selected" : ""}`}
                    onClick={() => {
                      onSelectTheme("system");
                      closeNow();
                    }}
                  >
                    <span className="preview-copy">
                      <strong>System</strong>
                      <span className="muted">Match Windows light/dark</span>
                    </span>
                  </button>
                </div>

                <div className="preview-col">
                  <div className="preview-heading">STARTUP ENTRY</div>
                  <button
                    type="button"
                    className={`preview-item ${splashEntry === "piston" ? "is-selected" : ""}`}
                    onClick={() => onSelectSplashEntry("piston")}
                  >
                    <span className="preview-copy">
                      <strong>Piston Drop</strong>
                      <span className="muted">Alternating off-screen whip</span>
                    </span>
                  </button>
                  <button
                    type="button"
                    className={`preview-item ${splashEntry === "fan" ? "is-selected" : ""}`}
                    onClick={() => onSelectSplashEntry("fan")}
                  >
                    <span className="preview-copy">
                      <strong>Glass Fan</strong>
                      <span className="muted">Spatial domino tilt</span>
                    </span>
                  </button>
                </div>

                <div className="preview-col">
                  <div className="preview-heading">PREFERENCES</div>
                  <div className="preview-stat-box">
                    <div className="preview-stat-row">
                      <span className="muted">Limit</span>
                      <span className="mono">Top {limit}</span>
                    </div>
                    <div className="preview-stat-row">
                      <span className="muted">Auto-start</span>
                      <span className={`mono ${autoStartDaemon ? "ok-text" : ""}`}>
                        {autoStartDaemon ? "ON" : "OFF"}
                      </span>
                    </div>
                  </div>
                  <button
                    type="button"
                    className="preview-item"
                    onClick={() => {
                      closeNow();
                      onOpenSettings();
                    }}
                  >
                    <span className="preview-copy">
                      <strong>More Settings…</strong>
                      <span className="muted">Folder, startup &amp; limits</span>
                    </span>
                  </button>
                  <button
                    type="button"
                    className="preview-item danger-item"
                    onClick={() => {
                      closeNow();
                      onStopEngine();
                    }}
                  >
                    <span className="preview-copy">
                      <strong className="err-text">Stop Engine &amp; Quit</strong>
                      <span className="muted">Stops daemon + closes GUI</span>
                    </span>
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </>
  );
}
