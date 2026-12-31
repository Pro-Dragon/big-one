from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Callable, Iterable

from app.config import SEARCH_DB_PATH, SQLITE_IN_BATCH_SIZE
from app.core.index_builder import normalize_volume_id
from app.core.search_policy import (
    _STATE_RECOVERY_STATE,
    _STATE_ROOT_GENERATION,
    _STATE_SEARCHABLE_GENERATION,
    RECOVERY_ACTIVE,
    RECOVERY_CLEANING_OBSOLETE,
    RECOVERY_CROSS_VOLUME,
    RECOVERY_REQUIRED,
    RECOVERY_SAME_VOLUME,
    RECOVERY_TEMP_UNAVAILABLE,
    RECOVERY_UNCONFIGURED,
    assert_search_available,
    derive_legacy_searchable_generation,
    describe_search_availability,
    resolve_search_eligibility,
)
from app.monitoring.path_validator import (
    FolderValidationResult,
    PathValidator,
    get_connection_lock,
    release_connection_lock,
    stat_volume_id,
)

_STATE_SELECTED_ROOT = "selected_root"
_STATE_ROOT_VOLUME_ID = "root_volume_id"
_STATE_FOLDERS_CONFIGURED = "folders_configured"
_STATE_SELECTION_VERSION = "selection_version"
_STATE_SINGLE_ROOT_MIGRATED = "single_root_migrated"
_STATE_PREVIOUS_ROOT = "previous_root"
_STATE_PREVIOUS_VOLUME_ID = "previous_volume_id"
_STATE_LAST_HEALTH_REASON = "last_health_reason"


@dataclass(frozen=True)
class RecoveryTransitionResult:
    """Outcome of attempting to transition to a new root during recovery."""

    ok: bool
    validation: FolderValidationResult
    recovery_state: str
    same_volume: bool = False
    root_generation: int = 0
    previous_root: str | None = None
    previous_volume_id: str | None = None
    reason: str | None = None


