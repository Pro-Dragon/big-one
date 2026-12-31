from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from typing import Protocol, runtime_checkable
import unicodedata
import warnings

from nltk.tokenize import sent_tokenize
import numpy as np

from app.Extractor.extraction import extraction
from app.Extractor.extraction import extraction as _DEFAULT_EXTRACTION
from app.chunking.sentence_chunking import chunking
from app.config import (
    CHUNK_OVERLAP,
    CHUNK_SIZE,
    LANCE_OPTIMIZE_EVERY_N_WRITES,
    LANCE_OPTIMIZE_RETENTION_SECONDS,
    MONITOR_FILE_RETRY_ATTEMPTS,
    MONITOR_FILE_RETRY_DELAY_SECONDS,
    MONITOR_FILE_STABILITY_WAIT_SECONDS,
    OPERATION_JOURNAL_HISTORY_LIMIT,
    PDF_OCR_ENABLED,
    PDF_OCR_MIN_CHARS,
    RENAME_VECTOR_COPY_BATCH_SIZE,
    SEARCH_DB_PATH,
    SQLITE_IN_BATCH_SIZE,
    SUPPORTED_EXTENSIONS,
    TEXT_NFKC_NORMALIZE,
)
from app.core.index_builder import IndexBuild
from app.core.search_policy import resolve_search_eligibility
from app.monitoring.path_validator import (
    PathValidator,
    get_connection_lock,
    normalize_file_id,
    normalize_path_key,
    normalize_volume_id,
    release_connection_lock,
    stat_volume_id,
)
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch

logger = logging.getLogger(__name__)

_FILE_ATTRIBUTE_REPARSE_POINT = getattr(
    stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400
)
_WINDOWS_LOCK_ERRORS = {32, 33}  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION
_MTIME_EPSILON = 1e-6

JOURNAL_PREPARED = "PREPARED"
JOURNAL_VECTORS_STAGED = "VECTORS_STAGED"
JOURNAL_SQLITE_COMMITTED = "SQLITE_COMMITTED"
JOURNAL_DONE = "DONE"
JOURNAL_ROLLED_BACK = "ROLLED_BACK"
_JOURNAL_TERMINAL_PHASES = (JOURNAL_DONE, JOURNAL_ROLLED_BACK)

_HWM_NEXT_DOC_ID = "next_doc_id_hwm"
_HWM_NEXT_CHUNK_ID = "next_chunk_id_hwm"


class FileLockedError(PermissionError):
    """Raised when a file remains locked or unstable after configured retries."""


@dataclass(frozen=True)
class FileMetadataSnapshot:
    """In-memory high-precision metadata snapshot for pre-publication staleness checks."""

    size: int
    mtime_ns: int


@runtime_checkable
class PublicationGuard(Protocol):
    """Coordinates ledger commit fence around SQLite publication (leaf lock only)."""

    def begin_commit(self) -> bool:
        ...

    def abort_commit(self) -> None:
        ...


@dataclass(frozen=True)
class FileIdentity:
    """Filesystem metadata used for incremental change and rename detection."""

    file_id: str | None
    size: int
    modified_time: float
    volume_id: str | None = None


@dataclass(frozen=True)
class IndexedDocument:
    """Snapshot of a row in SQLite ``doc_info``."""

    id: int
    file_id: str | None
    title: str
    path: str
    extension: str
    size: int
    modified_time: float
    volume_id: str | None = None
    root_generation: int = 0
    search_generation: int = 0


@dataclass(frozen=True)
class IndexOperationResult:
    """Outcome of a single incremental indexing, rename, or delete operation."""

    status: str
    path: str
    document_id: int | None = None
    chunk_count: int = 0
    reason: str | None = None


