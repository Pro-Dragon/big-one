import type { SearchHit } from "../types";

interface ResultCardProps {
  hit: SearchHit;
  topScore?: number;
  index?: number;
  selected?: boolean;
  selectedRoot?: string | null;
  onSelect: (hit: SearchHit) => void;
  onOpen: (path: string) => void;
}

function relativeFolder(fullPath: string, root?: string | null): string {
  let rel = fullPath;
  if (root) {
    const normFull = fullPath.replace(/\//g, "\\");
    const normRoot = root.replace(/\//g, "\\").replace(/\\+$/, "");
    if (normFull.toLowerCase().startsWith(`${normRoot.toLowerCase()}\\`)) {
      rel = normFull.slice(normRoot.length + 1);
    }
  }
  const parts = rel.split(/[\\/]/);
  if (parts.length <= 1) return "Root";
  return parts.slice(0, -1).join(" / ");
}

function getExtClass(ext: string, isFailed: boolean): string {
  if (isFailed) return "failed";
  const lower = ext.toLowerCase();
  if (lower === "pdf" || lower === "docx" || lower === "md" || lower === "txt") {
    return lower;
  }
  return "txt";
}

/**
 * Clean, zero-clutter floating glass file card.
 * Single-click opens the dynamic FileActionDrawer; double-click opens the file immediately.
 */
export function ResultCard({
  hit,
  topScore = 0,
  index = 0,
  selected = false,
  selectedRoot,
  onSelect,
  onOpen,
}: ResultCardProps) {
  const isFailed = Boolean(hit.is_failed);
  const ext = (hit.extension || "").replace(/^\./, "").toUpperCase() || "FILE";
  const extClass = getExtClass(ext, isFailed);
  const scorePct =
    !isFailed && hit.score != null && topScore > 0
      ? Math.max(12, Math.min(100, Math.round((hit.score / topScore) * 100)))
      : 0;

  return (
    <button
      type="button"
      className={`file-card reveal ${isFailed ? "is-failed" : ""} ${selected ? "is-selected" : ""}`}
      style={{ ["--stagger" as string]: Math.min(index, 12) }}
      onClick={() => onSelect(hit)}
      onDoubleClick={() => onOpen(hit.path)}
      title={`${hit.path}\nClick to inspect · Double-click to open`}
    >
      <div className="file-card-top">
        <span className={`ext-badge ${extClass}`}>{isFailed ? "FAIL" : ext}</span>
        {!isFailed && hit.score != null ? (
          <span className="file-score mono">{hit.score.toFixed(4)}</span>
        ) : (
          <span className="file-score warn">Retry</span>
        )}
      </div>

      <div className="file-card-title">{hit.title || hit.path.split(/[\\/]/).pop()}</div>
      <div className="file-card-folder">{relativeFolder(hit.path, selectedRoot)}</div>

      {!isFailed && (
        <div className="file-meter" aria-hidden="true">
          <div className="file-meter-fill" style={{ width: `${scorePct}%` }} />
        </div>
      )}

      <span className="file-card-hint" aria-hidden="true">
        Inspect ↗
      </span>
    </button>
  );
}
