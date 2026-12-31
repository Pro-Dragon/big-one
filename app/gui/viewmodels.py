from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import os
from typing import Iterable

RECOVERY_SEARCH_DISABLED = frozenset({
    "RECOVERY_REQUIRED",
    "RECOVERING_SAME_VOLUME",
    "RECOVERING_CROSS_VOLUME",
    "CLEANING_OBSOLETE",
})

_VALIDATION_MESSAGES = {
    "invalid_path": "That path is empty, invalid, or uses an unsupported format.",
    "excluded_directory": "That folder is internally excluded (for example, .git, node_modules, or a system/dot directory).",
    "reparse_point": "Symlinks, junctions, and reparse points cannot be selected as the monitored folder.",
    "inaccessible": "Big-one does not have permission to read that folder.",
    "not_found": "That folder does not exist.",
    "not_a_directory": "Please select a folder, not a file.",
    "root_already_configured": "A monitored folder is already configured. Use Relocate Folder in Settings or Recovery to change it.",
    "in_flight_timeout": "Timed out waiting for active indexing or search operations to finish. Please try again.",
    "recovery_not_active": "Root recovery is not active in the current state.",
    "missing_path": "Please choose a folder first.",
}


@dataclass(frozen=True)
class StateBadge:
    label: str
    tone: str  # "ok" | "info" | "warn" | "error" | "muted"
    search_disabled: bool = False


def badge_for_status(status: dict) -> StateBadge:
    """Map a daemon ``status`` payload to a concise user-facing badge."""
    if not status:
        return StateBadge("CONNECTING", "muted")
    if status.get("migration_required"):
        return StateBadge("MIGRATION NEEDED", "error", search_disabled=True)

    state = str(status.get("recovery_state") or "UNCONFIGURED")
    if status.get("live_dispatch_held"):
        return StateBadge("CATCHING UP", "info", search_disabled=False)
    if state == "UNCONFIGURED":
        return StateBadge("SETUP NEEDED", "muted", search_disabled=True)
    if state == "TEMPORARILY_UNAVAILABLE":
        return StateBadge("TEMP UNAVAILABLE", "warn", search_disabled=False)
    if state == "RECOVERY_REQUIRED":
        return StateBadge("RECOVERY REQUIRED", "error", search_disabled=True)
    if state in ("RECOVERING_SAME_VOLUME", "RECOVERING_CROSS_VOLUME"):
        return StateBadge("RECOVERING", "info", search_disabled=is_search_disabled_state(state))
    if state == "CLEANING_OBSOLETE":
        return StateBadge("CLEANING", "info", search_disabled=True)
    if status.get("reconcile_active") or int(status.get("watchdog_pending") or 0) > 0 or int(status.get("watchdog_in_flight") or 0) > 0:
        return StateBadge("SYNCING", "info", search_disabled=False)
    return StateBadge("ACTIVE", "ok", search_disabled=False)


def is_search_disabled_state(recovery_state: str | None) -> bool:
    return str(recovery_state or "") in RECOVERY_SEARCH_DISABLED


def recommended_poll_ms(status: dict | None, *, window_visible: bool = True) -> int:
    if not window_visible:
        return 0
    if not status:
        return 500
    badge = badge_for_status(status)
    if badge.label in ("SYNCING", "CATCHING UP", "RECOVERING", "CLEANING"):
        return 500
    if status.get("model_loading"):
        return 500
    return 2000


def describe_validation_reason(reason: str | None) -> str:
    if not reason:
        return "Folder selection failed."
    return _VALIDATION_MESSAGES.get(reason, f"Rejected folder ({reason}).")


def format_file_size(size: int | float | None) -> str:
    if size is None:
        return "—"
    value = float(size)
    if value < 0:
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


def format_timestamp(ts: float | int | str | None) -> str:
    if ts is None or ts == "":
        return "—"
    try:
        dt = datetime.fromtimestamp(float(ts))
        return dt.strftime("%Y-%m-%d %H:%M")
    except (ValueError, OSError, OverflowError):
        return str(ts)


def display_relative_path(full_path: str | None, selected_root: str | None) -> str:
    if not full_path:
        return ""
    if not selected_root:
        return full_path
    try:
        norm_full = os.path.normpath(full_path)
        norm_root = os.path.normpath(selected_root)
        if os.path.normcase(norm_full).startswith(os.path.normcase(norm_root)):
            rel = os.path.relpath(norm_full, norm_root)
            if not rel.startswith(".."):
                return rel
    except ValueError:
        pass
    return full_path


def filter_results(results: Iterable[dict], filter_key: str) -> list[dict]:
    """Filter raw RPC search hits by extension pill or ``failed``."""
    key = (filter_key or "all").lower()
    items = list(results or ())
    if key == "all":
        return items
    if key == "failed":
        return [r for r in items if r.get("is_failed")]
    ext = key if key.startswith(".") else f".{key}"
    return [r for r in items if str(r.get("extension") or "").lower() == ext]


def split_results(results: Iterable[dict]) -> tuple[list[dict], list[dict]]:
    """Split search results into ``(indexed_hits, failed_hits)``."""
    indexed: list[dict] = []
    failed: list[dict] = []
    for item in results or ():
        if item.get("is_failed"):
            failed.append(item)
        else:
            indexed.append(item)
    return indexed, failed


def format_status_metrics(status: dict) -> str:
    docs = int(status.get("indexed_documents") or 0)
    chunks = int(status.get("vector_chunks") or 0)
    failed = len(status.get("failed_files") or ())
    pending = int(status.get("watchdog_pending") or 0) + int(status.get("reconcile_pending") or 0)
    parts = [
        f"{docs} docs",
        f"{chunks} chunks",
        f"{failed} failed",
    ]
    if pending > 0:
        parts.append(f"{pending} queued")
    pid = status.get("daemon_pid")
    if pid:
        parts.append(f"PID {pid}")
    return "  ·  ".join(parts)

