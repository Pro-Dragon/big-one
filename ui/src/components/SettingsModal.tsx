import { useEffect, useState } from "react";
import { getLogonTaskEnabled, setLogonTaskEnabled } from "../api";
import type { ThemePreference, UiSettings } from "../types";

interface SettingsModalProps {
  settings: UiSettings;
  selectedRoot?: string | null;
  onSave: (next: UiSettings) => void;
  onOpenRecovery: () => void;
  onStopEngine: () => void;
  onClose: () => void;
}

export function SettingsModal({
  settings,
  selectedRoot,
  onSave,
  onOpenRecovery,
  onStopEngine,
  onClose,
}: SettingsModalProps) {
  const [theme, setTheme] = useState<ThemePreference>(settings.theme);
  const [defaultLimit, setDefaultLimit] = useState(settings.defaultLimit);
  const [autoStartDaemon, setAutoStartDaemon] = useState(settings.autoStartDaemon);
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
    onSave({ theme, defaultLimit, autoStartDaemon });
    onClose();
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal" style={{ width: "min(540px, 100%)" }} onClick={(e) => e.stopPropagation()}>
        <h2>Settings</h2>

        <div className="form-grid">
          <span className="muted">Monitored Folder</span>
          <div className="row">
            <span className="spacer muted" style={{ wordBreak: "break-all" }}>
              {selectedRoot || "Not configured"}
            </span>
            <button
              onClick={() => {
                onClose();
                onOpenRecovery();
              }}
            >
              Relocate…
            </button>
          </div>

          <span className="muted">Theme</span>
          <select value={theme} onChange={(e) => setTheme(e.target.value as ThemePreference)}>
            <option value="system">System</option>
            <option value="light">Light</option>
            <option value="dark">Dark</option>
          </select>

          <span className="muted">Default Search Limit</span>
          <select
            value={defaultLimit}
            onChange={(e) => setDefaultLimit(Number(e.target.value))}
          >
            {[5, 10, 20, 50].map((lim) => (
              <option key={lim} value={lim}>
                Top {lim} results
              </option>
            ))}
          </select>

          <span className="muted">Engine Launch</span>
          <label className="row" style={{ cursor: "pointer" }}>
            <input
              type="checkbox"
              checked={autoStartDaemon}
              onChange={(e) => setAutoStartDaemon(e.target.checked)}
            />
            <span>Auto-start background engine when GUI opens</span>
          </label>

          <span className="muted">Windows Startup</span>
          <label className="row" style={{ cursor: "pointer" }}>
            <input
              type="checkbox"
              disabled={!logonLoaded}
              checked={logonTask}
              onChange={(e) => setLogonTask(e.target.checked)}
            />
            <span>Run background engine at logon (BigOneUserMonitor)</span>
          </label>
        </div>

        <div className="card muted">
          <strong>Offline &amp; Privacy Architecture</strong>
          <div style={{ marginTop: 4 }}>
            All indexing, embeddings (single all-MiniLM-L6-v2 inside the Python daemon), SQLite BM25,
            and LanceDB vectors stay on this PC over a local current-user-only Named Pipe. Closing this
            window keeps the background engine running.
          </div>
        </div>

        {error && <div className="banner error">{error}</div>}

        <div className="row">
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

