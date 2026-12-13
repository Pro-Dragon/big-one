from __future__ import annotations

import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Callable, Iterable

from app.config import SEARCH_DB_PATH
from app.monitoring.path_validator import (
    FolderValidationResult,
    PathValidator,
    get_connection_lock,
    release_connection_lock,
)


def _tokenize_name_keywords(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", str(text).lower()))


def match_failed_paths(
    paths: Iterable[str],
    query: str,
    limit: int = 5,
    exclude_paths: Iterable[str] | None = None,
) -> list[dict]:
    """Perform exact normalized keyword/token lookup against failed file/dir names."""
    if limit <= 0 or not query:
        return []
    query_tokens = re.findall(r"[a-z0-9]+", str(query).lower())
    if not query_tokens:
        return []

    excluded = {
        os.path.normcase(os.path.normpath(p))
        for p in (exclude_paths or ())
        if p
    }
    matches: list[str] = []

    for path in paths:
        if os.path.normcase(os.path.normpath(path)) in excluded:
            continue
        name = os.path.basename(path) or path
        name_tokens = _tokenize_name_keywords(name)
        if all(tok in name_tokens for tok in query_tokens):
            matches.append(path)
            if len(matches) >= limit:
                break

    return [
        {
            "document_id": None,
            "chunk_id": None,
            "score": 0.0,
            "title": os.path.basename(path) or path,
            "path": path,
            "extension": os.path.splitext(path)[1].lower(),
            "size": None,
            "modified_time": None,
            "is_failed": True,
            "source": "failed_files",
        }
        for path in matches
    ]


class FolderStore:
    """Persists V1 monitored folder selections and monitoring state in SQLite.

    Selected folder paths are stored relative to ``PathValidator.root_dir``
    (with ``"."`` representing the root itself). V1 monitoring metadata is kept
    in dedicated tables separate from legacy ``app_checkpoint.last_usn``.
    """

    def __init__(
        self,
        conn: sqlite3.Connection | None = None,
        db_path: str | Path | None = None,
        validator: PathValidator | None = None,
    ):
        self._owns_conn = conn is None
        if conn is None:
            target_db = Path(db_path) if db_path is not None else SEARCH_DB_PATH
            target_db.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                target_db,
                timeout=30,
                check_same_thread=False,
            )
            conn.execute("PRAGMA busy_timeout=5000")
        self.conn = conn
        self.validator = validator if validator is not None else PathValidator()
        self._lock = get_connection_lock(self.conn)
        self._selection_version = 0
        self._selection_listeners: list[Callable[[int], None]] = []
        self._create_tables()

    def register_selection_listener(
        self,
        callback: Callable[[int], None],
    ) -> None:
        """Register a listener invoked with the new version after selection changes."""
        with self._lock:
            if callback not in self._selection_listeners:
                self._selection_listeners.append(callback)

    def _notify_selection_change(self, new_version: int) -> None:
        with self._lock:
            listeners = list(self._selection_listeners)
        for callback in listeners:
            callback(new_version)

    def _create_tables(self):
        with self._lock:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS monitored_folders (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    rel_path     TEXT NOT NULL,
                    rel_path_key TEXT NOT NULL UNIQUE,
                    enabled      INTEGER NOT NULL DEFAULT 1,
                    added_at     REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS monitoring_state (
                    key        TEXT PRIMARY KEY,
                    value      TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS failed_files (
                    path TEXT PRIMARY KEY COLLATE NOCASE
                );
                """
            )
            self.conn.commit()

    def close(self):
        with self._lock:
            if self._owns_conn and self.conn is not None:
                release_connection_lock(self.conn)
                self.conn.close()
                self.conn = None

    # ------------------------------------------------------------------
    # Folder selections
    # ------------------------------------------------------------------

    def add_folder(self, raw_path: str | Path) -> FolderValidationResult:
        """Validate and persist a selected folder relative to ``root_dir``."""
        result = self.validator.validate_folder_selection(raw_path)
        if not result.valid or result.relative_path is None:
            return result

        rel = result.relative_path
        key = os.path.normcase(rel)
        now = time.time()

        with self._lock:
            self.conn.execute(
                """
                INSERT INTO monitored_folders (rel_path, rel_path_key, enabled, added_at)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(rel_path_key) DO UPDATE SET
                    rel_path = excluded.rel_path,
                    enabled  = 1
                """,
                (rel, key, now),
            )
            self._mark_folders_configured_locked(now)
            self.conn.commit()
            self._selection_version += 1
            new_version = self._selection_version
        self._notify_selection_change(new_version)
        return result

    def remove_folder(self, raw_path: str | Path) -> bool:
        """Remove a selected folder by absolute or relative path."""
        rel = self.validator.to_relative(raw_path)
        if rel is None:
            return False
        key = os.path.normcase(rel)
        now = time.time()
        new_version: int | None = None
        with self._lock:
            cursor = self.conn.execute(
                "DELETE FROM monitored_folders WHERE rel_path_key = ?",
                (key,),
            )
            removed = cursor.rowcount > 0
            if removed:
                self._mark_folders_configured_locked(now)
                self._selection_version += 1
                new_version = self._selection_version
            self.conn.commit()
        if new_version is not None:
            self._notify_selection_change(new_version)
        return removed

    def set_folders(
        self,
        raw_paths: Iterable[str | Path],
    ) -> list[FolderValidationResult]:
        """Atomically replace all selected folders after validating every entry."""
        results: list[FolderValidationResult] = []
        deduped: dict[str, str] = {}

        for raw_path in raw_paths:
            res = self.validator.validate_folder_selection(raw_path)
            if not res.valid or res.relative_path is None:
                raise ValueError(
                    f"Invalid folder selection '{raw_path}': {res.reason}"
                )
            key = os.path.normcase(res.relative_path)
            if key not in deduped:
                deduped[key] = res.relative_path
                results.append(res)

        now = time.time()
        with self._lock:
            with self.conn:
                self.conn.execute("DELETE FROM monitored_folders")
                self.conn.executemany(
                    """
                    INSERT INTO monitored_folders (rel_path, rel_path_key, enabled, added_at)
                    VALUES (?, ?, 1, ?)
                    """,
                    [(rel, key, now) for key, rel in deduped.items()],
                )
                self._mark_folders_configured_locked(now)
            self._selection_version += 1
            new_version = self._selection_version
        self._notify_selection_change(new_version)
        return results

    def set_excluded_dirs(self, excluded_dirs: Iterable[str]) -> bool:
        """Update excluded directory names and notify selection listeners if changed."""
        new_version: int | None = None
        with self._lock:
            changed = self.validator.set_excluded_dirs(excluded_dirs)
            if changed:
                self._selection_version += 1
                new_version = self._selection_version
        if new_version is not None:
            self._notify_selection_change(new_version)
        return changed

    def _mark_folders_configured_locked(self, timestamp: float) -> None:
        self.conn.execute(
            """
            INSERT INTO monitoring_state (key, value, updated_at)
            VALUES ('folders_configured', '1', ?)
            ON CONFLICT(key) DO UPDATE SET
                value      = '1',
                updated_at = excluded.updated_at
            """,
            (timestamp,),
        )

    def has_configured_folders(self) -> bool:
        """Return True if folder selection was explicitly configured at least once."""
        with self._lock:
            if self.get_state("folders_configured") == "1":
                return True
            row = self.conn.execute(
                "SELECT 1 FROM monitored_folders LIMIT 1"
            ).fetchone()
            return row is not None

    def get_selection_version(self) -> int:
        with self._lock:
            return self._selection_version

    def snapshot_effective_selection(self) -> tuple[int, list[str], list[Path]]:
        """Atomically capture ``(selection_version, effective_rel_roots, effective_paths)``."""
        with self._lock:
            version = self._selection_version
            rel_roots = self.get_effective_folders()
            paths: list[Path] = []
            for rel in rel_roots:
                resolved = self.validator.resolve_relative(rel)
                if resolved is not None:
                    paths.append(resolved)
            return version, rel_roots, paths

    def list_folders(self, enabled_only: bool = True) -> list[str]:
        """Return stored relative paths."""
        with self._lock:
            if enabled_only:
                rows = self.conn.execute(
                    """
                    SELECT rel_path
                    FROM monitored_folders
                    WHERE enabled = 1
                    ORDER BY rel_path_key
                    """
                ).fetchall()
            else:
                rows = self.conn.execute(
                    """
                    SELECT rel_path
                    FROM monitored_folders
                    ORDER BY rel_path_key
                    """
                ).fetchall()
            return [row[0] for row in rows]

    def get_effective_folders(self) -> list[str]:
        """Return deduplicated, non-overlapping relative roots for watching/scanning."""
        return self.validator.collapse_nested_selections(
            self.list_folders(enabled_only=True)
        )

    def get_effective_paths(self) -> list[Path]:
        """Return resolved absolute Paths for all effective monitoring roots."""
        paths: list[Path] = []
        for rel in self.get_effective_folders():
            resolved = self.validator.resolve_relative(rel)
            if resolved is not None:
                paths.append(resolved)
        return paths

    # ------------------------------------------------------------------
    # V1 monitoring state (separate from legacy app_checkpoint.last_usn)
    # ------------------------------------------------------------------

    def get_state(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT value FROM monitoring_state WHERE key = ?",
                (key,),
            ).fetchone()
            return row[0] if row is not None else default

    def set_state(self, key: str, value: str) -> None:
        now = time.time()
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO monitoring_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value      = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, now),
            )
            self.conn.commit()

    # ------------------------------------------------------------------
    # Failed / inaccessible path tracking (minimal path-only table)
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_failed_path(path: str | Path) -> str:
        return os.path.normpath(os.path.abspath(str(path)))

    def add_failed_file(self, path: str | Path) -> None:
        """Record an inaccessible or failed file/directory path."""
        norm = self._normalize_failed_path(path)
        with self._lock:
            self.conn.execute(
                "INSERT OR IGNORE INTO failed_files (path) VALUES (?)",
                (norm,),
            )
            self.conn.commit()

    def remove_failed_file(self, path: str | Path) -> bool:
        """Remove a path from ``failed_files`` once processed or confirmed deleted."""
        norm = self._normalize_failed_path(path)
        with self._lock:
            cursor = self.conn.execute(
                "DELETE FROM failed_files WHERE path = ?",
                (norm,),
            )
            self.conn.commit()
            return cursor.rowcount > 0

    def remove_failed_files_prefix(self, dir_path: str | Path) -> int:
        """Remove all ``failed_files`` entries inside ``dir_path``."""
        dir_norm = self._normalize_failed_path(dir_path)
        with self._lock:
            rows = self.conn.execute("SELECT path FROM failed_files").fetchall()
            targets = [
                row[0]
                for row in rows
                if self.validator.is_within_directory(row[0], dir_norm)
            ]
            if not targets:
                return 0
            self.conn.executemany(
                "DELETE FROM failed_files WHERE path = ?",
                [(t,) for t in targets],
            )
            self.conn.commit()
            return len(targets)

    def list_failed_files(self) -> list[str]:
        """Return all stored failed/inaccessible paths for diagnostics or UI."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT path FROM failed_files ORDER BY path"
            ).fetchall()
        return [row[0] for row in rows]

    def search_failed_files(self, query: str, limit: int = 5) -> list[dict]:
        """Lightweight exact keyword lookup against stored ``failed_files`` paths."""
        return match_failed_paths(self.list_failed_files(), query, limit=limit)

