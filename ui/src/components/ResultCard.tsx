import { formatBytes, formatTimestamp, type SearchHit } from "../types";

interface ResultCardProps {
  hit: SearchHit;
  selectedRoot?: string | null;
  onOpen: (path: string) => void;
  onReveal: (path: string) => void;
  onCopy: (path: string) => void;
  onRetry: (path: string) => void;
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

export function ResultCard({
  hit,
  selectedRoot,
  onOpen,
  onReveal,
  onCopy,
  onRetry,
}: ResultCardProps) {
  const isFailed = Boolean(hit.is_failed);
  const ext = (hit.extension || "").replace(/^\./, "").toUpperCase() || "FILE";

  return (
    <div className="card result-card">
      <div className="row">
        <span className={`badge ${isFailed ? "warn" : "info"}`}>{isFailed ? "FAILED" : ext}</span>
        <span className="result-title spacer" title={hit.path}>
          {hit.title || hit.path}
        </span>
        {!isFailed && hit.score != null && (
          <span className="muted">score {hit.score.toFixed(4)}</span>
        )}
        <button onClick={() => onOpen(hit.path)}>Open</button>
        <button onClick={() => onReveal(hit.path)}>Reveal</button>
        <button onClick={() => onCopy(hit.path)}>Copy</button>
        {isFailed && <button onClick={() => onRetry(hit.path)}>Retry</button>}
      </div>
      <div className="muted" title={hit.path}>
        {relativeDisplay(hit.path, selectedRoot)}
      </div>
      <div className="muted">
        {isFailed
          ? "Filename-only match — this file could not be fully indexed yet."
          : `${formatBytes(hit.size)} · Modified ${formatTimestamp(hit.modified_time)}`}
      </div>
    </div>
  );
}

