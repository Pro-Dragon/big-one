import { useEffect, useRef, useState } from "react";
import { formatBytes, formatTimestamp, type SearchHit } from "../types";

interface FileActionDrawerProps {
  hit: SearchHit | null;
  topScore?: number;
  selectedRoot?: string | null;
  onClose: () => void;
  onOpen: (path: string) => void;
  onReveal: (path: string) => void;
  onCopy: (path: string) => void;
  onRetry: (path: string) => void;
}

function getExtClass(ext: string, isFailed: boolean): string {
  if (isFailed) return "failed";
  const lower = ext.toLowerCase();
  if (lower === "pdf" || lower === "docx" || lower === "md" || lower === "txt") {
    return lower;
  }
  return "txt";
}

function relativeDisplay(fullPath: string, root?: string | null): string {
  if (!root) return fullPath;
  const normFull = fullPath.replace(/\//g, "\\");
  const normRoot = root.replace(/\//g, "\\").replace(/\\+$/, "");
  if (normFull.toLowerCase().startsWith(`${normRoot.toLowerCase()}\\`)) {
    return normFull.slice(normRoot.length + 1);
  }
  return fullPath;
}

/**
 * Dynamic frosted-glass slide-in inspector & launcher drawer for the selected file.
 * Keeps result cards spotless while making open/reveal/copy/retry feel tactile and instant.
 */
export function FileActionDrawer({
  hit,
  topScore = 0,
  selectedRoot,
  onClose,
  onOpen,
  onReveal,
  onCopy,
  onRetry,
}: FileActionDrawerProps) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<number | null>(null);

  useEffect(() => {
    setCopied(false);
  }, [hit?.path]);

  useEffect(() => {
    return () => {
      if (timerRef.current != null) window.clearTimeout(timerRef.current);
    };
  }, []);

  if (!hit) return null;

  const isFailed = Boolean(hit.is_failed);
  const ext = (hit.extension || "").replace(/^\./, "").toUpperCase() || "FILE";
  const extClass = getExtClass(ext, isFailed);
  const scorePct =
    !isFailed && hit.score != null && topScore > 0
      ? Math.max(12, Math.min(100, Math.round((hit.score / topScore) * 100)))
      : 0;

  function handleCopy() {
    if (!hit) return;
    onCopy(hit.path);
    setCopied(true);
    if (timerRef.current != null) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => setCopied(false), 1500);
  }

  return (
    <aside className="action-drawer glass-strong" aria-label="Selected file details">
      <div className="drawer-top">
        <span className={`ext-badge lg ${extClass}`}>{isFailed ? "FAIL" : ext}</span>
        <button
          type="button"
          className="ghost btn-sm drawer-close"
          onClick={onClose}
          aria-label="Close inspector"
        >
          ✕
        </button>
      </div>

      <div className="drawer-heading">
        <h2 className="drawer-title">{hit.title || hit.path.split(/[\\/]/).pop()}</h2>
        <div className="drawer-rel mono">{relativeDisplay(hit.path, selectedRoot)}</div>
      </div>

      {isFailed ? (
        <div className="drawer-alert">
          Filename-only match — this file could not be fully indexed yet. Retry to re-extract its
          text locally.
        </div>
      ) : (
        hit.score != null && (
          <div className="drawer-score-box">
            <div className="drawer-score-row">
              <span className="subtle">Match Relevance</span>
              <span className="mono accent-text">{hit.score.toFixed(4)}</span>
            </div>
            <div className="file-meter lg">
              <div className="file-meter-fill" style={{ width: `${scorePct}%` }} />
            </div>
          </div>
        )
      )}

      <div className="drawer-meta-grid">
        <div className="drawer-meta-item">
          <span className="subtle">Format</span>
          <span className="mono">{hit.extension ? hit.extension.toUpperCase() : "—"}</span>
        </div>
        <div className="drawer-meta-item">
          <span className="subtle">Size</span>
          <span className="mono">{isFailed ? "—" : formatBytes(hit.size)}</span>
        </div>
        <div className="drawer-meta-item span-2">
          <span className="subtle">Modified</span>
          <span className="mono">{isFailed ? "—" : formatTimestamp(hit.modified_time)}</span>
        </div>
        <div className="drawer-meta-item span-2">
          <span className="subtle">Full Path</span>
          <span className="drawer-full-path mono">{hit.path}</span>
        </div>
      </div>

      <div className="drawer-actions">
        <button
          type="button"
          className="primary drawer-open-btn"
          onClick={() => onOpen(hit.path)}
        >
          Open File
          <span className="drawer-kbd">↵</span>
        </button>

        <div className="drawer-sub-actions">
          <button type="button" onClick={() => onReveal(hit.path)}>
            Reveal
          </button>
          <button type="button" onClick={handleCopy}>
            {copied ? "Copied ✓" : "Copy Path"}
          </button>
        </div>

        {isFailed && (
          <button type="button" onClick={() => onRetry(hit.path)}>
            Retry Indexing
          </button>
        )}
      </div>

      <div className="drawer-foot subtle">
        Offline local file · zero cloud preview
      </div>
    </aside>
  );
}