class IndexManager:
    """Coordinates incremental document additions, updates, renames, and deletes.

    Preserves the existing extraction, chunking, BM25, and LanceDB search logic
    while providing prepare-first replacement consistency between SQLite and
    LanceDB, per-document concurrency locking, and Windows file-ID tracking.
    """

    def __init__(
        self,
        bm25_obj: Bm25Search,
        semantic_obj: SemanticSearch,
        conn: sqlite3.Connection | None = None,
        db_path: str | Path | None = None,
        validator: PathValidator | None = None,
        stability_wait: float = MONITOR_FILE_STABILITY_WAIT_SECONDS,
        retry_attempts: int = MONITOR_FILE_RETRY_ATTEMPTS,
        retry_delay: float = MONITOR_FILE_RETRY_DELAY_SECONDS,
    ):
        self._owns_conn = conn is None
        if conn is None:
            target = Path(db_path) if db_path is not None else SEARCH_DB_PATH
            target.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                target,
                timeout=30,
                check_same_thread=False,
            )
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA busy_timeout=5000")
        else:
            try:
                mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                sync_val = int(conn.execute("PRAGMA synchronous").fetchone()[0])
                if mode not in ("wal", "memory"):
                    logger.warning(
                        "Injected SQLite connection uses journal_mode=%s (expected wal).",
                        mode,
                    )
                if mode != "memory" and sync_val < 2:
                    logger.warning(
                        "Injected SQLite connection uses synchronous=%s (expected FULL=2).",
                        sync_val,
                    )
            except Exception:
                pass
        self.conn = conn
        self.bm25_obj = bm25_obj
        self.semantic_obj = semantic_obj
        self.validator = validator

        self.stability_wait = max(0.0, float(stability_wait))
        self.retry_attempts = max(1, int(retry_attempts))
        self.retry_delay = max(0.0, float(retry_delay))

        # Reuse IndexBuild to share conn cleanly and guarantee identical schema.
        builder = IndexBuild(self.bm25_obj, self.semantic_obj, conn=self.conn)
        self._ensure_v1_columns()
        self._next_chunk_id = builder.chunk_id

        self._write_lock = get_connection_lock(self.conn)
        self._current_chunk_progress: tuple[int, int] | None = None
        self._writes_since_optimize: int = 0
        self._doc_locks_guard = threading.Lock()
        self._doc_locks: dict[str, threading.RLock] = {}
        self.refresh_id_highwater()

    def _ensure_v1_columns(self) -> None:
        cols = {
            row[1]
            for row in self.conn.execute("PRAGMA table_info(doc_info)").fetchall()
        }
        if "first_chunk_id" not in cols:
            self.conn.execute(
                "ALTER TABLE doc_info ADD COLUMN first_chunk_id INTEGER"
            )
            self.conn.commit()
        if "search_generation" not in cols:
            self.conn.execute(
                "ALTER TABLE doc_info ADD COLUMN search_generation INTEGER NOT NULL DEFAULT 0"
            )
            self.conn.execute(
                "UPDATE doc_info SET search_generation = root_generation"
            )
            self.conn.commit()
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS operation_journal (
                op_id              INTEGER PRIMARY KEY AUTOINCREMENT,
                op_type            TEXT NOT NULL,
                phase              TEXT NOT NULL,
                root_generation    INTEGER NOT NULL DEFAULT 0,
                target_path        TEXT NOT NULL,
                source_path        TEXT,
                staged_doc_id      INTEGER,
                staged_chunk_start INTEGER,
                staged_chunk_end   INTEGER,
                superseded_doc_ids TEXT NOT NULL DEFAULT '[]',
                expected_size      INTEGER,
                expected_mtime_ns  INTEGER,
                last_error         TEXT,
                created_at         REAL NOT NULL,
                updated_at         REAL NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_operation_journal_active
            ON operation_journal(phase)
            WHERE phase NOT IN ('DONE', 'ROLLED_BACK')
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS index_id_highwater (
                name  TEXT PRIMARY KEY,
                value INTEGER NOT NULL
            )
            """
        )
        self.conn.commit()

    @contextmanager
    def _immediate_tx(self):
        started = False
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")
            started = True
        try:
            yield
        except BaseException:
            if started and self.conn.in_transaction:
                self.conn.rollback()
            raise
        else:
            if started and self.conn.in_transaction:
                self.conn.commit()

    def _get_hwm_locked(self, name: str) -> int:
        row = self.conn.execute(
            "SELECT value FROM index_id_highwater WHERE name = ?",
            (name,),
        ).fetchone()
        return int(row[0]) if row is not None and row[0] is not None else 0

    def _set_hwm_in_tx(self, name: str, value: int) -> None:
        self.conn.execute(
            """
            INSERT INTO index_id_highwater (name, value)
            VALUES (?, ?)
            ON CONFLICT(name) DO UPDATE SET value = MAX(index_id_highwater.value, excluded.value)
            """,
            (name, int(value)),
        )

    def _advance_doc_sequence_in_tx(self, doc_id: int) -> None:
        val = int(doc_id)
        row = self.conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'doc_info'"
        ).fetchone()
        if row is None:
            self.conn.execute(
                "INSERT INTO sqlite_sequence (name, seq) VALUES ('doc_info', ?)",
                (val,),
            )
        elif int(row[0] or 0) < val:
            self.conn.execute(
                "UPDATE sqlite_sequence SET seq = ? WHERE name = 'doc_info'",
                (val,),
            )
        self._set_hwm_in_tx(_HWM_NEXT_DOC_ID, val)

    def _safe_lance_max_chunk_id(self) -> int:
        fn = getattr(self.semantic_obj, "max_chunk_id", None)
        if callable(fn):
            try:
                return int(fn())
            except Exception:
                logger.warning("Failed to query LanceDB max_chunk_id.", exc_info=True)
        return 0

    def _safe_lance_max_doc_id(self) -> int:
        fn = getattr(self.semantic_obj, "max_document_id", None)
        if callable(fn):
            try:
                return int(fn())
            except Exception:
                logger.warning("Failed to query LanceDB max_document_id.", exc_info=True)
        return 0

    def _compute_max_doc_id_locked(self, *, include_lance: bool = False) -> int:
        row_doc = self.conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM doc_info"
        ).fetchone()
        row_seq = self.conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'doc_info'"
        ).fetchone()
        row_j = self.conn.execute(
            "SELECT COALESCE(MAX(staged_doc_id), 0) FROM operation_journal"
        ).fetchone()
        max_val = max(
            int(row_doc[0]) if row_doc else 0,
            int(row_seq[0]) if row_seq and row_seq[0] is not None else 0,
            int(row_j[0]) if row_j else 0,
            self._get_hwm_locked(_HWM_NEXT_DOC_ID),
        )
        if include_lance:
            max_val = max(max_val, self._safe_lance_max_doc_id())
        return max_val

    def _compute_max_chunk_id_locked(self, *, include_lance: bool = False) -> int:
        row_bm25 = self.conn.execute(
            "SELECT COALESCE(MAX(chunk_id), 0) FROM bm25_chunk_stats"
        ).fetchone()
        row_j = self.conn.execute(
            "SELECT COALESCE(MAX(staged_chunk_end), 0) FROM operation_journal"
        ).fetchone()
        max_val = max(
            int(row_bm25[0]) if row_bm25 else 0,
            int(row_j[0]) if row_j else 0,
            self._get_hwm_locked(_HWM_NEXT_CHUNK_ID),
            max(0, int(getattr(self, "_next_chunk_id", 1)) - 1),
        )
        if include_lance:
            max_val = max(max_val, self._safe_lance_max_chunk_id())
        return max_val

    def refresh_id_highwater(self) -> tuple[int, int]:
        """Synchronize doc/chunk high-water marks across SQLite, journal, and LanceDB."""
        with self._write_lock:
            max_doc = self._compute_max_doc_id_locked(include_lance=True)
            max_chunk = self._compute_max_chunk_id_locked(include_lance=True)
            with self._immediate_tx():
                if max_doc > 0:
                    self._advance_doc_sequence_in_tx(max_doc)
                if max_chunk > 0:
                    self._set_hwm_in_tx(_HWM_NEXT_CHUNK_ID, max_chunk)
            self._next_chunk_id = max_chunk + 1
            return max_doc + 1, self._next_chunk_id

    def _journal_prepare_locked(
        self,
        *,
        op_type: str,
        target_path: str | Path,
        source_path: str | Path | None = None,
        root_generation: int = 0,
        num_chunks: int = 0,
        allocate_doc_id: bool = False,
        superseded_doc_ids: list[int] | None = None,
        expected_size: int | None = None,
        expected_mtime_ns: int | None = None,
    ) -> tuple[int, int | None, list[int]]:
        """Durably write a PREPARED journal record and reserve unique staged IDs."""
        now = time.time()
        superseded = sorted({int(d) for d in (superseded_doc_ids or ())})
        staged_doc_id: int | None = None
        chunk_ids: list[int] = []
        chunk_start: int | None = None
        chunk_end: int | None = None

        with self._immediate_tx():
            if allocate_doc_id:
                staged_doc_id = self._compute_max_doc_id_locked(include_lance=False) + 1
                self._advance_doc_sequence_in_tx(staged_doc_id)
            if num_chunks > 0:
                chunk_start = self._compute_max_chunk_id_locked(include_lance=False) + 1
                chunk_end = chunk_start + num_chunks - 1
                chunk_ids = list(range(chunk_start, chunk_end + 1))
                self._set_hwm_in_tx(_HWM_NEXT_CHUNK_ID, chunk_end)
            cursor = self.conn.execute(
                """
                INSERT INTO operation_journal (
                    op_type, phase, root_generation, target_path, source_path,
                    staged_doc_id, staged_chunk_start, staged_chunk_end,
                    superseded_doc_ids, expected_size, expected_mtime_ns,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    op_type,
                    JOURNAL_PREPARED,
                    int(root_generation),
                    str(target_path),
                    str(source_path) if source_path is not None else None,
                    staged_doc_id,
                    chunk_start,
                    chunk_end,
                    json.dumps(superseded),
                    int(expected_size) if expected_size is not None else None,
                    int(expected_mtime_ns) if expected_mtime_ns is not None else None,
                    now,
                    now,
                ),
            )
            op_id = int(cursor.lastrowid)

        if chunk_end is not None and chunk_end + 1 > self._next_chunk_id:
            self._next_chunk_id = chunk_end + 1
        return op_id, staged_doc_id, chunk_ids

    def _journal_set_phase_in_tx(
        self,
        op_id: int,
        phase: str,
        *,
        superseded_doc_ids: list[int] | None = None,
        last_error: str | None = None,
    ) -> None:
        now = time.time()
        if superseded_doc_ids is not None:
            superseded = sorted({int(d) for d in superseded_doc_ids})
            self.conn.execute(
                """
                UPDATE operation_journal
                SET phase = ?, superseded_doc_ids = ?, last_error = ?, updated_at = ?
                WHERE op_id = ?
                """,
                (phase, json.dumps(superseded), last_error, now, int(op_id)),
            )
        else:
            self.conn.execute(
                """
                UPDATE operation_journal
                SET phase = ?, last_error = ?, updated_at = ?
                WHERE op_id = ?
                """,
                (phase, last_error, now, int(op_id)),
            )

    def _journal_set_phase_locked(
        self,
        op_id: int,
        phase: str,
        *,
        superseded_doc_ids: list[int] | None = None,
        last_error: str | None = None,
    ) -> None:
        with self._immediate_tx():
            self._journal_set_phase_in_tx(
                op_id,
                phase,
                superseded_doc_ids=superseded_doc_ids,
                last_error=last_error,
            )
            if phase in _JOURNAL_TERMINAL_PHASES:
                self._prune_operation_journal_in_tx()
        if phase == JOURNAL_DONE:
            self._writes_since_optimize += 1

    def _prune_operation_journal_in_tx(
        self,
        history_limit: int = OPERATION_JOURNAL_HISTORY_LIMIT,
    ) -> int:
        limit = max(0, int(history_limit))
        if limit == 0:
            cur = self.conn.execute(
                "DELETE FROM operation_journal WHERE phase IN (?, ?)",
                _JOURNAL_TERMINAL_PHASES,
            )
            return int(cur.rowcount or 0)
        cur = self.conn.execute(
            """
            DELETE FROM operation_journal
            WHERE phase IN (?, ?)
              AND op_id NOT IN (
                  SELECT op_id FROM operation_journal
                  WHERE phase IN (?, ?)
                  ORDER BY op_id DESC
                  LIMIT ?
              )
            """,
            (
                JOURNAL_DONE,
                JOURNAL_ROLLED_BACK,
                JOURNAL_DONE,
                JOURNAL_ROLLED_BACK,
                limit,
            ),
        )
        return int(cur.rowcount or 0)

    def _active_journal_staged_ids_locked(self) -> set[int]:
        rows = self.conn.execute(
            """
            SELECT staged_doc_id FROM operation_journal
            WHERE phase NOT IN (?, ?) AND staged_doc_id IS NOT NULL
            """,
            _JOURNAL_TERMINAL_PHASES,
        ).fetchall()
        return {int(row[0]) for row in rows if row[0] is not None}

    def get_active_journal_ops(self) -> list[dict[str, object]]:
        """Return all non-terminal operation_journal rows for recovery/diagnostics."""
        with self._write_lock:
            rows = self.conn.execute(
                """
                SELECT op_id, op_type, phase, root_generation, target_path, source_path,
                       staged_doc_id, staged_chunk_start, staged_chunk_end,
                       superseded_doc_ids, last_error, created_at, updated_at
                FROM operation_journal
                WHERE phase NOT IN (?, ?)
                ORDER BY op_id
                """,
                _JOURNAL_TERMINAL_PHASES,
            ).fetchall()
        return [
            {
                "op_id": int(r[0]),
                "op_type": r[1],
                "phase": r[2],
                "root_generation": int(r[3]),
                "target_path": r[4],
                "source_path": r[5],
                "staged_doc_id": int(r[6]) if r[6] is not None else None,
                "staged_chunk_start": int(r[7]) if r[7] is not None else None,
                "staged_chunk_end": int(r[8]) if r[8] is not None else None,
                "superseded_doc_ids": json.loads(r[9] or "[]"),
                "last_error": r[10],
                "created_at": float(r[11]),
                "updated_at": float(r[12]),
            }
            for r in rows
        ]

    def get_journal_history(self, limit: int = 100) -> list[dict[str, object]]:
        """Return most recent operation_journal rows (active and terminal)."""
        with self._write_lock:
            rows = self.conn.execute(
                """
                SELECT op_id, op_type, phase, root_generation, target_path, source_path,
                       staged_doc_id, staged_chunk_start, staged_chunk_end,
                       superseded_doc_ids, last_error, created_at, updated_at
                FROM operation_journal
                ORDER BY op_id DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [
            {
                "op_id": int(r[0]),
                "op_type": r[1],
                "phase": r[2],
                "root_generation": int(r[3]),
                "target_path": r[4],
                "source_path": r[5],
                "staged_doc_id": int(r[6]) if r[6] is not None else None,
                "staged_chunk_start": int(r[7]) if r[7] is not None else None,
                "staged_chunk_end": int(r[8]) if r[8] is not None else None,
                "superseded_doc_ids": json.loads(r[9] or "[]"),
                "last_error": r[10],
                "created_at": float(r[11]),
                "updated_at": float(r[12]),
            }
            for r in rows
        ]

    def recover_operation_journal(self) -> dict[str, int]:
        """Idempotently roll back or roll forward interrupted journal operations.

        Safe to run repeatedly from a fresh process with zero in-memory state.
        Must run before ``repair_consistency()`` on startup.
        """
        stats = {
            "rolled_back": 0,
            "rolled_forward": 0,
            "staged_vectors_removed": 0,
            "superseded_vectors_removed": 0,
            "pruned_terminal": 0,
        }
        with self._write_lock:
            active_rows = self.conn.execute(
                """
                SELECT op_id, op_type, phase, staged_doc_id, superseded_doc_ids
                FROM operation_journal
                WHERE phase NOT IN (?, ?)
                ORDER BY op_id
                """,
                _JOURNAL_TERMINAL_PHASES,
            ).fetchall()

            if active_rows:
                lance_counts = self.semantic_obj.document_chunk_counts()
            else:
                lance_counts = {}

            for op_id, _op_type, phase, staged_doc_id, raw_superseded in active_rows:
                op_id_int = int(op_id)
                superseded = sorted(
                    {int(d) for d in json.loads(raw_superseded or "[]")}
                )
                staged_int = int(staged_doc_id) if staged_doc_id is not None else None

                if phase in (JOURNAL_PREPARED, JOURNAL_VECTORS_STAGED):
                    if staged_int is not None and staged_int in lance_counts:
                        self.semantic_obj.remove_document(staged_int)
                        lance_counts.pop(staged_int, None)
                        stats["staged_vectors_removed"] += 1
                    self._journal_set_phase_locked(op_id_int, JOURNAL_ROLLED_BACK)
                    stats["rolled_back"] += 1
                elif phase == JOURNAL_SQLITE_COMMITTED:
                    to_delete = [d for d in superseded if d in lance_counts]
                    if to_delete:
                        self.semantic_obj.remove_documents(to_delete)
                        for d in to_delete:
                            lance_counts.pop(d, None)
                        stats["superseded_vectors_removed"] += len(to_delete)
                    self._journal_set_phase_locked(op_id_int, JOURNAL_DONE)
                    stats["rolled_forward"] += 1
                else:
                    # Unknown future phase: never destroy committed data; leave for inspection.
                    logger.warning(
                        "Skipping unrecognized operation_journal phase=%s (op_id=%s)",
                        phase,
                        op_id_int,
                    )

            with self._immediate_tx():
                stats["pruned_terminal"] = self._prune_operation_journal_in_tx()

            self.refresh_id_highwater()

        return stats

    def close(self):
        if self._owns_conn and self.conn is not None:
            release_connection_lock(self.conn)
            self.conn.close()
            self.conn = None

    # ------------------------------------------------------------------
    # Path, lock, and filesystem identity helpers
    # ------------------------------------------------------------------

    def _normalize_path(self, raw_path: str | Path) -> Path:
        normalized = Path(os.path.normpath(os.path.abspath(str(raw_path))))
        if self.validator is not None and self.validator.normalize_path(normalized) is not None:
            return self.validator.canonicalize_existing_case(normalized)
        return normalized

    def _path_key(self, path: str | Path) -> str:
        if self.validator is not None:
            return self.validator.path_key(path)
        return normalize_path_key(path)

    @staticmethod
    def stat_metadata_snapshot(
        path: str | Path,
    ) -> tuple[FileMetadataSnapshot | None, str]:
        """Return ``(snapshot, status)`` where status is ``'ok' | 'missing' | 'inaccessible'``."""
        try:
            st = os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None, "missing"
        except OSError:
            return None, "inaccessible"

        if stat.S_ISLNK(st.st_mode):
            return None, "inaccessible"
        if getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
            return None, "inaccessible"
        if not stat.S_ISREG(st.st_mode):
            return None, "inaccessible"

        return (
            FileMetadataSnapshot(
                size=int(st.st_size),
                mtime_ns=int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))),
            ),
            "ok",
        )

    @contextmanager
    def _document_locks(self, *paths: str | Path):
        keys = sorted({self._path_key(p) for p in paths})
        locks: list[threading.RLock] = []
        with self._doc_locks_guard:
            for key in keys:
                lock = self._doc_locks.get(key)
                if lock is None:
                    lock = threading.RLock()
                    self._doc_locks[key] = lock
                locks.append(lock)

        for lock in locks:
            lock.acquire()
        try:
            yield
        finally:
            for lock in reversed(locks):
                lock.release()

    @staticmethod
    def stat_identity(path: str | Path) -> FileIdentity | None:
        """Inspect file metadata and ``(volume_id, file_id)`` without following links."""
        try:
            st = os.lstat(path)
        except OSError:
            return None

        if stat.S_ISLNK(st.st_mode):
            return None
        if getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None

        raw_ino = getattr(st, "st_ino", 0) or 0
        raw_dev = getattr(st, "st_dev", 0) or 0
        file_id = normalize_file_id(int(raw_ino)) if int(raw_ino) > 0 else None
        volume_id = (
            normalize_volume_id(int(raw_dev))
            if int(raw_dev) > 0
            else stat_volume_id(path)
        )
        return FileIdentity(
            file_id=file_id,
            size=int(st.st_size),
            modified_time=float(st.st_mtime),
            volume_id=volume_id,
        )

    def _wait_until_readable(self, path: Path) -> FileIdentity:
        """Wait for writes to settle and verify the file is not locked."""
        last_error: OSError | None = None

        for attempt in range(self.retry_attempts):
            if not path.exists():
                raise FileNotFoundError(str(path))

            first = self.stat_identity(path)
            if first is None:
                if not path.exists():
                    raise FileNotFoundError(str(path))
                raise PermissionError(f"Path is not an accessible regular file: {path}")

            if self.stability_wait > 0:
                time.sleep(self.stability_wait)
                second = self.stat_identity(path)
                if second is None:
                    raise FileNotFoundError(str(path))
                if (
                    second.size != first.size
                    or abs(second.modified_time - first.modified_time) > _MTIME_EPSILON
                ):
                    last_error = PermissionError(f"File still being written: {path}")
                    if attempt + 1 < self.retry_attempts and self.retry_delay > 0:
                        time.sleep(self.retry_delay)
                    continue
                first = second

            try:
                with open(path, "rb") as handle:
                    if first.size > 0:
                        handle.read(1)
                return first
            except FileNotFoundError:
                raise
            except (PermissionError, OSError) as exc:
                winerror = getattr(exc, "winerror", None)
                if isinstance(exc, PermissionError) or winerror in _WINDOWS_LOCK_ERRORS:
                    last_error = exc
                    if attempt + 1 < self.retry_attempts and self.retry_delay > 0:
                        time.sleep(self.retry_delay)
                    continue
                raise

        raise FileLockedError(
            f"File remained locked or unstable after {self.retry_attempts} attempts: {path}"
        ) from last_error

    # ------------------------------------------------------------------
    # Metadata queries
    # ------------------------------------------------------------------

    @staticmethod
    def _is_definitely_missing(path: str | Path) -> bool:
        """Return True only when ``os.lstat`` confirms the path does not exist."""
        try:
            os.lstat(path)
            return False
        except (FileNotFoundError, NotADirectoryError):
            return True
        except OSError:
            # Permission errors or transient device failures are NOT proof of deletion.
            return False

    @staticmethod
    def _row_to_doc(row: tuple) -> IndexedDocument:
        return IndexedDocument(
            id=int(row[0]),
            file_id=normalize_file_id(row[1]),
            title=row[2],
            path=row[3],
            extension=row[4],
            size=int(row[5]) if row[5] is not None else 0,
            modified_time=float(row[6]) if row[6] is not None else 0.0,
            volume_id=normalize_volume_id(row[7]) if len(row) > 7 else None,
            root_generation=int(row[8]) if len(row) > 8 and row[8] is not None else 0,
            search_generation=(
                int(row[9])
                if len(row) > 9 and row[9] is not None
                else (int(row[8]) if len(row) > 8 and row[8] is not None else 0)
            ),
        )

    def get_document_by_path(
        self,
        path: str | Path,
        *,
        root_generation: int | None = None,
        search_generation: int | None = None,
    ) -> IndexedDocument | None:
        norm = os.path.normpath(os.path.abspath(str(path)))
        clauses = ["path = ?"]
        params: list[object] = [norm]
        lower_clauses = ["LOWER(path) = ?"]
        lower_params: list[object] = [norm.lower()]
        if root_generation is not None:
            clauses.append("root_generation = ?")
            params.append(int(root_generation))
            lower_clauses.append("root_generation = ?")
            lower_params.append(int(root_generation))
        if search_generation is not None:
            clauses.append("search_generation = ?")
            params.append(int(search_generation))
            lower_clauses.append("search_generation = ?")
            lower_params.append(int(search_generation))
        where_exact = " AND ".join(clauses)
        where_lower = " AND ".join(lower_clauses)
        order = "" if root_generation is not None else "ORDER BY root_generation DESC, id DESC LIMIT 1"

        with self._write_lock:
            row = self.conn.execute(
                f"""
                SELECT id, file_id, title, path, extension, size, modified_time,
                       volume_id, root_generation, search_generation
                FROM doc_info
                WHERE {where_exact}
                {order}
                """,
                params,
            ).fetchone()
            if row is None:
                row = self.conn.execute(
                    f"""
                    SELECT id, file_id, title, path, extension, size, modified_time,
                           volume_id, root_generation, search_generation
                    FROM doc_info
                    WHERE {where_lower}
                    {order}
                    """,
                    lower_params,
                ).fetchone()
        return self._row_to_doc(row) if row is not None else None

    def get_document_by_identity(
        self,
        volume_id: str | int | None,
        file_id: str | int | None,
        *,
        root_generation: int | None = None,
        search_generation: int | None = None,
    ) -> IndexedDocument | None:
        norm_vol = normalize_volume_id(volume_id)
        norm_fid = normalize_file_id(file_id)
        if norm_vol is None or norm_fid is None:
            return None
        clauses = ["volume_id = ?", "file_id = ?"]
        params: list[object] = [norm_vol, norm_fid]
        if root_generation is not None:
            clauses.append("root_generation = ?")
            params.append(int(root_generation))
        if search_generation is not None:
            clauses.append("search_generation = ?")
            params.append(int(search_generation))
        where_sql = " AND ".join(clauses)
        order = "" if root_generation is not None else "ORDER BY root_generation DESC, id DESC LIMIT 1"
        with self._write_lock:
            row = self.conn.execute(
                f"""
                SELECT id, file_id, title, path, extension, size, modified_time,
                       volume_id, root_generation, search_generation
                FROM doc_info
                WHERE {where_sql}
                {order}
                """,
                params,
            ).fetchone()
        return self._row_to_doc(row) if row is not None else None

    def get_all_documents(
        self,
        *,
        root_generation: int | None = None,
        search_generation: int | None = None,
    ) -> list[IndexedDocument]:
        clauses: list[str] = []
        params: list[object] = []
        if root_generation is not None:
            clauses.append("root_generation = ?")
            params.append(int(root_generation))
        if search_generation is not None:
            clauses.append("search_generation = ?")
            params.append(int(search_generation))
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._write_lock:
            rows = self.conn.execute(
                f"""
                SELECT id, file_id, title, path, extension, size, modified_time,
                       volume_id, root_generation, search_generation
                FROM doc_info
                {where_sql}
                ORDER BY id
                """,
                params,
            ).fetchall()
        return [self._row_to_doc(row) for row in rows]

    def get_document_ids_before_generation(self, generation: int) -> list[int]:
        with self._write_lock:
            rows = self.conn.execute(
                "SELECT id FROM doc_info WHERE root_generation < ? ORDER BY id",
                (int(generation),),
            ).fetchall()
        return [int(row[0]) for row in rows]

    def get_document_ids_for_generation(self, generation: int) -> list[int]:
        with self._write_lock:
            rows = self.conn.execute(
                "SELECT id FROM doc_info WHERE root_generation = ? ORDER BY id",
                (int(generation),),
            ).fetchall()
        return [int(row[0]) for row in rows]

    def _has_indexed_chunks(self, document_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM bm25_chunk_stats WHERE document_id = ? LIMIT 1",
            (document_id,),
        ).fetchone()
        return row is not None

    def _allocate_document_id(self) -> int:
        row_doc = self.conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM doc_info"
        ).fetchone()
        row_seq = self.conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'doc_info'"
        ).fetchone()
        max_doc = int(row_doc[0]) if row_doc else 0
        max_seq = int(row_seq[0]) if row_seq else 0
        return max(max_doc, max_seq) + 1

    def _resolve_insert_identity(
        self,
        volume_id: str | int | None,
        file_id: str | int | None,
        target_path: str,
        root_generation: int = 0,
    ) -> tuple[str | None, str | None]:
        """Ensure ``(volume_id, file_id)`` does not collide within ``root_generation``."""
        norm_vol = normalize_volume_id(volume_id)
        norm_fid = normalize_file_id(file_id)
        if norm_vol is None or norm_fid is None:
            return norm_vol, norm_fid

        row = self.conn.execute(
            """
            SELECT id, path FROM doc_info
            WHERE volume_id = ? AND file_id = ? AND root_generation = ?
            """,
            (norm_vol, norm_fid, int(root_generation)),
        ).fetchone()
        if row is None:
            return norm_vol, norm_fid

        existing_id, existing_path = int(row[0]), row[1]
        if self._path_key(existing_path) == self._path_key(target_path):
            return norm_vol, norm_fid

        # If the previous owner is confirmed missing on disk, free file_id for the live file.
        if self._is_definitely_missing(existing_path):
            self.conn.execute(
                "UPDATE doc_info SET file_id = NULL WHERE id = ?",
                (existing_id,),
            )
            return norm_vol, norm_fid

        # Otherwise both files exist on disk (e.g. NTFS hardlink); skip file_id on this copy.
        return norm_vol, None

    def backfill_identity(
        self,
        document_id: int,
        volume_id: str | int | None,
        file_id: str | int | None,
    ) -> bool:
        """Populate missing ``doc_info.volume_id`` and ``file_id`` without reindexing."""
        norm_vol = normalize_volume_id(volume_id)
        norm_fid = normalize_file_id(file_id)
        if norm_vol is None and norm_fid is None:
            return False
        with self._write_lock:
            row = self.conn.execute(
                "SELECT volume_id, file_id, path, root_generation FROM doc_info WHERE id = ?",
                (document_id,),
            ).fetchone()
            if row is None:
                return False
            cur_vol = normalize_volume_id(row[0])
            cur_fid = normalize_file_id(row[1])
            target_vol = cur_vol if cur_vol is not None else norm_vol
            target_fid = cur_fid if cur_fid is not None else norm_fid
            if cur_vol is not None and cur_fid is not None:
                return False
            res_vol, res_fid = self._resolve_insert_identity(
                target_vol, target_fid, row[2], int(row[3] or 0)
            )
            if res_vol == cur_vol and res_fid == cur_fid:
                return False
            with self.conn:
                self.conn.execute(
                    "UPDATE doc_info SET volume_id = ?, file_id = ? WHERE id = ?",
                    (res_vol, res_fid, document_id),
                )
            return True

    def backfill_file_id(
        self,
        document_id: int,
        file_id: str | int | None,
        volume_id: str | int | None = None,
    ) -> bool:
        """Populate ``doc_info.file_id`` (and ``volume_id`` if supplied) when missing."""
        return self.backfill_identity(document_id, volume_id, file_id)

    def mark_document_generation(
        self,
        document_id: int,
        root_generation: int,
        *,
        identity: FileIdentity | None = None,
    ) -> None:
        """Promote an unchanged document row into ``root_generation`` and backfill identity."""
        with self._write_lock:
            row = self.conn.execute(
                "SELECT volume_id, file_id, path FROM doc_info WHERE id = ?",
                (int(document_id),),
            ).fetchone()
            if row is None:
                return
            cur_vol = normalize_volume_id(row[0])
            cur_fid = normalize_file_id(row[1])
            target_vol = cur_vol if cur_vol is not None else (identity.volume_id if identity else None)
            target_fid = cur_fid if cur_fid is not None else (identity.file_id if identity else None)
            res_vol, res_fid = self._resolve_insert_identity(
                target_vol, target_fid, row[2], int(root_generation)
            )
            with self.conn:
                self.conn.execute(
                    """
                    UPDATE doc_info
                    SET root_generation = ?, volume_id = ?, file_id = ?
                    WHERE id = ?
                    """,
                    (int(root_generation), res_vol, res_fid, int(document_id)),
                )

    # ------------------------------------------------------------------
    # Extraction & chunking (matches IndexBuild.build_files)
    # ------------------------------------------------------------------

    @staticmethod
    def _stem_tokens(path: Path) -> list[str]:
        return re.findall(r"[A-Za-z0-9]+", path.stem)

    @classmethod
    def _extract_leading_text(cls, path: Path) -> str | None:
        """Extract only enough leading text to reconstruct the first chunk safely."""
        if extraction is not _DEFAULT_EXTRACTION:
            return extraction(str(path))

        ext = path.suffix.lower()
        stem_tokens = cls._stem_tokens(path)
        prefix = f"{' '.join(stem_tokens)}. " if stem_tokens else ""
        # Buffer extra trailing sentences so page/paragraph/block boundaries never cut chunk 0.
        target_sentences = CHUNK_SIZE + 3

        if ext in (".txt", ".md"):
            raw_chunks: list[bytes] = []
            with open(path, "rb") as handle:
                head = handle.read(4)
                is_utf16 = head.startswith((b"\xff\xfe", b"\xfe\xff"))
                handle.seek(0)
                while True:
                    piece = handle.read(32768)
                    if not piece:
                        break
                    raw_chunks.append(piece)
                    data = b"".join(raw_chunks)
                    if is_utf16:
                        # Avoid splitting a 2-byte UTF-16 code unit mid-stream.
                        even_len = len(data) - (len(data) % 2)
                        combined = data[:even_len].decode("utf-16", errors="ignore")
                    else:
                        try:
                            combined = data.decode("utf-8-sig")
                        except UnicodeDecodeError:
                            combined = data.decode("cp1252", errors="replace")
                    if len(sent_tokenize(prefix + combined)) >= target_sentences:
                        return (
                            unicodedata.normalize("NFKC", combined)
                            if TEXT_NFKC_NORMALIZE
                            else combined
                        )
            data = b"".join(raw_chunks)
            if is_utf16:
                decoded = data.decode("utf-16")
            else:
                try:
                    decoded = data.decode("utf-8-sig")
                except UnicodeDecodeError:
                    decoded = data.decode("cp1252", errors="replace")
            return (
                unicodedata.normalize("NFKC", decoded)
                if TEXT_NFKC_NORMALIZE
                else decoded
            )

        if ext == ".pdf":
            from pypdf import PdfReader
            from app.Extractor.pdf_extraction import _page_has_images, ocr_pdf_pages_windows

            reader = PdfReader(str(path))
            if reader.is_encrypted:
                try:
                    if reader.decrypt("") == 0:
                        return ""
                except Exception:
                    return ""
            pages: list[str] = []
            for idx, page in enumerate(reader.pages):
                pg_text = page.extract_text() or ""
                if (
                    PDF_OCR_ENABLED
                    and os.name == "nt"
                    and len(pg_text.strip()) < PDF_OCR_MIN_CHARS
                    and _page_has_images(page)
                ):
                    ocr_map = ocr_pdf_pages_windows(path, [idx])
                    extra = ocr_map.get(idx, "")
                    if extra:
                        pg_text = f"{pg_text.strip()}\n{extra}".strip() if pg_text.strip() else extra
                pages.append(pg_text + "\n")
                combined = "".join(pages)
                if len(sent_tokenize(prefix + combined)) >= target_sentences:
                    return (
                        unicodedata.normalize("NFKC", combined)
                        if TEXT_NFKC_NORMALIZE
                        else combined
                    )
            combined = "".join(pages)
            return (
                unicodedata.normalize("NFKC", combined)
                if TEXT_NFKC_NORMALIZE
                else combined
            )

        if ext == ".docx":
            from docx import Document

            paras: list[str] = []
            with open(path, "rb") as handle:
                doc = Document(handle)
                for paragraph in doc.paragraphs:
                    paras.append(paragraph.text + "\n")
                    combined = "".join(paras)
                    if len(sent_tokenize(prefix + combined)) >= target_sentences:
                        return (
                            unicodedata.normalize("NFKC", combined)
                            if TEXT_NFKC_NORMALIZE
                            else combined
                        )
                seen_cells: set[int] = set()
                for table in doc.tables:
                    for row in table.rows:
                        row_texts: list[str] = []
                        for cell in row.cells:
                            cid = id(cell._tc)
                            if cid in seen_cells:
                                continue
                            seen_cells.add(cid)
                            ctext = cell.text.strip()
                            if ctext:
                                row_texts.append(ctext)
                        if row_texts:
                            paras.append(" | ".join(row_texts) + "\n")
                            combined = "".join(paras)
                            if len(sent_tokenize(prefix + combined)) >= target_sentences:
                                return (
                                    unicodedata.normalize("NFKC", combined)
                                    if TEXT_NFKC_NORMALIZE
                                    else combined
                                )
            combined = "".join(paras)
            return (
                unicodedata.normalize("NFKC", combined)
                if TEXT_NFKC_NORMALIZE
                else combined
            )

        return extraction(str(path))

    @classmethod
    def _extract_first_chunk(cls, path: Path) -> str | None:
        text = cls._extract_leading_text(path)
        if text is None or not text.strip():
            return None

        stem_tokens = cls._stem_tokens(path)
        if stem_tokens:
            text = f"{' '.join(stem_tokens)}. {text}"

        sentences = sent_tokenize(text)
        chunks = chunking(sentences, CHUNK_SIZE, CHUNK_OVERLAP)
        return chunks[0] if chunks else None

    @classmethod
    def _extract_and_chunk(cls, path: Path) -> list[str]:
        text = extraction(str(path))
        if text is None or not text.strip():
            return []

        stem_tokens = cls._stem_tokens(path)
        if stem_tokens:
            text = f"{' '.join(stem_tokens)}. {text}"

        sentences = sent_tokenize(text)
        return chunking(sentences, CHUNK_SIZE, CHUNK_OVERLAP)

    @staticmethod
    def _metadata_matches(
        doc: IndexedDocument,
        identity: FileIdentity,
    ) -> bool:
        return (
            doc.size == identity.size
            and abs(doc.modified_time - identity.modified_time) <= _MTIME_EPSILON
        )

    @staticmethod
    def _identity_matches_for_reuse(
        doc: IndexedDocument,
        identity: FileIdentity,
    ) -> bool:
        """Require verified same ``(volume_id, file_id)`` before reusing vectors on move."""
        if (
            doc.volume_id is None
            or doc.file_id is None
            or identity.volume_id is None
            or identity.file_id is None
        ):
            return False
        return (
            doc.volume_id == identity.volume_id
            and doc.file_id == identity.file_id
        )

    def _cleanup_staged_vectors_safely(self, staged_doc_id: int | None) -> bool:
        if staged_doc_id is None:
            return True
        try:
            self.semantic_obj.remove_document(staged_doc_id)
            return True
        except Exception:
            logger.warning(
                "Failed to clean up staged LanceDB vectors for doc_id=%s; "
                "leaving journal op non-terminal for recovery.",
                staged_doc_id,
                exc_info=True,
            )
            return False

    def _remove_superseded_vectors_safely(self, doc_ids: list[int]) -> bool:
        if not doc_ids:
            return True
        try:
            self.semantic_obj.remove_documents(doc_ids)
            return True
        except Exception:
            logger.warning(
                "Failed to delete superseded LanceDB vectors for doc_ids=%s; "
                "journal recovery / repair_consistency() will clean them up.",
                doc_ids,
                exc_info=True,
            )
            return False

    # ------------------------------------------------------------------
    # Core incremental operations
    # ------------------------------------------------------------------

    def index_file(
        self,
        raw_path: str | Path,
        *,
        force: bool = False,
        root_generation: int | None = None,
        search_generation: int | None = None,
        supersede_doc_id: int | None = None,
        publication_guard: PublicationGuard | None = None,
        expected_meta: FileMetadataSnapshot | None = None,
    ) -> IndexOperationResult:
        """Index a new file or atomically replace an existing document's index."""
        path = self._normalize_path(raw_path)
        ext = path.suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            return IndexOperationResult(
                status="skipped_unsupported",
                path=str(path),
                reason="unsupported_extension",
            )

        with self._document_locks(path):
            identity = self._wait_until_readable(path)
            start_meta, start_status = self.stat_metadata_snapshot(path)
            if start_status == "missing":
                raise FileNotFoundError(str(path))
            if start_status != "ok" or start_meta is None:
                return IndexOperationResult(
                    status="unknown_inaccessible",
                    path=str(path),
                    reason="metadata_inaccessible",
                )
            if expected_meta is not None and start_meta != expected_meta:
                return IndexOperationResult(
                    status="stale_modified",
                    path=str(path),
                    reason="metadata_changed_before_extract",
                )

            with self._write_lock:
                existing = self.get_document_by_path(
                    path, root_generation=root_generation
                )
                if root_generation is None and existing is None:
                    elig = resolve_search_eligibility(self.conn)
                    target_gen = (
                        int(elig.root_generation)
                        if elig.enforced and elig.root_generation is not None
                        else 0
                    )
                    default_search_gen = (
                        int(elig.searchable_generation)
                        if elig.enforced and elig.searchable_generation is not None
                        else target_gen
                    )
                else:
                    target_gen = (
                        int(root_generation)
                        if root_generation is not None
                        else (existing.root_generation if existing is not None else 0)
                    )
                    default_search_gen = (
                        existing.search_generation
                        if (root_generation is None and existing is not None)
                        else target_gen
                    )
                target_search_gen = (
                    int(search_generation)
                    if search_generation is not None
                    else default_search_gen
                )
                if (
                    not force
                    and supersede_doc_id is None
                    and existing is not None
                    and self._metadata_matches(existing, identity)
                    and self._has_indexed_chunks(existing.id)
                ):
                    needs_vol = existing.volume_id is None and identity.volume_id is not None
                    needs_fid = existing.file_id is None and identity.file_id is not None
                    if needs_vol or needs_fid:
                        cur_vol = existing.volume_id if existing.volume_id is not None else identity.volume_id
                        cur_fid = existing.file_id if existing.file_id is not None else identity.file_id
                        res_vol, res_fid = self._resolve_insert_identity(
                            cur_vol, cur_fid, existing.path, target_gen
                        )
                        with self.conn:
                            self.conn.execute(
                                "UPDATE doc_info SET volume_id = ?, file_id = ? WHERE id = ?",
                                (res_vol, res_fid, existing.id),
                            )
                    return IndexOperationResult(
                        status="unchanged",
                        path=existing.path,
                        document_id=existing.id,
                    )

            # Prepare chunks and embeddings in memory BEFORE mutating persistent stores.
            chunks = self._extract_and_chunk(path)
            if not chunks:
                with self._write_lock:
                    existing = self.get_document_by_path(
                        path, root_generation=root_generation
                    )
                    ids_to_clear = sorted(
                        {
                            did
                            for did in (
                                existing.id if existing is not None else None,
                                supersede_doc_id,
                            )
                            if did is not None
                        }
                    )
                    if publication_guard is not None and not publication_guard.begin_commit():
                        return IndexOperationResult(
                            status="stale_aborted",
                            path=str(path),
                            reason="stale_sequence",
                        )
                    final_meta, final_status = self.stat_metadata_snapshot(path)
                    if final_status != "ok" or final_meta is None or final_meta != start_meta:
                        if publication_guard is not None:
                            publication_guard.abort_commit()
                        abort_status = (
                            "stale_missing"
                            if final_status == "missing"
                            else (
                                "unknown_inaccessible"
                                if final_status == "inaccessible"
                                else "stale_modified"
                            )
                        )
                        return IndexOperationResult(
                            status=abort_status,
                            path=str(path),
                            reason=abort_status,
                        )
                    if ids_to_clear:
                        self.delete_documents_by_ids(ids_to_clear)
                return IndexOperationResult(
                    status="skipped_empty",
                    path=str(path),
                    reason="empty_content",
                )

            def _report_chunks(done: int, total: int) -> None:
                self._current_chunk_progress = (int(done), int(total))

            self._current_chunk_progress = (0, len(chunks))
            try:
                try:
                    raw_emb = self.semantic_obj.generate_embedding(
                        chunks, on_progress=_report_chunks
                    )
                except TypeError:
                    raw_emb = self.semantic_obj.generate_embedding(chunks)
                embeddings = np.atleast_2d(raw_emb)
            finally:
                self._current_chunk_progress = None
            if len(embeddings) != len(chunks):
                raise RuntimeError(
                    f"Embedding count mismatch for {path}: {len(embeddings)} != {len(chunks)}"
                )

            with self._write_lock:
                existing = self.get_document_by_path(
                    path, root_generation=root_generation
                )
                old_doc_id = existing.id if existing is not None else None
                if root_generation is None and existing is None:
                    elig = resolve_search_eligibility(self.conn)
                    target_gen = (
                        int(elig.root_generation)
                        if elig.enforced and elig.root_generation is not None
                        else 0
                    )
                    default_search_gen = (
                        int(elig.searchable_generation)
                        if elig.enforced and elig.searchable_generation is not None
                        else target_gen
                    )
                else:
                    target_gen = (
                        int(root_generation)
                        if root_generation is not None
                        else (existing.root_generation if existing is not None else 0)
                    )
                    default_search_gen = (
                        existing.search_generation
                        if (root_generation is None and existing is not None)
                        else target_gen
                    )
                target_search_gen = (
                    int(search_generation)
                    if search_generation is not None
                    else default_search_gen
                )
                replaced_ids = sorted(
                    {did for did in (old_doc_id, supersede_doc_id) if did is not None}
                )

                # Journal Step 0: Durably record intent & reserve unique staged IDs.
                op_id, new_doc_id, chunk_ids = self._journal_prepare_locked(
                    op_type="INDEX_REPLACE",
                    target_path=path,
                    root_generation=target_gen,
                    num_chunks=len(chunks),
                    allocate_doc_id=True,
                    superseded_doc_ids=replaced_ids,
                    expected_size=identity.size,
                )
                assert new_doc_id is not None

                # Step A: Write new vectors to LanceDB under unique staged_doc_id.
                try:
                    self.semantic_obj.add_embeddings(chunk_ids, new_doc_id, embeddings)
                    self._journal_set_phase_locked(op_id, JOURNAL_VECTORS_STAGED)
                except Exception as exc:
                    if self._cleanup_staged_vectors_safely(new_doc_id):
                        try:
                            self._journal_set_phase_locked(
                                op_id,
                                JOURNAL_ROLLED_BACK,
                                last_error=f"{type(exc).__name__}: {exc}",
                            )
                        except Exception:
                            logger.warning(
                                "Failed to mark journal op_id=%s ROLLED_BACK",
                                op_id,
                                exc_info=True,
                            )
                    raise

                # Two-phase commit gate: check ledger sequence (microsecond leaf lock),
                # then re-stat file metadata (no SHA-256) immediately before SQLite commit.
                if publication_guard is not None and not publication_guard.begin_commit():
                    if self._cleanup_staged_vectors_safely(new_doc_id):
                        self._journal_set_phase_locked(
                            op_id,
                            JOURNAL_ROLLED_BACK,
                            last_error="stale_sequence",
                        )
                    return IndexOperationResult(
                        status="stale_aborted",
                        path=str(path),
                        reason="stale_sequence",
                    )

                final_meta, final_status = self.stat_metadata_snapshot(path)
                if final_status != "ok" or final_meta is None or final_meta != start_meta:
                    if publication_guard is not None:
                        publication_guard.abort_commit()
                    abort_status = (
                        "stale_missing"
                        if final_status == "missing"
                        else (
                            "unknown_inaccessible"
                            if final_status == "inaccessible"
                            else "stale_modified"
                        )
                    )
                    if self._cleanup_staged_vectors_safely(new_doc_id):
                        self._journal_set_phase_locked(
                            op_id,
                            JOURNAL_ROLLED_BACK,
                            last_error=abort_status,
                        )
                    return IndexOperationResult(
                        status=abort_status,
                        path=str(path),
                        reason=abort_status,
                    )

                # Step B: Atomically swap metadata + BM25 entries AND mark SQLITE_COMMITTED.
                try:
                    with self._immediate_tx():
                        for obsolete_id in replaced_ids:
                            self.bm25_obj.remove_document(obsolete_id, commit=False)
                            self.conn.execute(
                                "DELETE FROM doc_info WHERE id = ?",
                                (obsolete_id,),
                            )

                        insert_vol_id, insert_file_id = self._resolve_insert_identity(
                            identity.volume_id,
                            identity.file_id,
                            str(path),
                            target_gen,
                        )
                        self.conn.execute(
                            """
                            INSERT INTO doc_info (
                                id, volume_id, file_id, title, path, extension,
                                size, modified_time, first_chunk_id, root_generation,
                                search_generation
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                new_doc_id,
                                insert_vol_id,
                                insert_file_id,
                                path.name,
                                str(path),
                                ext,
                                identity.size,
                                identity.modified_time,
                                chunk_ids[0],
                                target_gen,
                                target_search_gen,
                            ),
                        )

                        for cid, chunk in zip(chunk_ids, chunks):
                            self.bm25_obj.add_document(
                                cid, new_doc_id, chunk, commit=False
                            )

                        self._journal_set_phase_in_tx(
                            op_id,
                            JOURNAL_SQLITE_COMMITTED,
                            superseded_doc_ids=replaced_ids,
                        )
                except Exception as exc:
                    if publication_guard is not None:
                        publication_guard.abort_commit()
                    # Compensate LanceDB write if SQLite rolled back.
                    if self._cleanup_staged_vectors_safely(new_doc_id):
                        try:
                            self._journal_set_phase_locked(
                                op_id,
                                JOURNAL_ROLLED_BACK,
                                last_error=f"{type(exc).__name__}: {exc}",
                            )
                        except Exception:
                            logger.warning(
                                "Failed to mark journal op_id=%s ROLLED_BACK",
                                op_id,
                                exc_info=True,
                            )
                    raise

                # Step C: Remove superseded vectors from LanceDB, then mark DONE.
                if not replaced_ids or self._remove_superseded_vectors_safely(replaced_ids):
                    try:
                        self._journal_set_phase_locked(op_id, JOURNAL_DONE)
                    except Exception:
                        logger.warning(
                            "Failed to mark journal op_id=%s DONE",
                            op_id,
                            exc_info=True,
                        )

            return IndexOperationResult(
                status="updated" if old_doc_id is not None else "indexed",
                path=str(path),
                document_id=new_doc_id,
                chunk_count=len(chunks),
            )

    def _delete_by_id_locked(self, document_id: int) -> None:
        with self._write_lock:
            with self.conn:
                self.bm25_obj.remove_document(document_id, commit=False)
                self.conn.execute(
                    "DELETE FROM doc_info WHERE id = ?",
                    (document_id,),
                )
            self.semantic_obj.remove_document(document_id)

    def _get_first_chunk_id(self, document_id: int) -> int | None:
        with self._write_lock:
            row = self.conn.execute(
                "SELECT first_chunk_id FROM doc_info WHERE id = ?",
                (document_id,),
            ).fetchone()
            if row is not None and row[0] is not None:
                return int(row[0])
            min_row = self.conn.execute(
                "SELECT MIN(chunk_id) FROM bm25_chunk_stats WHERE document_id = ?",
                (document_id,),
            ).fetchone()
            if min_row is None or min_row[0] is None:
                return None
            return int(min_row[0])

    def delete_documents_by_ids(self, doc_ids: list[int]) -> list[int]:
        """Idempotently remove documents by ID from SQLite (doc_info + BM25) and LanceDB."""
        unique_ids = sorted({int(doc_id) for doc_id in doc_ids})
        if not unique_ids:
            return []
        with self._write_lock:
            op_id, _, _ = self._journal_prepare_locked(
                op_type="DELETE",
                target_path=f"doc_ids:{len(unique_ids)}",
                superseded_doc_ids=unique_ids,
            )
            try:
                with self._immediate_tx():
                    for doc_id in unique_ids:
                        self.bm25_obj.remove_document(doc_id, commit=False)
                    for start in range(0, len(unique_ids), SQLITE_IN_BATCH_SIZE):
                        batch = unique_ids[start : start + SQLITE_IN_BATCH_SIZE]
                        placeholders = ",".join("?" for _ in batch)
                        self.conn.execute(
                            f"DELETE FROM doc_info WHERE id IN ({placeholders})",
                            batch,
                        )
                    self._journal_set_phase_in_tx(
                        op_id,
                        JOURNAL_SQLITE_COMMITTED,
                        superseded_doc_ids=unique_ids,
                    )
            except Exception as exc:
                self._journal_set_phase_locked(
                    op_id,
                    JOURNAL_ROLLED_BACK,
                    last_error=f"{type(exc).__name__}: {exc}",
                )
                raise

            # Propagate LanceDB errors so bulk recovery cleanup (recovery_cleanup_docs)
            # retains pending IDs while operation_journal stays at SQLITE_COMMITTED for retry.
            self.semantic_obj.remove_documents(unique_ids)
            try:
                self._journal_set_phase_locked(op_id, JOURNAL_DONE)
            except Exception:
                logger.warning(
                    "Failed to mark DELETE journal op_id=%s DONE",
                    op_id,
                    exc_info=True,
                )
        return unique_ids

    def delete_file(
        self,
        raw_path: str | Path,
        *,
        only_if_missing: bool = False,
        root_generation: int | None = None,
        publication_guard: PublicationGuard | None = None,
    ) -> IndexOperationResult:
        """Remove a document from SQLite (doc_info + BM25) and LanceDB."""
        norm = Path(os.path.normpath(os.path.abspath(str(raw_path))))
        with self._document_locks(norm):
            if only_if_missing and not self._is_definitely_missing(norm):
                return IndexOperationResult(
                    status="skipped_exists",
                    path=str(norm),
                )
            with self._write_lock:
                existing = self.get_document_by_path(
                    norm, root_generation=root_generation
                )
                if existing is None:
                    return IndexOperationResult(
                        status="not_found",
                        path=str(norm),
                    )
                if publication_guard is not None and not publication_guard.begin_commit():
                    return IndexOperationResult(
                        status="stale_aborted",
                        path=str(norm),
                        reason="stale_sequence",
                    )
                op_id, _, _ = self._journal_prepare_locked(
                    op_type="DELETE",
                    target_path=existing.path,
                    root_generation=existing.root_generation,
                    superseded_doc_ids=[existing.id],
                )
                try:
                    with self._immediate_tx():
                        self.bm25_obj.remove_document(existing.id, commit=False)
                        self.conn.execute(
                            "DELETE FROM doc_info WHERE id = ?",
                            (existing.id,),
                        )
                        self._journal_set_phase_in_tx(
                            op_id,
                            JOURNAL_SQLITE_COMMITTED,
                            superseded_doc_ids=[existing.id],
                        )
                except Exception as exc:
                    if publication_guard is not None:
                        publication_guard.abort_commit()
                    self._journal_set_phase_locked(
                        op_id,
                        JOURNAL_ROLLED_BACK,
                        last_error=f"{type(exc).__name__}: {exc}",
                    )
                    raise

                if self._remove_superseded_vectors_safely([existing.id]):
                    try:
                        self._journal_set_phase_locked(op_id, JOURNAL_DONE)
                    except Exception:
                        logger.warning(
                            "Failed to mark DELETE journal op_id=%s DONE",
                            op_id,
                            exc_info=True,
                        )
                return IndexOperationResult(
                    status="deleted",
                    path=existing.path,
                    document_id=existing.id,
                )

    def _update_first_chunk_on_rename(
        self,
        old_doc: IndexedDocument,
        new_norm: Path,
        identity: FileIdentity,
        target_root_generation: int | None = None,
        target_search_generation: int | None = None,
        publication_guard: PublicationGuard | None = None,
        start_meta: FileMetadataSnapshot | None = None,
    ) -> IndexOperationResult | None:
        """Regenerate only chunk 0 under a brand-new ``staged_doc_id``.

        Streams existing tail vectors in bounded batches from LanceDB into the
        new ``staged_doc_id`` with freshly allocated ``chunk_id``s so ``old_doc.id``
        is never mutated in place. Falls back to full re-index (returns ``None``)
        if tail vectors cannot be verified.
        """
        with self._write_lock:
            old_chunk_0 = self._get_first_chunk_id(old_doc.id)
            if old_chunk_0 is None:
                return None
            tail_rows = self.conn.execute(
                """
                SELECT chunk_id, length FROM bm25_chunk_stats
                WHERE document_id = ? AND chunk_id != ?
                ORDER BY chunk_id
                """,
                (old_doc.id, old_chunk_0),
            ).fetchall()
            tail_entries = [(int(r[0]), int(r[1])) for r in tail_rows]

        new_chunk_0 = self._extract_first_chunk(new_norm)
        if new_chunk_0 is None:
            return None

        new_vec_0 = np.atleast_2d(self.semantic_obj.generate_embedding([new_chunk_0]))
        if len(new_vec_0) != 1:
            raise RuntimeError(
                f"Expected 1 chunk embedding for first-chunk rename of {new_norm}"
            )

        target_gen = (
            int(target_root_generation)
            if target_root_generation is not None
            else old_doc.root_generation
        )
        target_sgen = (
            int(target_search_generation)
            if target_search_generation is not None
            else old_doc.search_generation
        )

        with self._write_lock:
            dest_doc_pre = self.get_document_by_path(
                new_norm, root_generation=target_gen
            )
            superseded_pre = sorted(
                {
                    did
                    for did in (
                        old_doc.id,
                        dest_doc_pre.id if (dest_doc_pre is not None and dest_doc_pre.id != old_doc.id) else None,
                    )
                    if did is not None
                }
            )
            total_chunks = 1 + len(tail_entries)
            op_id, staged_doc_id, new_chunk_ids = self._journal_prepare_locked(
                op_type="RENAME_FIRST_CHUNK",
                target_path=new_norm,
                source_path=old_doc.path,
                root_generation=target_gen,
                num_chunks=total_chunks,
                allocate_doc_id=True,
                superseded_doc_ids=superseded_pre,
                expected_size=identity.size,
            )
            assert staged_doc_id is not None
            new_chunk_0_id = new_chunk_ids[0]
            tail_chunk_map = {
                old_cid: new_cid
                for (old_cid, _length), new_cid in zip(tail_entries, new_chunk_ids[1:])
            }

            # Step A: Stage chunk 0 + bounded/batched tail vector copy under unique staged_doc_id.
            try:
                self.semantic_obj.add_embeddings(
                    [new_chunk_0_id], staged_doc_id, new_vec_0
                )
                if tail_chunk_map:
                    copied = self.semantic_obj.copy_document_vectors_batched(
                        old_doc.id,
                        staged_doc_id,
                        tail_chunk_map,
                        batch_size=RENAME_VECTOR_COPY_BATCH_SIZE,
                    )
                    if copied != len(tail_chunk_map):
                        if self._cleanup_staged_vectors_safely(staged_doc_id):
                            self._journal_set_phase_locked(
                                op_id,
                                JOURNAL_ROLLED_BACK,
                                last_error=(
                                    f"tail_vector_count_mismatch:{copied}!={len(tail_chunk_map)}"
                                ),
                            )
                        return None
                self._journal_set_phase_locked(op_id, JOURNAL_VECTORS_STAGED)
            except Exception as exc:
                if self._cleanup_staged_vectors_safely(staged_doc_id):
                    try:
                        self._journal_set_phase_locked(
                            op_id,
                            JOURNAL_ROLLED_BACK,
                            last_error=f"{type(exc).__name__}: {exc}",
                        )
                    except Exception:
                        logger.warning(
                            "Failed to mark journal op_id=%s ROLLED_BACK",
                            op_id,
                            exc_info=True,
                        )
                return None

            # Two-phase commit gate before mutating SQLite.
            if publication_guard is not None and not publication_guard.begin_commit():
                if self._cleanup_staged_vectors_safely(staged_doc_id):
                    self._journal_set_phase_locked(
                        op_id,
                        JOURNAL_ROLLED_BACK,
                        last_error="stale_sequence",
                    )
                return IndexOperationResult(
                    status="stale_aborted",
                    path=str(new_norm),
                    reason="stale_sequence",
                )
            if start_meta is not None:
                final_meta, final_status = self.stat_metadata_snapshot(new_norm)
                if final_status != "ok" or final_meta is None or final_meta != start_meta:
                    if publication_guard is not None:
                        publication_guard.abort_commit()
                    abort_status = (
                        "stale_missing"
                        if final_status == "missing"
                        else (
                            "unknown_inaccessible"
                            if final_status == "inaccessible"
                            else "stale_modified"
                        )
                    )
                    if self._cleanup_staged_vectors_safely(staged_doc_id):
                        self._journal_set_phase_locked(
                            op_id,
                            JOURNAL_ROLLED_BACK,
                            last_error=abort_status,
                        )
                    return IndexOperationResult(
                        status=abort_status,
                        path=str(new_norm),
                        reason=abort_status,
                    )

            # Step B: Single atomic SQLite transaction copying tail BM25 rows, adding chunk 0,
            # inserting staged_doc_id, deleting old_doc.id (+ overwritten dest), and marking SQLITE_COMMITTED.
            replaced_ids: list[int] = [old_doc.id]
            try:
                with self._immediate_tx():
                    # Re-verify source doc still exists so a concurrent delete
                    # cannot be resurrected by inserting staged_doc_id.
                    still_exists = self.conn.execute(
                        "SELECT 1 FROM doc_info WHERE id = ?",
                        (old_doc.id,),
                    ).fetchone()
                    if still_exists is None:
                        raise RuntimeError(f"source_doc_missing:{old_doc.id}")
                    dest_doc = self.get_document_by_path(
                        new_norm, root_generation=target_gen
                    )
                    if dest_doc is not None and dest_doc.id != old_doc.id:
                        replaced_ids.append(dest_doc.id)
                    replaced_ids = sorted(set(replaced_ids))

                    # Copy tail BM25 postings & chunk stats FIRST (before deleting old_doc.id).
                    for old_cid, length in tail_entries:
                        new_cid = tail_chunk_map[old_cid]
                        self.conn.execute(
                            """
                            INSERT INTO bm25_chunk_stats (chunk_id, document_id, length)
                            VALUES (?, ?, ?)
                            """,
                            (new_cid, staged_doc_id, length),
                        )
                        self.conn.execute(
                            """
                            INSERT INTO bm25_postings (term, chunk_id, frequency)
                            SELECT term, ?, frequency FROM bm25_postings WHERE chunk_id = ?
                            """,
                            (new_cid, old_cid),
                        )
                        self.conn.execute(
                            """
                            UPDATE bm25_stats
                            SET total_length = total_length + ?, chunk_count = chunk_count + 1
                            WHERE id = 1
                            """,
                            (length,),
                        )

                    for obsolete_id in replaced_ids:
                        self.bm25_obj.remove_document(obsolete_id, commit=False)
                        self.conn.execute(
                            "DELETE FROM doc_info WHERE id = ?",
                            (obsolete_id,),
                        )

                    cand_vol = (
                        identity.volume_id
                        if identity.volume_id is not None
                        else old_doc.volume_id
                    )
                    cand_fid = (
                        identity.file_id
                        if identity.file_id is not None
                        else old_doc.file_id
                    )
                    res_vol, res_fid = self._resolve_insert_identity(
                        cand_vol, cand_fid, str(new_norm), target_gen
                    )
                    self.conn.execute(
                        """
                        INSERT INTO doc_info (
                            id, volume_id, file_id, title, path, extension,
                            size, modified_time, first_chunk_id, root_generation,
                            search_generation
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            staged_doc_id,
                            res_vol,
                            res_fid,
                            new_norm.name,
                            str(new_norm),
                            new_norm.suffix.lower(),
                            identity.size,
                            identity.modified_time,
                            new_chunk_0_id,
                            target_gen,
                            target_sgen,
                        ),
                    )
                    self.bm25_obj.add_document(
                        new_chunk_0_id, staged_doc_id, new_chunk_0, commit=False
                    )
                    self._journal_set_phase_in_tx(
                        op_id,
                        JOURNAL_SQLITE_COMMITTED,
                        superseded_doc_ids=replaced_ids,
                    )
            except Exception as exc:
                if publication_guard is not None:
                    publication_guard.abort_commit()
                if self._cleanup_staged_vectors_safely(staged_doc_id):
                    try:
                        self._journal_set_phase_locked(
                            op_id,
                            JOURNAL_ROLLED_BACK,
                            last_error=f"{type(exc).__name__}: {exc}",
                        )
                    except Exception:
                        logger.warning(
                            "Failed to mark journal op_id=%s ROLLED_BACK",
                            op_id,
                            exc_info=True,
                        )
                raise

            # Step C: Remove superseded LanceDB docs and mark journal DONE.
            if self._remove_superseded_vectors_safely(replaced_ids):
                try:
                    self._journal_set_phase_locked(op_id, JOURNAL_DONE)
                except Exception:
                    logger.warning(
                        "Failed to mark RENAME_FIRST_CHUNK journal op_id=%s DONE",
                        op_id,
                        exc_info=True,
                    )

        return IndexOperationResult(
            status="renamed",
            path=str(new_norm),
            document_id=staged_doc_id,
        )

    def rename_or_move(
        self,
        old_raw_path: str | Path,
        new_raw_path: str | Path,
        *,
        is_dest_monitored: bool = True,
        source_root_generation: int | None = None,
        target_root_generation: int | None = None,
        target_search_generation: int | None = None,
        publication_guard: PublicationGuard | None = None,
    ) -> IndexOperationResult:
        """Handle file renames and moves across or within selected folders.

        - Supported -> unsupported / outside boundary: removes document.
        - Supported -> different supported extension: full re-extraction & reindex.
        - Same filename stem & unchanged contents & verified identity: metadata-only update (0 embeddings).
        - Changed filename stem & unchanged contents & verified identity: updates only chunk 0 under staged_doc_id.
        - Modified contents / missing or mismatched identity: full replacement.
        """
        old_norm = Path(os.path.normpath(os.path.abspath(str(old_raw_path))))
        new_norm = self._normalize_path(new_raw_path)

        if not is_dest_monitored or new_norm.suffix.lower() not in SUPPORTED_EXTENSIONS:
            return self.delete_file(
                old_norm,
                root_generation=source_root_generation,
                publication_guard=publication_guard,
            )

        with self._document_locks(old_norm, new_norm):
            with self._write_lock:
                old_doc = self.get_document_by_path(
                    old_norm, root_generation=source_root_generation
                )

            if old_doc is not None:
                target_gen = (
                    int(target_root_generation)
                    if target_root_generation is not None
                    else old_doc.root_generation
                )
                identity = self._wait_until_readable(new_norm)
                start_meta, start_status = self.stat_metadata_snapshot(new_norm)
                if start_status == "missing":
                    raise FileNotFoundError(str(new_norm))
                if start_status != "ok" or start_meta is None:
                    return IndexOperationResult(
                        status="unknown_inaccessible",
                        path=str(new_norm),
                        reason="metadata_inaccessible",
                    )
                old_ext = (old_doc.extension or "").lower()
                new_ext = new_norm.suffix.lower()

                if (
                    old_ext == new_ext
                    and self._metadata_matches(old_doc, identity)
                    and self._identity_matches_for_reuse(old_doc, identity)
                ):
                    old_stems = self._stem_tokens(Path(old_doc.path))
                    new_stems = self._stem_tokens(new_norm)

                    if old_stems == new_stems:
                        with self._write_lock:
                            if publication_guard is not None and not publication_guard.begin_commit():
                                return IndexOperationResult(
                                    status="stale_aborted",
                                    path=str(new_norm),
                                    reason="stale_sequence",
                                )
                            final_meta, final_status = self.stat_metadata_snapshot(new_norm)
                            if final_status != "ok" or final_meta is None or final_meta != start_meta:
                                if publication_guard is not None:
                                    publication_guard.abort_commit()
                                abort_status = (
                                    "stale_missing"
                                    if final_status == "missing"
                                    else (
                                        "unknown_inaccessible"
                                        if final_status == "inaccessible"
                                        else "stale_modified"
                                    )
                                )
                                return IndexOperationResult(
                                    status=abort_status,
                                    path=str(new_norm),
                                    reason=abort_status,
                                )
                            dest_doc = self.get_document_by_path(
                                new_norm, root_generation=target_gen
                            )
                            stale_dest_ids = (
                                [dest_doc.id]
                                if (dest_doc is not None and dest_doc.id != old_doc.id)
                                else []
                            )
                            op_id, _, _ = self._journal_prepare_locked(
                                op_type="RENAME_META",
                                target_path=new_norm,
                                source_path=old_doc.path,
                                root_generation=target_gen,
                                superseded_doc_ids=stale_dest_ids,
                                expected_size=identity.size,
                            )
                            stale_dest_id: int | None = None
                            try:
                                with self._immediate_tx():
                                    dest_doc = self.get_document_by_path(
                                        new_norm, root_generation=target_gen
                                    )
                                    if dest_doc is not None and dest_doc.id != old_doc.id:
                                        self.bm25_obj.remove_document(
                                            dest_doc.id, commit=False
                                        )
                                        self.conn.execute(
                                            "DELETE FROM doc_info WHERE id = ?",
                                            (dest_doc.id,),
                                        )
                                        stale_dest_id = dest_doc.id

                                    cand_vol = (
                                        identity.volume_id
                                        if identity.volume_id is not None
                                        else old_doc.volume_id
                                    )
                                    cand_fid = (
                                        identity.file_id
                                        if identity.file_id is not None
                                        else old_doc.file_id
                                    )
                                    res_vol, res_fid = self._resolve_insert_identity(
                                        cand_vol, cand_fid, str(new_norm), target_gen
                                    )
                                    cur = self.conn.execute(
                                        """
                                        UPDATE doc_info
                                        SET title = ?, path = ?, extension = ?, volume_id = ?,
                                            file_id = ?, root_generation = ?
                                        WHERE id = ?
                                        """,
                                        (
                                            new_norm.name,
                                            str(new_norm),
                                            new_ext,
                                            res_vol,
                                            res_fid,
                                            target_gen,
                                            old_doc.id,
                                        ),
                                    )
                                    if cur.rowcount != 1:
                                        raise RuntimeError(f"source_doc_missing:{old_doc.id}")
                                    self._journal_set_phase_in_tx(
                                        op_id,
                                        JOURNAL_SQLITE_COMMITTED,
                                        superseded_doc_ids=(
                                            [stale_dest_id] if stale_dest_id is not None else []
                                        ),
                                    )
                            except Exception as exc:
                                if publication_guard is not None:
                                    publication_guard.abort_commit()
                                self._journal_set_phase_locked(
                                    op_id,
                                    JOURNAL_ROLLED_BACK,
                                    last_error=f"{type(exc).__name__}: {exc}",
                                )
                                raise

                            if stale_dest_id is None or self._remove_superseded_vectors_safely(
                                [stale_dest_id]
                            ):
                                try:
                                    self._journal_set_phase_locked(op_id, JOURNAL_DONE)
                                except Exception:
                                    logger.warning(
                                        "Failed to mark RENAME_META journal op_id=%s DONE",
                                        op_id,
                                        exc_info=True,
                                    )

                        return IndexOperationResult(
                            status="renamed",
                            path=str(new_norm),
                            document_id=old_doc.id,
                        )

                    if bool(old_stems) == bool(new_stems):
                        partial_result = self._update_first_chunk_on_rename(
                            old_doc,
                            new_norm,
                            identity,
                            target_root_generation=target_gen,
                            target_search_generation=target_search_generation,
                            publication_guard=publication_guard,
                            start_meta=start_meta,
                        )
                        if partial_result is not None:
                            return partial_result

                # Extension changed, stem presence toggled, or contents modified -> prepare replacement first.
                replace_search_gen = (
                    int(target_search_generation)
                    if target_search_generation is not None
                    else (
                        old_doc.search_generation
                        if (source_root_generation is None and target_root_generation is not None)
                        else target_gen
                    )
                )
                return self.index_file(
                    new_norm,
                    force=True,
                    root_generation=target_gen,
                    search_generation=replace_search_gen,
                    supersede_doc_id=old_doc.id,
                    publication_guard=publication_guard,
                )

            return self.index_file(
                new_norm,
                root_generation=target_root_generation,
                search_generation=target_search_generation,
                publication_guard=publication_guard,
            )

    def get_document_by_id(self, document_id: int) -> IndexedDocument | None:
        with self._write_lock:
            row = self.conn.execute(
                """
                SELECT id, file_id, title, path, extension, size, modified_time,
                       volume_id, root_generation, search_generation
                FROM doc_info
                WHERE id = ?
                """,
                (int(document_id),),
            ).fetchone()
        return self._row_to_doc(row) if row is not None else None

    def rename_doc_by_id(
        self,
        doc_id: int,
        new_raw_path: str | Path,
        *,
        expected_volume_id: str | None = None,
        expected_file_id: str | None = None,
        target_root_generation: int | None = None,
        target_search_generation: int | None = None,
        require_metadata_match: bool = False,
        publication_guard: PublicationGuard | None = None,
    ) -> IndexOperationResult:
        """Relocate a specific ``doc_id`` to ``new_raw_path`` without touching its old path.

        Used by cross-path reconciliation moves when the source path has a newer
        live event (e.g., an unrelated file recreated at ``A.pdf`` while original
        ``A.pdf`` now sits at ``B.pdf``).
        """
        new_norm = self._normalize_path(new_raw_path)
        if new_norm.suffix.lower() not in SUPPORTED_EXTENSIONS:
            return IndexOperationResult(
                status="skipped_unsupported",
                path=str(new_norm),
                reason="unsupported_extension",
            )
        with self._document_locks(new_norm):
            with self._write_lock:
                old_doc = self.get_document_by_id(doc_id)
            if old_doc is None:
                return IndexOperationResult(
                    status="not_found",
                    path=str(new_norm),
                    reason="source_doc_missing",
                )
            identity = self._wait_until_readable(new_norm)
            start_meta, start_status = self.stat_metadata_snapshot(new_norm)
            if start_status == "missing":
                raise FileNotFoundError(str(new_norm))
            if start_status != "ok" or start_meta is None:
                return IndexOperationResult(
                    status="unknown_inaccessible",
                    path=str(new_norm),
                    reason="metadata_inaccessible",
                )

            exp_vol = normalize_volume_id(expected_volume_id) or old_doc.volume_id
            exp_fid = normalize_file_id(expected_file_id) or old_doc.file_id
            if (
                exp_vol is None
                or exp_fid is None
                or identity.volume_id != exp_vol
                or identity.file_id != exp_fid
            ):
                return IndexOperationResult(
                    status="identity_mismatch",
                    path=str(new_norm),
                    reason="identity_mismatch",
                )

            old_ext = (old_doc.extension or "").lower()
            new_ext = new_norm.suffix.lower()
            if old_ext != new_ext or not self._metadata_matches(old_doc, identity):
                if require_metadata_match:
                    return IndexOperationResult(
                        status="metadata_mismatch",
                        path=str(new_norm),
                        reason="metadata_mismatch",
                    )
                target_gen = (
                    int(target_root_generation)
                    if target_root_generation is not None
                    else old_doc.root_generation
                )
                return self.index_file(
                    new_norm,
                    force=True,
                    root_generation=target_gen,
                    search_generation=target_search_generation,
                    supersede_doc_id=old_doc.id,
                    publication_guard=publication_guard,
                )

            target_gen = (
                int(target_root_generation)
                if target_root_generation is not None
                else old_doc.root_generation
            )
            old_stems = self._stem_tokens(Path(old_doc.path))
            new_stems = self._stem_tokens(new_norm)
            if old_stems == new_stems:
                with self._write_lock:
                    if publication_guard is not None and not publication_guard.begin_commit():
                        return IndexOperationResult(
                            status="stale_aborted",
                            path=str(new_norm),
                            reason="stale_sequence",
                        )
                    final_meta, final_status = self.stat_metadata_snapshot(new_norm)
                    if final_status != "ok" or final_meta is None or final_meta != start_meta:
                        if publication_guard is not None:
                            publication_guard.abort_commit()
                        return IndexOperationResult(
                            status="stale_modified",
                            path=str(new_norm),
                            reason="stale_modified",
                        )
                    dest_doc = self.get_document_by_path(
                        new_norm, root_generation=target_gen
                    )
                    stale_dest_ids = (
                        [dest_doc.id]
                        if (dest_doc is not None and dest_doc.id != old_doc.id)
                        else []
                    )
                    op_id, _, _ = self._journal_prepare_locked(
                        op_type="RENAME_META",
                        target_path=new_norm,
                        source_path=old_doc.path,
                        root_generation=target_gen,
                        superseded_doc_ids=stale_dest_ids,
                        expected_size=identity.size,
                    )
                    stale_dest_id: int | None = None
                    try:
                        with self._immediate_tx():
                            if dest_doc is not None and dest_doc.id != old_doc.id:
                                self.bm25_obj.remove_document(dest_doc.id, commit=False)
                                self.conn.execute(
                                    "DELETE FROM doc_info WHERE id = ?",
                                    (dest_doc.id,),
                                )
                                stale_dest_id = dest_doc.id
                            res_vol, res_fid = self._resolve_insert_identity(
                                identity.volume_id, identity.file_id, str(new_norm), target_gen
                            )
                            cur = self.conn.execute(
                                """
                                UPDATE doc_info
                                SET title = ?, path = ?, extension = ?, volume_id = ?,
                                    file_id = ?, root_generation = ?
                                WHERE id = ?
                                """,
                                (
                                    new_norm.name,
                                    str(new_norm),
                                    new_ext,
                                    res_vol,
                                    res_fid,
                                    target_gen,
                                    old_doc.id,
                                ),
                            )
                            if cur.rowcount != 1:
                                raise RuntimeError(f"source_doc_missing:{old_doc.id}")
                            self._journal_set_phase_in_tx(
                                op_id,
                                JOURNAL_SQLITE_COMMITTED,
                                superseded_doc_ids=(
                                    [stale_dest_id] if stale_dest_id is not None else []
                                ),
                            )
                    except Exception as exc:
                        if publication_guard is not None:
                            publication_guard.abort_commit()
                        self._journal_set_phase_locked(
                            op_id,
                            JOURNAL_ROLLED_BACK,
                            last_error=f"{type(exc).__name__}: {exc}",
                        )
                        raise
                    if stale_dest_id is None or self._remove_superseded_vectors_safely(
                        [stale_dest_id]
                    ):
                        self._journal_set_phase_locked(op_id, JOURNAL_DONE)
                return IndexOperationResult(
                    status="renamed",
                    path=str(new_norm),
                    document_id=old_doc.id,
                )

            if bool(old_stems) == bool(new_stems):
                partial = self._update_first_chunk_on_rename(
                    old_doc,
                    new_norm,
                    identity,
                    target_root_generation=target_gen,
                    target_search_generation=target_search_generation,
                    publication_guard=publication_guard,
                    start_meta=start_meta,
                )
                if partial is not None:
                    return partial

            if require_metadata_match:
                return IndexOperationResult(
                    status="metadata_mismatch",
                    path=str(new_norm),
                    reason="metadata_mismatch",
                )
            return self.index_file(
                new_norm,
                force=True,
                root_generation=target_gen,
                search_generation=target_search_generation,
                supersede_doc_id=old_doc.id,
                publication_guard=publication_guard,
            )

    def delete_directory_prefix(
        self,
        dir_path: str | Path,
        *,
        root_generation: int | None = None,
    ) -> list[IndexOperationResult]:
        """Remove all indexed documents strictly inside ``dir_path``."""
        dir_norm = Path(os.path.normpath(os.path.abspath(str(dir_path))))
        checker = (
            self.validator
            if self.validator is not None
            else PathValidator(root_dir=dir_norm.parent)
        )

        with self._write_lock:
            if root_generation is not None:
                rows = self.conn.execute(
                    "SELECT id, path FROM doc_info WHERE root_generation = ?",
                    (int(root_generation),),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT id, path FROM doc_info"
                ).fetchall()
            targets = [
                (int(row[0]), row[1])
                for row in rows
                if checker.is_within_directory(row[1], dir_norm)
            ]
            if not targets:
                return []

            doc_ids = [doc_id for doc_id, _ in targets]
            op_id, _, _ = self._journal_prepare_locked(
                op_type="DELETE",
                target_path=str(dir_norm),
                root_generation=int(root_generation) if root_generation is not None else 0,
                superseded_doc_ids=doc_ids,
            )
            try:
                with self._immediate_tx():
                    for doc_id in doc_ids:
                        self.bm25_obj.remove_document(doc_id, commit=False)
                    for start in range(0, len(doc_ids), SQLITE_IN_BATCH_SIZE):
                        batch = doc_ids[start : start + SQLITE_IN_BATCH_SIZE]
                        placeholders = ",".join("?" for _ in batch)
                        self.conn.execute(
                            f"DELETE FROM doc_info WHERE id IN ({placeholders})",
                            batch,
                        )
                    self._journal_set_phase_in_tx(
                        op_id,
                        JOURNAL_SQLITE_COMMITTED,
                        superseded_doc_ids=doc_ids,
                    )
            except Exception as exc:
                self._journal_set_phase_locked(
                    op_id,
                    JOURNAL_ROLLED_BACK,
                    last_error=f"{type(exc).__name__}: {exc}",
                )
                raise

            if self._remove_superseded_vectors_safely(doc_ids):
                try:
                    self._journal_set_phase_locked(op_id, JOURNAL_DONE)
                except Exception:
                    logger.warning(
                        "Failed to mark DELETE prefix journal op_id=%s DONE",
                        op_id,
                        exc_info=True,
                    )

        return [
            IndexOperationResult(
                status="deleted",
                path=doc_path,
                document_id=doc_id,
            )
            for doc_id, doc_path in targets
        ]

    # ------------------------------------------------------------------
    # Consistency repair & compaction
    # ------------------------------------------------------------------

    def repair_consistency(self) -> dict[str, int]:
        """Remove orphan LanceDB rows, extra stale chunks, and corrupt SQLite records.

        - Skips ``staged_doc_id`` values belonging to active non-terminal journal rows.
        - Compares actual ``chunk_id`` sets (not raw counts) per committed document:
          extra LanceDB chunks beyond a valid BM25 set are deleted without destroying
          the document; empty BM25 sets or missing LanceDB chunks remove the record.
        """
        extra_chunks_removed = 0
        with self._write_lock:
            active_staged_ids = self._active_journal_staged_ids_locked()
            doc_ids = {
                int(row[0])
                for row in self.conn.execute("SELECT id FROM doc_info").fetchall()
            }
            bm25_chunk_ids: dict[int, set[int]] = {}
            for doc_id, chunk_id in self.conn.execute(
                "SELECT document_id, chunk_id FROM bm25_chunk_stats"
            ).fetchall():
                bm25_chunk_ids.setdefault(int(doc_id), set()).add(int(chunk_id))
            orphan_bm25_doc_ids = sorted(set(bm25_chunk_ids.keys()) - doc_ids)
            if orphan_bm25_doc_ids:
                with self._immediate_tx():
                    for orphan_id in orphan_bm25_doc_ids:
                        self.bm25_obj.remove_document(orphan_id, commit=False)
                        bm25_chunk_ids.pop(orphan_id, None)

            lance_ids_fn = getattr(self.semantic_obj, "document_chunk_ids", None)
            if callable(lance_ids_fn):
                lance_chunk_ids = lance_ids_fn()
                orphan_lance_ids = sorted(
                    (set(lance_chunk_ids.keys()) - doc_ids) - active_staged_ids
                )
                if orphan_lance_ids:
                    self.semantic_obj.remove_documents(orphan_lance_ids)

                incomplete_doc_ids: list[int] = []
                for doc_id in sorted(doc_ids):
                    bm25_ids = bm25_chunk_ids.get(doc_id, set())
                    lance_ids = lance_chunk_ids.get(doc_id, set())
                    if not bm25_ids or (bm25_ids - lance_ids):
                        incomplete_doc_ids.append(doc_id)
                    elif lance_ids - bm25_ids:
                        extra_ids = sorted(lance_ids - bm25_ids)
                        rm_doc_chunks = getattr(
                            self.semantic_obj, "remove_chunks_for_document", None
                        )
                        if callable(rm_doc_chunks):
                            rm_doc_chunks(doc_id, extra_ids)
                        else:
                            for cid in extra_ids:
                                self.semantic_obj.remove_chunk(cid)
                        extra_chunks_removed += len(extra_ids)
            else:
                # Fallback for simplified mock semantic objects in tests.
                lance_counts = self.semantic_obj.document_chunk_counts()
                orphan_lance_ids = sorted(
                    (set(lance_counts.keys()) - doc_ids) - active_staged_ids
                )
                if orphan_lance_ids:
                    self.semantic_obj.remove_documents(orphan_lance_ids)
                incomplete_doc_ids = sorted(
                    doc_id
                    for doc_id in doc_ids
                    if not bm25_chunk_ids.get(doc_id)
                    or lance_counts.get(doc_id, 0) != len(bm25_chunk_ids.get(doc_id, set()))
                )

            if incomplete_doc_ids:
                with self._immediate_tx():
                    for doc_id in incomplete_doc_ids:
                        self.bm25_obj.remove_document(doc_id, commit=False)
                    for start in range(0, len(incomplete_doc_ids), SQLITE_IN_BATCH_SIZE):
                        batch = incomplete_doc_ids[start : start + SQLITE_IN_BATCH_SIZE]
                        placeholders = ",".join("?" for _ in batch)
                        self.conn.execute(
                            f"DELETE FROM doc_info WHERE id IN ({placeholders})",
                            batch,
                        )
                self.semantic_obj.remove_documents(incomplete_doc_ids)

            self.refresh_id_highwater()

        return {
            "orphan_lancedb_docs_removed": len(orphan_lance_ids),
            "incomplete_docs_removed": len(incomplete_doc_ids),
            "extra_chunks_removed": extra_chunks_removed,
        }

    def optimize(self, cleanup_older_than: timedelta | None = None):
        """Compact LanceDB fragments when convenient (e.g., after batch reconciliation)."""
        with self._write_lock:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                res = self.semantic_obj.optimize(
                    cleanup_older_than=cleanup_older_than
                )
            self._writes_since_optimize = 0
            return res

    def maybe_optimize(
        self,
        *,
        force: bool = False,
        min_writes: int = LANCE_OPTIMIZE_EVERY_N_WRITES,
        cleanup_older_than: timedelta | None = None,
    ) -> bool:
        """Compact LanceDB after batch reconciliation or enough incremental writes.

        Uses a safe online retention window by default so concurrent searches
        are not invalidated while old versions are pruned.
        """
        threshold = max(1, int(min_writes))
        retention = (
            timedelta(seconds=LANCE_OPTIMIZE_RETENTION_SECONDS)
            if cleanup_older_than is None
            else cleanup_older_than
        )
        with self._write_lock:
            pending = self._writes_since_optimize
            if pending <= 0:
                return False
            if not force and pending < threshold:
                return False
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    self.semantic_obj.optimize(cleanup_older_than=retention)
            except Exception as exc:
                logger.warning(
                    "Automatic LanceDB optimize skipped after %d write(s): %s",
                    pending,
                    exc,
                )
                return False
            self._writes_since_optimize = 0
            logger.info(
                "LanceDB auto-optimized after %d write(s) (force=%s, retention=%s).",
                pending,
                force,
                retention,
            )
            return True
