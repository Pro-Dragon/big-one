import { useState } from "react";
import { pickFolder, setupRoot } from "../api";
import { describeValidationReason } from "../types";

interface SetupViewProps {
  pendingMigrationRoots?: string[];
  onDone: () => void;
}

export function SetupView({ pendingMigrationRoots = [], onDone }: SetupViewProps) {
  const [path, setPath] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const isMigration = pendingMigrationRoots.length > 0;

  async function handleBrowse() {
    const picked = await pickFolder("Select Folder to Index");
    if (picked) {
      setPath(picked);
      setError(null);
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
    <div className="modal-backdrop">
      <div className="modal" style={{ width: "min(560px, 100%)" }}>
        <h2>{isMigration ? "Resolve Legacy Folders" : "Welcome to Big-one"}</h2>
        {isMigration ? (
          <>
            <p className="muted" style={{ margin: 0 }}>
              Older data contains multiple non-nested folders. Existing records are preserved; choose
              one parent folder explicitly via recovery/CLI.
            </p>
            <div className="card">
              {pendingMigrationRoots.map((r) => (
                <div key={r} className="muted">
                  {r}
                </div>
              ))}
            </div>
          </>
        ) : (
          <p className="muted" style={{ margin: 0 }}>
            Select one parent folder on your PC. Big-one indexes files offline and privately — nothing
            leaves your computer.
          </p>
        )}

        <div className="card muted">
          <div>Supported: .pdf, .docx, .txt, .md</div>
          <div>Ignored: Office ~$ lock files, dot-folders, .git, node_modules, symlinks &amp; junctions</div>
          <div>Privacy: Local SQLite + LanceDB only. No cloud upload, no stored snippets.</div>
        </div>

        <div className="row">
          <input
            type="text"
            className="spacer"
            value={path}
            onChange={(e) => setPath(e.target.value)}
            placeholder="e.g. C:\Users\You\Documents"
          />
          <button onClick={handleBrowse}>Browse…</button>
        </div>

        {error && <div className="banner error">{error}</div>}

        <div className="row">
          <span className="spacer" />
          <button className="primary" onClick={handleSubmit} disabled={busy || isMigration}>
            {busy ? "Starting…" : "Start Indexing"}
          </button>
        </div>
      </div>
    </div>
  );
}

