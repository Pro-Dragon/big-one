import { useEffect, useState } from "react";
import { getLogonTaskEnabled, setLogonTaskEnabled } from "../api";
import type { ThemePreference, UiSettings } from "../types";
import type { SplashEntryMode } from "./StartupSplash";

interface SettingsModalProps {
  settings: UiSettings;
  selectedRoot?: string | null;
  splashEntry: SplashEntryMode;
  onSplashEntryChange: (mode: SplashEntryMode) => void;
  onSave: (next: UiSettings) => void;
  onOpenRecovery: () => void;
  onStopEngine: () => void;
  onClose: () => void;
}

export function SettingsModal({
  settings,
  selectedRoot,
  splashEntry,
  onSplashEntryChange,
  onSave,
  onOpenRecovery,
  onStopEngine,
  onClose,
}: SettingsModalProps) {
  const [theme, setTheme] = useState<ThemePreference>(settings.theme);
  const [defaultLimit, setDefaultLimit] = useState(settings.defaultLimit);
  const [autoStartDaemon, setAutoStartDaemon] = useState(settings.autoStartDaemon);
  const [entryMode, setEntryMode] = useState<SplashEntryMode>(splashEntry);
  const [logonTask, setLogonTask] = useState(false);
  const [initialLogon, setInitialLogon] = useState(false);
  const [logonLoaded, setLogonLoaded] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    void getLogonTaskEnabled()
      .then((enabled) => {
        if (!cancelled) {
          setLogonTask(enabled);
          setInitialLogon(enabled);
          setLogonLoaded(true);
        }
      })
      .catch(() => {
        if (!cancelled) setLogonLoaded(true);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  async function handleSave() {
    setError(null);
    if (logonTask !== initialLogon) {
      try {
        await setLogonTaskEnabled(logonTask);
      } catch (err) {
        setError(`Could not update Windows logon task: ${String(err)}`);
        return;
      }
    }
    onSplashEntryChange(entryMode);
    onSave({ theme, defaultLimit, autoStartDaemon });
    onClose();
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal modal-sm" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <div>
            <h2>Settings</h2>
            <p className="modal-subtitle">
              Preferences are stored locally in this desktop client.
            </p>
          </div>
        </div>

        <div className="modal-body">
          <div className="setting-row">
            <div style={{ minWidth: 0 }}>
              <div className="setting-title">Monitored Folder</div>
              <div
                className="muted mono"
                style={{ wordBreak: "break-all", marginTop: 2 }}
              >
                {selectedRoot || "Not configured"}
              </div>
            </div>
            <button
              className="btn-sm"
              onClick={() => {
                onClose();
                onOpenRecovery();
              }}
            >
              Relocate…
            </button>
          </div>

          <div className="setting-row bordered">
            <span className="setting-title">Theme</span>
            <select
              className="bo-select"
              value={theme}
              onChange={(e) => setTheme(e.target.value as ThemePreference)}
            >
              <option value="system">System</option>
              <option value="dark">Graphite Studio (Dark)</option>
              <option value="light">Daylight Zinc (Light)</option>
            </select>
          </div>

          <div className="setting-row">
            <span className="setting-title">Startup Entry Animation</span>
            <select
              className="bo-select"
              value={entryMode}
              onChange={(e) => setEntryMode(e.target.value as SplashEntryMode)}
            >
              <option value="piston">Piston Drop (Off-screen whip)</option>
              <option value="fan">Glass Fan (Spatial domino tilt)</option>
            </select>
          </div>

          <div className="setting-row">
            <span className="setting-title">Default Search Limit</span>
            <select
              className="bo-select"
              value={defaultLimit}
              onChange={(e) => setDefaultLimit(Number(e.target.value))}
            >
              {[5, 10, 20, 50].map((lim) => (
                <option key={lim} value={lim}>
                  Top {lim} results
                </option>
              ))}
            </select>
          </div>

          <div className="setting-row bordered">
            <div>
              <div className="setting-title">Auto-start background engine</div>
              <div className="muted">Launch daemon automatically when GUI opens</div>
            </div>
            <button
              type="button"
              role="switch"
              aria-checked={autoStartDaemon}
              aria-label="Auto-start background engine when GUI opens"
              className={`switch ${autoStartDaemon ? "on" : ""}`}
              onClick={() => setAutoStartDaemon((v) => !v)}
            />
          </div>

          <div className="setting-row">
            <div>
              <div className="setting-title">Run at Windows logon</div>
              <div className="muted">Per-user autostart (BigOneUserMonitor, no Admin)</div>
            </div>
            <button
              type="button"
              role="switch"
              aria-checked={logonTask}
              aria-label="Run background engine at logon (BigOneUserMonitor)"
              disabled={!logonLoaded}
              className={`switch ${logonTask ? "on" : ""}`}
              onClick={() => setLogonTask((v) => !v)}
            />
          </div>

          <div className="card muted" style={{ lineHeight: 1.5 }}>
            <strong style={{ color: "var(--text)" }}>Offline &amp; Privacy Architecture</strong>
            <div style={{ marginTop: 4 }}>
              All indexing, embeddings (single all-MiniLM-L6-v2 inside the Python daemon), SQLite
              BM25, and LanceDB vectors stay on this PC over a local current-user-only Named Pipe.
              Closing this window keeps the background engine running.
            </div>
          </div>

          {error && <div className="banner error">{error}</div>}
        </div>

        <div className="modal-footer">
          <button className="danger" onClick={onStopEngine}>
            Stop Engine &amp; Quit
          </button>
          <span className="spacer" />
          <button onClick={onClose}>Cancel</button>
          <button className="primary" onClick={handleSave}>
            Save Settings
          </button>
        </div>
      </div>
    </div>
  );
}