class AmbiguousRootMigrationError(RuntimeError):
    """Raised when legacy multi-root data cannot deterministically collapse to one root."""

    def __init__(self, roots: list[str]):
        self.roots = list(roots)
        super().__init__(
            "Cannot automatically migrate multiple non-nested monitoring folders "
            f"to a single parent folder: {self.roots}. "
            "Preserving existing configuration; select one parent folder explicitly."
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
    """Persists Big-one's single selected parent folder and monitoring state in SQLite.

    Stores the canonical normalized path of the single selected parent folder
    in ``monitoring_state['selected_root']`` alongside a persisted
    ``selection_version`` and the minimal ``failed_files`` table, separate from
    legacy ``app_checkpoint.last_usn``.
    """

    def __init__(
        self,
        conn: sqlite3.Connection | None = None,
        db_path: str | Path | None = None,
        validator: PathValidator | None = None,
        *,
        read_only: bool = False,
    ):
        self._read_only = bool(read_only)
        self._owns_conn = conn is None
        if conn is None:
            target_db = Path(db_path) if db_path is not None else SEARCH_DB_PATH
            if self._read_only:
                if target_db.exists():
                    conn = sqlite3.connect(
                        f"{target_db.resolve(strict=False).as_uri()}?mode=ro",
                        uri=True,
                        timeout=5.0,
                        check_same_thread=False,
                    )
                    conn.execute("PRAGMA busy_timeout=5000")
                    conn.execute("PRAGMA query_only=ON")
                else:
                    conn = None
            else:
                target_db.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(
                    target_db,
                    timeout=30,
                    check_same_thread=False,
                )
                conn.execute("PRAGMA busy_timeout=5000")
        self.conn = conn
        self.validator = validator if validator is not None else PathValidator()
        self._lock = get_connection_lock(self.conn) if self.conn is not None else get_connection_lock(self)
        self._selection_listeners: list[Callable[[int], None]] = []
        if not self._read_only and self.conn is not None:
            self._create_tables_and_migrate()

    def _table_exists_locked(self, table_name: str) -> bool:
        if self.conn is None:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        return row is not None

    def _legacy_table_exists_locked(self) -> bool:
        return self._table_exists_locked("monitored_folders")

    def _create_tables_and_migrate(self) -> None:
        with self._lock:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS monitoring_state (
                    key        TEXT PRIMARY KEY,
                    value      TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS failed_files (
                    path TEXT PRIMARY KEY COLLATE NOCASE
                );

                CREATE TABLE IF NOT EXISTS recovery_cleanup_docs (
                    document_id INTEGER PRIMARY KEY
                );
                """
            )
            now = time.time()
            self.conn.execute(
                """
                INSERT OR IGNORE INTO monitoring_state (key, value, updated_at)
                VALUES (?, '0', ?)
                """,
                (_STATE_SELECTION_VERSION, now),
            )
            self.conn.execute(
                """
                INSERT OR IGNORE INTO monitoring_state (key, value, updated_at)
                VALUES (?, '0', ?)
                """,
                (_STATE_ROOT_GENERATION, now),
            )
            self._migrate_legacy_multi_root_locked(now)
            if self._get_state_locked(_STATE_RECOVERY_STATE) is None:
                existing_root = self._get_state_locked(_STATE_SELECTED_ROOT)
                initial_state = RECOVERY_ACTIVE if existing_root else RECOVERY_UNCONFIGURED
                self._set_state_locked(_STATE_RECOVERY_STATE, initial_state, now)
            if self._get_state_locked(_STATE_SEARCHABLE_GENERATION) is None:
                cur_state = self._get_state_locked(_STATE_RECOVERY_STATE, RECOVERY_UNCONFIGURED)
                cur_gen = int(self._get_state_locked(_STATE_ROOT_GENERATION, "0") or "0")
                derived_search = derive_legacy_searchable_generation(
                    self.conn, cur_state or RECOVERY_UNCONFIGURED, cur_gen
                )
                self._set_state_locked(_STATE_SEARCHABLE_GENERATION, str(derived_search), now)
            self.conn.commit()

    def _migrate_legacy_multi_root_locked(self, now: float) -> None:
        if not self._legacy_table_exists_locked():
            self._set_state_locked(_STATE_SINGLE_ROOT_MIGRATED, "1", now)
            return

        if self._get_state_locked(_STATE_SINGLE_ROOT_MIGRATED) == "1":
            return

        rows = self.conn.execute(
            """
            SELECT rel_path
            FROM monitored_folders
            WHERE enabled = 1
            ORDER BY rel_path_key
            """
        ).fetchall()

        if not rows:
            # Rule 1: Zero enabled roots -> unconfigured; never infer from doc_info.
            self._set_state_locked(_STATE_SINGLE_ROOT_MIGRATED, "1", now)
            self.conn.execute("DELETE FROM monitored_folders")
            return

        unique_paths: list[Path] = []
        seen_keys: set[str] = set()
        raw_roots: list[str] = [str(row[0]) for row in rows]
        for raw_rel in raw_roots:
            resolved = self.validator.resolve_root_path(raw_rel)
            if resolved is None:
                continue
            if resolved.exists():
                resolved = self.validator.canonicalize_existing_case(resolved)
            key = os.path.normcase(str(resolved))
            if key not in seen_keys:
                seen_keys.add(key)
                unique_paths.append(resolved)

        if not unique_paths:
            # No valid paths resolved from non-empty enabled rows -> preserve for explicit user choice.
            return

        if len(unique_paths) == 1:
            # Rule 2: One enabled root -> deterministic migration.
            chosen = unique_paths[0]
        else:
            # Rule 3: Multiple nested roots collapsing to one existing common ancestor.
            ancestors = [
                candidate
                for candidate in unique_paths
                if all(
                    self.validator.is_within_directory(other, candidate)
                    for other in unique_paths
                )
            ]
            if len(ancestors) != 1:
                # Rule 4: Non-nested multiple roots -> preserve rows untouched for explicit choice.
                return
            chosen = ancestors[0]

        chosen_vol = stat_volume_id(chosen)
        self._set_state_locked(_STATE_SELECTED_ROOT, str(chosen), now)
        if chosen_vol is not None:
            self._set_state_locked(_STATE_ROOT_VOLUME_ID, chosen_vol, now)
        self._set_state_locked(_STATE_FOLDERS_CONFIGURED, "1", now)
        self._set_state_locked(_STATE_SINGLE_ROOT_MIGRATED, "1", now)
        self._set_state_locked(_STATE_RECOVERY_STATE, RECOVERY_ACTIVE, now)
        self._bump_selection_version_locked(now)
        new_gen = self._bump_root_generation_locked(now)
        self._set_state_locked(_STATE_SEARCHABLE_GENERATION, str(new_gen), now)
        self._promote_preexisting_docs_locked(new_gen)
        self.conn.execute("DELETE FROM monitored_folders")

    def _doc_info_columns_locked(self) -> set[str]:
        row = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'doc_info'"
        ).fetchone()
        if row is None:
            return set()
        return {
            str(r[1])
            for r in self.conn.execute("PRAGMA table_info(doc_info)").fetchall()
        }

    def _promote_preexisting_docs_locked(self, target_gen: int) -> None:
        cols = self._doc_info_columns_locked()
        if "root_generation" not in cols:
            return
        if "search_generation" in cols:
            self.conn.execute(
                """
                UPDATE doc_info
                SET root_generation = ?, search_generation = ?
                WHERE root_generation = 0
                """,
                (int(target_gen), int(target_gen)),
            )
        else:
            self.conn.execute(
                "UPDATE doc_info SET root_generation = ? WHERE root_generation = 0",
                (int(target_gen),),
            )

    def close(self) -> None:
        with self._lock:
            if self._owns_conn and self.conn is not None:
                release_connection_lock(self.conn)
                self.conn.close()
                self.conn = None
            elif self.conn is None:
                release_connection_lock(self)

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

    def _get_state_locked(self, key: str, default: str | None = None) -> str | None:
        if self.conn is None or not self._table_exists_locked("monitoring_state"):
            return default
        row = self.conn.execute(
            "SELECT value FROM monitoring_state WHERE key = ?",
            (key,),
        ).fetchone()
        return row[0] if row is not None else default

    def _set_state_locked(self, key: str, value: str, now: float) -> None:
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

    def _delete_state_locked(self, key: str) -> None:
        self.conn.execute("DELETE FROM monitoring_state WHERE key = ?", (key,))

    def _bump_selection_version_locked(self, now: float) -> int:
        current_raw = self._get_state_locked(_STATE_SELECTION_VERSION, "0")
        try:
            current = int(current_raw or "0")
        except ValueError:
            current = 0
        next_ver = current + 1
        self._set_state_locked(_STATE_SELECTION_VERSION, str(next_ver), now)
        return next_ver

    def _bump_root_generation_locked(self, now: float) -> int:
        current_raw = self._get_state_locked(_STATE_ROOT_GENERATION, "0")
        try:
            current = int(current_raw or "0")
        except ValueError:
            current = 0
        next_gen = current + 1
        self._set_state_locked(_STATE_ROOT_GENERATION, str(next_gen), now)
        return next_gen

    # ------------------------------------------------------------------
    # Single-root selection & migration status
    # ------------------------------------------------------------------

    def get_pending_migration_roots(self) -> list[str]:
        """Return preserved legacy roots when non-nested multi-root migration awaits choice."""
        with self._lock:
            if self.conn is None or not self._legacy_table_exists_locked():
                return []
            if self._get_state_locked(_STATE_SINGLE_ROOT_MIGRATED) == "1":
                return []
            rows = self.conn.execute(
                """
                SELECT rel_path
                FROM monitored_folders
                WHERE enabled = 1
                ORDER BY rel_path_key
                """
            ).fetchall()
            return [str(row[0]) for row in rows]

    def needs_root_migration(self) -> bool:
        """Return True when legacy multi-root rows could not auto-collapse safely."""
        return len(self.get_pending_migration_roots()) > 0

    def _assert_migrated_locked(self) -> None:
        if self._legacy_table_exists_locked() and (
            self._get_state_locked(_STATE_SINGLE_ROOT_MIGRATED) != "1"
        ):
            rows = self.conn.execute(
                """
                SELECT rel_path
                FROM monitored_folders
                WHERE enabled = 1
                ORDER BY rel_path_key
                """
            ).fetchall()
            if rows:
                raise AmbiguousRootMigrationError([str(row[0]) for row in rows])

    def configure_initial_root(self, raw_path: str | Path) -> FolderValidationResult:
        """Select and persist the fixed parent folder once during initial setup."""
        with self._lock:
            if self.has_configured_root():
                return FolderValidationResult(
                    valid=False,
                    root_path=self._get_state_locked(_STATE_SELECTED_ROOT),
                    reason="root_already_configured",
                )

        result = self.validator.validate_folder_selection(raw_path)
        if not result.valid or result.resolved_path is None:
            return result

        chosen = str(result.resolved_path)
        vol_id = normalize_volume_id(result.volume_id) or stat_volume_id(result.resolved_path)
        now = time.time()
        with self._lock:
            if self.has_configured_root():
                return FolderValidationResult(
                    valid=False,
                    root_path=self._get_state_locked(_STATE_SELECTED_ROOT),
                    reason="root_already_configured",
                )
            with self.conn:
                self._set_state_locked(_STATE_SELECTED_ROOT, chosen, now)
                if vol_id is not None:
                    self._set_state_locked(_STATE_ROOT_VOLUME_ID, vol_id, now)
                else:
                    self._delete_state_locked(_STATE_ROOT_VOLUME_ID)
                self._set_state_locked(_STATE_FOLDERS_CONFIGURED, "1", now)
                self._set_state_locked(_STATE_SINGLE_ROOT_MIGRATED, "1", now)
                self._set_state_locked(_STATE_RECOVERY_STATE, RECOVERY_ACTIVE, now)
                self._delete_state_locked(_STATE_PREVIOUS_ROOT)
                self._delete_state_locked(_STATE_PREVIOUS_VOLUME_ID)
                self._delete_state_locked(_STATE_LAST_HEALTH_REASON)
                if self._legacy_table_exists_locked():
                    self.conn.execute("DELETE FROM monitored_folders")
                new_version = self._bump_selection_version_locked(now)
                new_gen = self._bump_root_generation_locked(now)
                self._set_state_locked(_STATE_SEARCHABLE_GENERATION, str(new_gen), now)
                self._promote_preexisting_docs_locked(new_gen)
        self._notify_selection_change(new_version)
        return result

    def get_root(self) -> Path | None:
        """Return the active selected parent folder, or ``None`` if unset.

        Raises ``AmbiguousRootMigrationError`` if legacy multi-root data has not
        yet been resolved by the user.
        """
        with self._lock:
            self._assert_migrated_locked()
            raw = self._get_state_locked(_STATE_SELECTED_ROOT)
            if not raw:
                return None
            return Path(raw)

    def get_root_volume_id(self) -> str | None:
        with self._lock:
            return normalize_volume_id(self._get_state_locked(_STATE_ROOT_VOLUME_ID))

    def ensure_root_volume_id(self, volume_id: str | None) -> None:
        norm = normalize_volume_id(volume_id)
        if norm is None:
            return
        now = time.time()
        with self._lock:
            if self._get_state_locked(_STATE_ROOT_VOLUME_ID) != norm:
                with self.conn:
                    self._set_state_locked(_STATE_ROOT_VOLUME_ID, norm, now)

    def get_root_generation(self) -> int:
        with self._lock:
            raw = self._get_state_locked(_STATE_ROOT_GENERATION, "0")
            try:
                return int(raw or "0")
            except ValueError:
                return 0

    def get_searchable_generation(self) -> int:
        with self._lock:
            eligibility = resolve_search_eligibility(self.conn)
            if eligibility.searchable_generation is not None:
                return int(eligibility.searchable_generation)
            return self.get_root_generation()

    def get_recovery_state(self) -> str:
        with self._lock:
            state = self._get_state_locked(_STATE_RECOVERY_STATE)
            if state is not None:
                return state
            return RECOVERY_ACTIVE if self._get_state_locked(_STATE_SELECTED_ROOT) else RECOVERY_UNCONFIGURED

    def has_configured_root(self) -> bool:
        """Return True if a fixed root has been configured or migrated."""
        with self._lock:
            if self._get_state_locked(_STATE_FOLDERS_CONFIGURED) == "1":
                return True
            if self._get_state_locked(_STATE_SELECTED_ROOT):
                return True
            return False

    def get_selection_version(self) -> int:
        with self._lock:
            raw = self._get_state_locked(_STATE_SELECTION_VERSION, "0")
            try:
                return int(raw or "0")
            except ValueError:
                return 0

    def snapshot_effective_selection(self) -> tuple[int, Path | None]:
        """Atomically capture ``(selection_version, selected_root)``."""
        with self._lock:
            root = self.get_root()
            version = self.get_selection_version()
            return version, root

    # ------------------------------------------------------------------
    # Fixed-root health & recovery state machine persistence
    # ------------------------------------------------------------------

    def mark_temporarily_unavailable(self, reason: str) -> None:
        now = time.time()
        with self._lock:
            if not self._get_state_locked(_STATE_SELECTED_ROOT):
                return
            cur_state = self._get_state_locked(_STATE_RECOVERY_STATE)
            if cur_state in (RECOVERY_SAME_VOLUME, RECOVERY_CROSS_VOLUME):
                return
            with self.conn:
                self._set_state_locked(_STATE_RECOVERY_STATE, RECOVERY_TEMP_UNAVAILABLE, now)
                self._set_state_locked(_STATE_LAST_HEALTH_REASON, reason, now)

    def restore_available(
        self,
        canonical_path: Path | None = None,
        volume_id: str | None = None,
    ) -> None:
        now = time.time()
        norm_vol = normalize_volume_id(volume_id)
        with self._lock:
            with self.conn:
                if canonical_path is not None:
                    self._set_state_locked(_STATE_SELECTED_ROOT, str(canonical_path), now)
                if norm_vol is not None:
                    self._set_state_locked(_STATE_ROOT_VOLUME_ID, norm_vol, now)
                self._set_state_locked(_STATE_RECOVERY_STATE, RECOVERY_ACTIVE, now)
                self._delete_state_locked(_STATE_LAST_HEALTH_REASON)

    def enter_recovery_required(self, reason: str = "root_unavailable") -> int:
        """Enter persisted recovery-required state without destroying existing index."""
        now = time.time()
        with self._lock:
            cur_state = self.get_recovery_state()
            with self.conn:
                if cur_state != RECOVERY_REQUIRED or not self._get_state_locked(_STATE_PREVIOUS_ROOT):
                    cur_root = self._get_state_locked(_STATE_SELECTED_ROOT)
                    cur_vol = self._get_state_locked(_STATE_ROOT_VOLUME_ID)
                    if cur_root and not self._get_state_locked(_STATE_PREVIOUS_ROOT):
                        self._set_state_locked(_STATE_PREVIOUS_ROOT, cur_root, now)
                    if cur_vol and not self._get_state_locked(_STATE_PREVIOUS_VOLUME_ID):
                        self._set_state_locked(_STATE_PREVIOUS_VOLUME_ID, cur_vol, now)
                self._set_state_locked(_STATE_RECOVERY_STATE, RECOVERY_REQUIRED, now)
                self._set_state_locked(_STATE_LAST_HEALTH_REASON, reason, now)
                new_version = self._bump_selection_version_locked(now)
                new_gen = self._bump_root_generation_locked(now)
        self._notify_selection_change(new_version)
        return new_gen

    def initiate_recovery(self, reason: str = "user_requested") -> int:
        """Explicitly transition an existing configured root into recovery mode."""
        with self._lock:
            if not self.has_configured_root():
                raise RuntimeError("No root configured yet; run initial setup first.")
            cur_state = self.get_recovery_state()
            if cur_state == RECOVERY_REQUIRED:
                return self.get_root_generation()
        return self.enter_recovery_required(reason=reason)

    def begin_root_recovery(self, raw_path: str | Path) -> RecoveryTransitionResult:
        """Validate new root and transition into same-volume or cross-volume recovery."""
        with self._lock:
            cur_state = self.get_recovery_state()
            if cur_state == RECOVERY_UNCONFIGURED and not self.has_configured_root():
                return RecoveryTransitionResult(
                    ok=False,
                    validation=FolderValidationResult(valid=False, reason="not_configured"),
                    recovery_state=cur_state,
                    reason="not_configured",
                )
            if cur_state not in (
                RECOVERY_REQUIRED,
                RECOVERY_TEMP_UNAVAILABLE,
                RECOVERY_SAME_VOLUME,
                RECOVERY_CROSS_VOLUME,
            ):
                return RecoveryTransitionResult(
                    ok=False,
                    validation=FolderValidationResult(valid=False, reason="recovery_not_active"),
                    recovery_state=cur_state,
                    reason="recovery_not_active",
                )

        result = self.validator.validate_folder_selection(raw_path)
        if not result.valid or result.resolved_path is None:
            return RecoveryTransitionResult(
                ok=False,
                validation=result,
                recovery_state=self.get_recovery_state(),
                reason=result.reason,
            )

        new_root = str(result.resolved_path)
        new_vol = normalize_volume_id(result.volume_id) or stat_volume_id(result.resolved_path)
        now = time.time()

        with self._lock:
            prev_root = (
                self._get_state_locked(_STATE_PREVIOUS_ROOT)
                or self._get_state_locked(_STATE_SELECTED_ROOT)
            )
            prev_vol = normalize_volume_id(
                self._get_state_locked(_STATE_PREVIOUS_VOLUME_ID)
                or self._get_state_locked(_STATE_ROOT_VOLUME_ID)
            )
            same_volume = bool(
                prev_vol is not None and new_vol is not None and prev_vol == new_vol
            )
            next_state = RECOVERY_SAME_VOLUME if same_volume else RECOVERY_CROSS_VOLUME

            with self.conn:
                if prev_root:
                    self._set_state_locked(_STATE_PREVIOUS_ROOT, prev_root, now)
                if prev_vol:
                    self._set_state_locked(_STATE_PREVIOUS_VOLUME_ID, prev_vol, now)
                self._set_state_locked(_STATE_SELECTED_ROOT, new_root, now)
                if new_vol is not None:
                    self._set_state_locked(_STATE_ROOT_VOLUME_ID, new_vol, now)
                else:
                    self._delete_state_locked(_STATE_ROOT_VOLUME_ID)
                self._set_state_locked(_STATE_FOLDERS_CONFIGURED, "1", now)
                self._set_state_locked(_STATE_SINGLE_ROOT_MIGRATED, "1", now)
                self._set_state_locked(_STATE_RECOVERY_STATE, next_state, now)
                self._delete_state_locked(_STATE_LAST_HEALTH_REASON)
                new_version = self._bump_selection_version_locked(now)
                new_gen = self._bump_root_generation_locked(now)

        self._notify_selection_change(new_version)
        return RecoveryTransitionResult(
            ok=True,
            validation=result,
            recovery_state=next_state,
            same_volume=same_volume,
            root_generation=new_gen,
            previous_root=prev_root,
            previous_volume_id=prev_vol,
        )

    def abort_recovery_to_required(self, reason: str = "recovery_cancelled") -> int:
        """Return from an incomplete recovery to ``RECOVERY_REQUIRED`` preserving old index."""
        now = time.time()
        with self._lock:
            prev_root = self._get_state_locked(_STATE_PREVIOUS_ROOT)
            prev_vol = self._get_state_locked(_STATE_PREVIOUS_VOLUME_ID)
            with self.conn:
                if prev_root:
                    self._set_state_locked(_STATE_SELECTED_ROOT, prev_root, now)
                if prev_vol:
                    self._set_state_locked(_STATE_ROOT_VOLUME_ID, prev_vol, now)
                else:
                    self._delete_state_locked(_STATE_ROOT_VOLUME_ID)
                self._set_state_locked(_STATE_RECOVERY_STATE, RECOVERY_REQUIRED, now)
                self._set_state_locked(_STATE_LAST_HEALTH_REASON, reason, now)
                new_version = self._bump_selection_version_locked(now)
                new_gen = self._bump_root_generation_locked(now)
        self._notify_selection_change(new_version)
        return new_gen

    def begin_obsolete_cleanup(
        self,
        doc_ids: list[int],
        *,
        protected_doc_ids: list[int] | None = None,
    ) -> None:
        now = time.time()
        protected_set = {int(doc_id) for doc_id in (protected_doc_ids or ())}
        protected_sorted = sorted(protected_set)
        unique_ids = sorted({int(doc_id) for doc_id in doc_ids} - protected_set)
        with self._lock:
            cur_gen = self.get_root_generation()
            with self.conn:
                if unique_ids:
                    self.conn.executemany(
                        "INSERT OR IGNORE INTO recovery_cleanup_docs (document_id) VALUES (?)",
                        [(doc_id,) for doc_id in unique_ids],
                    )
                cols = self._doc_info_columns_locked()
                if "search_generation" in cols:
                    self.conn.execute(
                        "UPDATE doc_info SET search_generation = ? WHERE root_generation = ?",
                        (cur_gen, cur_gen),
                    )
                    for start in range(0, len(protected_sorted), SQLITE_IN_BATCH_SIZE):
                        batch = protected_sorted[start : start + SQLITE_IN_BATCH_SIZE]
                        placeholders = ",".join("?" for _ in batch)
                        self.conn.execute(
                            f"""
                            UPDATE doc_info
                            SET root_generation = ?, search_generation = ?
                            WHERE id IN ({placeholders})
                            """,
                            [cur_gen, cur_gen, *batch],
                        )
                elif protected_sorted and "root_generation" in cols:
                    for start in range(0, len(protected_sorted), SQLITE_IN_BATCH_SIZE):
                        batch = protected_sorted[start : start + SQLITE_IN_BATCH_SIZE]
                        placeholders = ",".join("?" for _ in batch)
                        self.conn.execute(
                            f"UPDATE doc_info SET root_generation = ? WHERE id IN ({placeholders})",
                            [cur_gen, *batch],
                        )
                self._set_state_locked(_STATE_SEARCHABLE_GENERATION, str(cur_gen), now)
                self._set_state_locked(_STATE_RECOVERY_STATE, RECOVERY_CLEANING_OBSOLETE, now)

    def get_pending_cleanup_doc_ids(self) -> list[int]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT document_id FROM recovery_cleanup_docs ORDER BY document_id"
            ).fetchall()
        return [int(row[0]) for row in rows]

    def mark_cleanup_docs_removed(self, doc_ids: list[int]) -> None:
        unique_ids = sorted({int(doc_id) for doc_id in doc_ids})
        if not unique_ids:
            return
        with self._lock:
            with self.conn:
                for start in range(0, len(unique_ids), SQLITE_IN_BATCH_SIZE):
                    batch = unique_ids[start : start + SQLITE_IN_BATCH_SIZE]
                    placeholders = ",".join("?" for _ in batch)
                    self.conn.execute(
                        f"DELETE FROM recovery_cleanup_docs WHERE document_id IN ({placeholders})",
                        batch,
                    )

    def complete_root_recovery(self) -> None:
        now = time.time()
        with self._lock:
            with self.conn:
                self.conn.execute("DELETE FROM recovery_cleanup_docs")
                self._set_state_locked(_STATE_RECOVERY_STATE, RECOVERY_ACTIVE, now)
                self._delete_state_locked(_STATE_PREVIOUS_ROOT)
                self._delete_state_locked(_STATE_PREVIOUS_VOLUME_ID)
                self._delete_state_locked(_STATE_LAST_HEALTH_REASON)

    def get_recovery_info(self) -> dict[str, object]:
        """Return persisted recovery metadata and actionable prompt for UI/CLI."""
        with self._lock:
            state = self.get_recovery_state()
            selected = self._get_state_locked(_STATE_SELECTED_ROOT)
            prev_root = self._get_state_locked(_STATE_PREVIOUS_ROOT)
            prev_vol = self._get_state_locked(_STATE_PREVIOUS_VOLUME_ID)
            reason = self._get_state_locked(_STATE_LAST_HEALTH_REASON)
            root_gen = self.get_root_generation()
            searchable_gen = self.get_searchable_generation()
            vol_id = normalize_volume_id(self._get_state_locked(_STATE_ROOT_VOLUME_ID))
            if self.conn is not None and self._table_exists_locked("recovery_cleanup_docs"):
                cleanup_row = self.conn.execute(
                    "SELECT COUNT(*) FROM recovery_cleanup_docs"
                ).fetchone()
                pending_cleanup = int(cleanup_row[0]) if cleanup_row else 0
            else:
                pending_cleanup = 0

        search_enabled, search_reason, search_msg = describe_search_availability(state)

        prompt: str | None = None
        if state == RECOVERY_UNCONFIGURED:
            prompt = (
                "Initial setup required: select exactly one parent folder to index "
                "and monitor (run `setup <path>`)."
            )
        elif state == RECOVERY_TEMP_UNAVAILABLE:
            prompt = (
                f"Configured root '{selected}' is temporarily unavailable ({reason}). "
                "Existing index is preserved while waiting for access, or run `recover <path>` to relocate."
            )
        elif state == RECOVERY_REQUIRED:
            target = prev_root or selected
            prompt = (
                f"Root recovery required: configured root '{target}' is unavailable or changed "
                f"({reason}). Existing index is preserved; select a new parent folder via `recover <path>`."
            )

        return {
            "recovery_state": state,
            "recovery_required": state == RECOVERY_REQUIRED,
            "setup_required": state == RECOVERY_UNCONFIGURED,
            "temporarily_unavailable": state == RECOVERY_TEMP_UNAVAILABLE,
            "selected_root": selected,
            "root_volume_id": vol_id,
            "root_generation": root_gen,
            "searchable_generation": searchable_gen,
            "previous_root": prev_root,
            "previous_volume_id": prev_vol,
            "last_health_reason": reason,
            "pending_cleanup_count": pending_cleanup,
            "recovery_prompt": prompt,
            "search_enabled": search_enabled,
            "search_unavailable_reason": search_reason,
            "search_message": search_msg,
        }

    # ------------------------------------------------------------------
    # V1 monitoring state (separate from legacy app_checkpoint.last_usn)
    # ------------------------------------------------------------------

    def get_state(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            return self._get_state_locked(key, default)

    def set_state(self, key: str, value: str) -> None:
        now = time.time()
        with self._lock:
            self._set_state_locked(key, value, now)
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
            if self.conn is None or not self._table_exists_locked("failed_files"):
                return []
            rows = self.conn.execute(
                "SELECT path FROM failed_files ORDER BY path"
            ).fetchall()
        return [row[0] for row in rows]

    def search_failed_files(self, query: str, limit: int = 5) -> list[dict]:
        """Lightweight exact keyword lookup against stored ``failed_files`` paths."""
        if self.conn is not None:
            assert_search_available(self.conn)
        return match_failed_paths(self.list_failed_files(), query, limit=limit)
