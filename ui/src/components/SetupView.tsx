import { useState } from "react";
import { pickFolder, setupRoot } from "../api";
import { describeValidationReason } from "../types";

interface SetupViewProps {
  pendingMigrationRoots?: string[];
  onDone: () => void;
}

/**
 * Full-page Graphite Studio first-run setup canvas.
 * Matches the main search launcher with a centered Folder Dock, honest inline validation,
 * a crisp 3-column summary strip, and safe legacy multi-root migration handling.
 */
export function SetupView({ pendingMigrationRoots = [], onDone }: SetupViewProps) {
  const [path, setPath] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const isMigration = pendingMigrationRoots.length > 0;

  async function handleBrowse() {
    try {
      const picked = await pickFolder("Select Folder to Index");
      if (picked) {
        setPath(picked);
        setError(null);
      }
    } catch (err) {
      setError(String(err));
    }
  }

  async function handleSubmit() {
    const trimmed = path.trim();
    if (!trimmed) {
      setError(describeValidationReason("missing_path"));
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const res = await setupRoot(trimmed);
      if (res.ok && res.valid) {
        onDone();
      } else {
        setError(res.message || describeValidationReason(res.reason));
      }
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="setup-screen" role="dialog" aria-modal="true" aria-labelledby="setup-title">
      <div className="graphite-backdrop" aria-hidden="true">
        <div className="graphite-keylight" />
        <div className="graphite-grid" />
        <div className="graphite-grain" />
      </div>

      <header className="setup-topbar">
        <div className="brand-group">
          <span className="brand-mark" aria-hidden="true">
            <img src="/favicon.png" width={20} height={20} alt="" />
          </span>
          <span className="brand-title">Big-one</span>
        </div>

        <span className="badge ok">
          <span className="badge-dot" />
          Local · Offline
        </span>
      </header>

      <main className="setup-stage">
        <div className="setup-wrap">
          <div className="setup-header">
            <div className={`setup-emblem ${isMigration ? "is-warn" : ""}`} aria-hidden="true">
              {isMigration ? (
                <svg
                  width="20"
                  height="20"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.9"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                >
                  <path d="M12 9v4m0 4h.01" />
                  <path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z" />
                </svg>
              ) : (
                <svg
                  width="20"
                  height="20"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.9"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                >
                  <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z" />
                </svg>
              )}
            </div>

            <div className="setup-kicker mono">
              <span>{isMigration ? "RECOVERY" : "FIRST RUN"}</span>
              <span className="sep">/</span>
              <span>{isMigration ? "MULTIPLE ROOTS" : "01 · CHOOSE FOLDER"}</span>
            </div>

            <h1 id="setup-title" className="setup-title">
              {isMigration ? "Resolve legacy folders." : "Choose a folder to index."}
            </h1>
            <p className="setup-sub">
              {isMigration
                ? "Older data contains multiple non-nested folders. Existing records are preserved — select one parent folder explicitly via recovery or CLI."
                : "Select one parent folder on this PC. Big-one indexes files privately and offline — nothing leaves your device."}
            </p>
          </div>

          {isMigration && (
            <div className="migration-box">
              {pendingMigrationRoots.map((r) => (
                <div key={r} className="migration-item mono">
                  <span style={{ wordBreak: "break-all" }}>{r}</span>
                  <span className="migration-tag">preserved</span>
                </div>
              ))}
            </div>
          )}

          <div className="folder-dock-group">
            <div className={`folder-dock ${error ? "has-error" : ""}`}>
              <svg
                width="16"
                height="16"
                viewBox="0 0 24 24"
                fill="none"
                stroke="var(--subtle)"
                strokeWidth="1.9"
                strokeLinecap="round"
                strokeLinejoin="round"
                style={{ flexShrink: 0 }}
                aria-hidden="true"
              >
                <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z" />
              </svg>

              <input
                type="text"
                className="folder-dock-input mono"
                value={path}
                disabled={busy}
                onChange={(e) => {
                  setPath(e.target.value);
                  if (error) setError(null);
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !busy && !isMigration) {
                    void handleSubmit();
                  }
                }}
                placeholder="e.g. C:\Users\You\Documents"
                aria-label="Folder path to index"
              />

              <button
                type="button"
                className="folder-browse-btn"
                disabled={busy}
                onClick={() => void handleBrowse()}
              >
                Browse…
              </button>
            </div>

            {error && (
              <div className="setup-error-bar" role="alert">
                <svg
                  width="14"
                  height="14"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  style={{ flexShrink: 0 }}
                  aria-hidden="true"
                >
                  <circle cx="12" cy="12" r="9" />
                  <path d="M12 8v4m0 4h.01" />
                </svg>
                <span>{error}</span>
              </div>
            )}
          </div>

          <div className="setup-cta-row">
            <button
              type="button"
              className="primary setup-primary-btn"
              disabled={busy || isMigration}
              onClick={() => void handleSubmit()}
            >
              {busy ? (
                <>
                  <span className="spinner" aria-hidden="true" />
                  <span>Starting indexing…</span>
                </>
              ) : (
                <>
                  <span>Start Indexing</span>
                  <span style={{ opacity: 0.65 }}>→</span>
                </>
              )}
            </button>
            {busy ? (
              <div className="setup-status-line mono">
                This may take some time — you can close this window and Big-one will keep indexing
                in the background.
              </div>
            ) : (
              <div className="setup-status-line">
                Initial indexing may take some time. Once started, you can close this window and it
                will keep working in the background.
              </div>
            )}
          </div>

          <div className="setup-info-strip">
            <div className="setup-info-cell">
              <div className="setup-info-k">Supported</div>
              <div className="setup-info-v mono">.pdf · .docx · .txt · .md</div>
              <div className="setup-info-sub">Hybrid keyword + semantic search.</div>
            </div>
            <div className="setup-info-cell">
              <div className="setup-info-k">Auto-ignored</div>
              <div className="setup-info-v">Build &amp; system folders</div>
              <div className="setup-info-sub">
                .git, node_modules, target, ~$ locks, symlinks.
              </div>
            </div>
            <div className="setup-info-cell">
              <div className="setup-info-k">Privacy</div>
              <div className="setup-info-v">100% local on this PC</div>
              <div className="setup-info-sub">SQLite + LanceDB only. No uploads or snippets.</div>
            </div>
          </div>
        </div>
      </main>
    </div>
  );
}
