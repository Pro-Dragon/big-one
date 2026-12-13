from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
import logging
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
import warnings

from nltk.tokenize import sent_tokenize
import numpy as np

from app.Extractor.extraction import extraction
from app.Extractor.extraction import extraction as _DEFAULT_EXTRACTION
from app.chunking.sentence_chunking import chunking
from app.config import (
    CHUNK_OVERLAP,
    CHUNK_SIZE,
    MONITOR_FILE_RETRY_ATTEMPTS,
    MONITOR_FILE_RETRY_DELAY_SECONDS,
    MONITOR_FILE_STABILITY_WAIT_SECONDS,
    SEARCH_DB_PATH,
    SUPPORTED_EXTENSIONS,
)
from app.core.index_builder import IndexBuild
from app.monitoring.path_validator import (
    PathValidator,
    get_connection_lock,
    release_connection_lock,
)
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch

logger = logging.getLogger(__name__)

_FILE_ATTRIBUTE_REPARSE_POINT = getattr(
    stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400
)
_WINDOWS_LOCK_ERRORS = {32, 33}  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION
_MTIME_EPSILON = 1e-6


class FileLockedError(PermissionError):
    """Raised when a file remains locked or unstable after configured retries."""


@dataclass(frozen=True)
class FileIdentity:
    """Filesystem metadata used for incremental change and rename detection."""

    file_id: int | None
    size: int
    modified_time: float


@dataclass(frozen=True)
class IndexedDocument:
    """Snapshot of a row in SQLite ``doc_info``."""

    id: int
    file_id: int | None
    title: str
    path: str
    extension: str
    size: int
    modified_time: float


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
            conn.execute("PRAGMA busy_timeout=5000")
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
        self._doc_locks_guard = threading.Lock()
        self._doc_locks: dict[str, threading.RLock] = {}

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
        if self.validator is not None and self.validator.is_within_root(normalized):
            return self.validator.canonicalize_existing_case(normalized)
        return normalized

    def _path_key(self, path: str | Path) -> str:
        return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))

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
        """Inspect file metadata and NTFS ``st_ino`` without following symlinks."""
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

        raw_ino = int(getattr(st, "st_ino", 0) or 0)
        file_id = raw_ino if 0 < raw_ino < (1 << 63) else None
        return FileIdentity(
            file_id=file_id,
            size=int(st.st_size),
            modified_time=float(st.st_mtime),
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
    def _row_to_doc(row: tuple) -> IndexedDocument:
        return IndexedDocument(
            id=int(row[0]),
            file_id=None if row[1] is None else int(row[1]),
            title=row[2],
            path=row[3],
            extension=row[4],
            size=int(row[5]) if row[5] is not None else 0,
            modified_time=float(row[6]) if row[6] is not None else 0.0,
        )

    def get_document_by_path(self, path: str | Path) -> IndexedDocument | None:
        norm = os.path.normpath(os.path.abspath(str(path)))
        with self._write_lock:
            row = self.conn.execute(
                """
                SELECT id, file_id, title, path, extension, size, modified_time
                FROM doc_info
                WHERE path = ?
                """,
                (norm,),
            ).fetchone()
            if row is None:
                row = self.conn.execute(
                    """
                    SELECT id, file_id, title, path, extension, size, modified_time
                    FROM doc_info
                    WHERE LOWER(path) = ?
                    """,
                    (norm.lower(),),
                ).fetchone()
        return self._row_to_doc(row) if row is not None else None

    def get_document_by_file_id(self, file_id: int) -> IndexedDocument | None:
        with self._write_lock:
            row = self.conn.execute(
                """
                SELECT id, file_id, title, path, extension, size, modified_time
                FROM doc_info
                WHERE file_id = ?
                """,
                (int(file_id),),
            ).fetchone()
        return self._row_to_doc(row) if row is not None else None

    def get_all_documents(self) -> list[IndexedDocument]:
        with self._write_lock:
            rows = self.conn.execute(
                """
                SELECT id, file_id, title, path, extension, size, modified_time
                FROM doc_info
                ORDER BY id
                """
            ).fetchall()
        return [self._row_to_doc(row) for row in rows]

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

    def _resolve_insert_file_id(
        self,
        file_id: int | None,
        target_path: str,
    ) -> int | None:
        """Ensure ``file_id`` does not collide with another live ``doc_info`` row."""
        if file_id is None:
            return None

        row = self.conn.execute(
            "SELECT id, path FROM doc_info WHERE file_id = ?",
            (file_id,),
        ).fetchone()
        if row is None:
            return file_id

        existing_id, existing_path = int(row[0]), row[1]
        if self._path_key(existing_path) == self._path_key(target_path):
            return file_id

        # If the previous owner vanished from disk, free file_id for the live file.
        if not os.path.exists(existing_path):
            self.conn.execute(
                "UPDATE doc_info SET file_id = NULL WHERE id = ?",
                (existing_id,),
            )
            return file_id

        # Otherwise both files exist on disk (e.g. NTFS hardlink); skip file_id on this copy.
        return None

    def backfill_file_id(self, document_id: int, file_id: int | None) -> bool:
        """Populate ``doc_info.file_id`` when missing without reindexing."""
        if file_id is None:
            return False
        with self._write_lock:
            row = self.conn.execute(
                "SELECT file_id, path FROM doc_info WHERE id = ?",
                (document_id,),
            ).fetchone()
            if row is None or row[0] is not None:
                return False
            resolved_id = self._resolve_insert_file_id(file_id, row[1])
            if resolved_id is None:
                return False
            with self.conn:
                self.conn.execute(
                    "UPDATE doc_info SET file_id = ? WHERE id = ?",
                    (resolved_id, document_id),
                )
            return True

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
            chunks: list[str] = []
            with open(path, "r", encoding="utf-8") as handle:
                while True:
                    piece = handle.read(16384)
                    if not piece:
                        break
                    chunks.append(piece)
                    combined = "".join(chunks)
                    if len(sent_tokenize(prefix + combined)) >= target_sentences:
                        return combined
            return "".join(chunks)

        if ext == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(str(path))
            if reader.is_encrypted:
                return ""
            pages: list[str] = []
            for page in reader.pages:
                pages.append((page.extract_text() or "") + "\n")
                combined = "".join(pages)
                if len(sent_tokenize(prefix + combined)) >= target_sentences:
                    return combined
            return "".join(pages)

        if ext == ".docx":
            from docx import Document

            doc = Document(str(path))
            paras: list[str] = []
            for paragraph in doc.paragraphs:
                paras.append(paragraph.text + "\n")
                combined = "".join(paras)
                if len(sent_tokenize(prefix + combined)) >= target_sentences:
                    return combined
            return "".join(paras)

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

    # ------------------------------------------------------------------
    # Core incremental operations
    # ------------------------------------------------------------------

    def index_file(
        self,
        raw_path: str | Path,
        *,
        force: bool = False,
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

            with self._write_lock:
                existing = self.get_document_by_path(path)
                if (
                    not force
                    and existing is not None
                    and self._metadata_matches(existing, identity)
                    and self._has_indexed_chunks(existing.id)
                ):
                    if existing.file_id is None and identity.file_id is not None:
                        resolved_id = self._resolve_insert_file_id(
                            identity.file_id, existing.path
                        )
                        if resolved_id is not None:
                            with self.conn:
                                self.conn.execute(
                                    "UPDATE doc_info SET file_id = ? WHERE id = ?",
                                    (resolved_id, existing.id),
                                )
                    return IndexOperationResult(
                        status="unchanged",
                        path=existing.path,
                        document_id=existing.id,
                    )

            # Prepare chunks and embeddings in memory BEFORE mutating persistent stores.
            chunks = self._extract_and_chunk(path)
            if not chunks:
                if existing is not None:
                    self._delete_by_id_locked(existing.id)
                return IndexOperationResult(
                    status="skipped_empty",
                    path=str(path),
                    reason="empty_content",
                )

            embeddings = np.atleast_2d(self.semantic_obj.generate_embedding(chunks))
            if len(embeddings) != len(chunks):
                raise RuntimeError(
                    f"Embedding count mismatch for {path}: {len(embeddings)} != {len(chunks)}"
                )

            with self._write_lock:
                existing = self.get_document_by_path(path)
                old_doc_id = existing.id if existing is not None else None

                new_doc_id = self._allocate_document_id()
                start_chunk_id = self._next_chunk_id
                chunk_ids = list(range(start_chunk_id, start_chunk_id + len(chunks)))
                self._next_chunk_id = start_chunk_id + len(chunks)

                # Step A: Write new vectors to LanceDB first.
                self.semantic_obj.add_embeddings(chunk_ids, new_doc_id, embeddings)

                # Step B: Atomically swap metadata + BM25 entries in SQLite.
                try:
                    with self.conn:
                        if old_doc_id is not None:
                            self.bm25_obj.remove_document(old_doc_id, commit=False)
                            self.conn.execute(
                                "DELETE FROM doc_info WHERE id = ?",
                                (old_doc_id,),
                            )

                        insert_file_id = self._resolve_insert_file_id(
                            identity.file_id, str(path)
                        )
                        self.conn.execute(
                            """
                            INSERT INTO doc_info (
                                id, file_id, title, path, extension, size, modified_time, first_chunk_id
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                new_doc_id,
                                insert_file_id,
                                path.name,
                                str(path),
                                ext,
                                identity.size,
                                identity.modified_time,
                                chunk_ids[0],
                            ),
                        )

                        for cid, chunk in zip(chunk_ids, chunks):
                            self.bm25_obj.add_document(
                                cid, new_doc_id, chunk, commit=False
                            )
                except Exception:
                    # Compensate LanceDB write if SQLite rolled back.
                    try:
                        self.semantic_obj.remove_document(new_doc_id)
                    except Exception:
                        logger.warning(
                            "Failed to clean up staged LanceDB vectors for doc_id=%s",
                            new_doc_id,
                            exc_info=True,
                        )
                    raise

                # Step C: Remove superseded vectors from LanceDB.
                if old_doc_id is not None:
                    try:
                        self.semantic_obj.remove_document(old_doc_id)
                    except Exception:
                        logger.warning(
                            "Failed to delete superseded LanceDB vectors for doc_id=%s; "
                            "repair_consistency() will clean them up.",
                            old_doc_id,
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

    def delete_file(
        self,
        raw_path: str | Path,
        *,
        only_if_missing: bool = False,
    ) -> IndexOperationResult:
        """Remove a document from SQLite (doc_info + BM25) and LanceDB."""
        norm = Path(os.path.normpath(os.path.abspath(str(raw_path))))
        with self._document_locks(norm):
            if only_if_missing and norm.exists():
                return IndexOperationResult(
                    status="skipped_exists",
                    path=str(norm),
                )
            with self._write_lock:
                existing = self.get_document_by_path(norm)
                if existing is None:
                    return IndexOperationResult(
                        status="not_found",
                        path=str(norm),
                    )
                with self.conn:
                    self.bm25_obj.remove_document(existing.id, commit=False)
                    self.conn.execute(
                        "DELETE FROM doc_info WHERE id = ?",
                        (existing.id,),
                    )
                try:
                    self.semantic_obj.remove_document(existing.id)
                except Exception:
                    logger.warning(
                        "Failed to delete LanceDB vectors for doc_id=%s; "
                        "repair_consistency() will clean them up.",
                        existing.id,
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
    ) -> IndexOperationResult | None:
        """Regenerate only chunk 0's BM25 + embedding when filename stem changes."""
        with self._write_lock:
            old_chunk_0 = self._get_first_chunk_id(old_doc.id)
        if old_chunk_0 is None:
            return None

        new_chunk_0 = self._extract_first_chunk(new_norm)
        if new_chunk_0 is None:
            return None

        new_vec_0 = np.atleast_2d(self.semantic_obj.generate_embedding([new_chunk_0]))
        if len(new_vec_0) != 1:
            raise RuntimeError(
                f"Expected 1 chunk embedding for first-chunk rename of {new_norm}"
            )

        with self._write_lock:
            new_chunk_0_id = self._next_chunk_id
            self._next_chunk_id += 1

            # Step A: Stage replacement first-chunk vector in LanceDB.
            self.semantic_obj.add_embeddings([new_chunk_0_id], old_doc.id, new_vec_0)

            stale_dest_id: int | None = None
            try:
                with self.conn:
                    dest_doc = self.get_document_by_path(new_norm)
                    if dest_doc is not None and dest_doc.id != old_doc.id:
                        self.bm25_obj.remove_document(dest_doc.id, commit=False)
                        self.conn.execute(
                            "DELETE FROM doc_info WHERE id = ?",
                            (dest_doc.id,),
                        )
                        stale_dest_id = dest_doc.id

                    self.bm25_obj.remove_chunk(old_chunk_0, commit=False)
                    self.bm25_obj.add_document(
                        new_chunk_0_id, old_doc.id, new_chunk_0, commit=False
                    )

                    resolved_file_id = (
                        self._resolve_insert_file_id(
                            identity.file_id, str(new_norm)
                        )
                        if identity.file_id is not None
                        else old_doc.file_id
                    )
                    self.conn.execute(
                        """
                        UPDATE doc_info
                        SET title = ?, path = ?, extension = ?, file_id = ?, first_chunk_id = ?
                        WHERE id = ?
                        """,
                        (
                            new_norm.name,
                            str(new_norm),
                            new_norm.suffix.lower(),
                            resolved_file_id,
                            new_chunk_0_id,
                            old_doc.id,
                        ),
                    )
            except Exception:
                try:
                    self.semantic_obj.remove_chunk(new_chunk_0_id)
                except Exception:
                    logger.warning(
                        "Failed to clean up staged chunk vector chunk_id=%s",
                        new_chunk_0_id,
                        exc_info=True,
                    )
                raise

            # Step C: Clean old chunk 0 vector and any overwritten dest document.
            try:
                self.semantic_obj.remove_chunk(old_chunk_0)
            except Exception:
                logger.warning(
                    "Failed to remove superseded first-chunk vector chunk_id=%s",
                    old_chunk_0,
                    exc_info=True,
                )
            if stale_dest_id is not None:
                try:
                    self.semantic_obj.remove_document(stale_dest_id)
                except Exception:
                    logger.warning(
                        "Failed to remove overwritten destination LanceDB doc_id=%s",
                        stale_dest_id,
                        exc_info=True,
                    )

        return IndexOperationResult(
            status="renamed",
            path=str(new_norm),
            document_id=old_doc.id,
        )

    def rename_or_move(
        self,
        old_raw_path: str | Path,
        new_raw_path: str | Path,
        *,
        is_dest_monitored: bool = True,
    ) -> IndexOperationResult:
        """Handle file renames and moves across or within selected folders.

        - Supported -> unsupported / outside boundary: removes document.
        - Supported -> different supported extension: full re-extraction & reindex.
        - Same filename stem & unchanged contents: metadata-only update (0 embeddings).
        - Changed filename stem & unchanged contents: updates only chunk 0 BM25 + embedding.
        - Modified contents: full replacement.
        """
        old_norm = Path(os.path.normpath(os.path.abspath(str(old_raw_path))))
        new_norm = self._normalize_path(new_raw_path)

        if not is_dest_monitored or new_norm.suffix.lower() not in SUPPORTED_EXTENSIONS:
            return self.delete_file(old_norm)

        with self._document_locks(old_norm, new_norm):
            with self._write_lock:
                old_doc = self.get_document_by_path(old_norm)

            if old_doc is not None:
                identity = self._wait_until_readable(new_norm)
                old_ext = (old_doc.extension or "").lower()
                new_ext = new_norm.suffix.lower()

                if old_ext == new_ext and self._metadata_matches(old_doc, identity):
                    old_stems = self._stem_tokens(Path(old_doc.path))
                    new_stems = self._stem_tokens(new_norm)

                    if old_stems == new_stems:
                        with self._write_lock:
                            dest_doc = self.get_document_by_path(new_norm)
                            stale_dest_id: int | None = None
                            with self.conn:
                                if dest_doc is not None and dest_doc.id != old_doc.id:
                                    self.bm25_obj.remove_document(
                                        dest_doc.id, commit=False
                                    )
                                    self.conn.execute(
                                        "DELETE FROM doc_info WHERE id = ?",
                                        (dest_doc.id,),
                                    )
                                    stale_dest_id = dest_doc.id

                                resolved_file_id = (
                                    self._resolve_insert_file_id(
                                        identity.file_id, str(new_norm)
                                    )
                                    if identity.file_id is not None
                                    else old_doc.file_id
                                )
                                self.conn.execute(
                                    """
                                    UPDATE doc_info
                                    SET title = ?, path = ?, extension = ?, file_id = ?
                                    WHERE id = ?
                                    """,
                                    (
                                        new_norm.name,
                                        str(new_norm),
                                        new_ext,
                                        resolved_file_id,
                                        old_doc.id,
                                    ),
                                )
                            if stale_dest_id is not None:
                                self.semantic_obj.remove_document(stale_dest_id)

                        return IndexOperationResult(
                            status="renamed",
                            path=str(new_norm),
                            document_id=old_doc.id,
                        )

                    if bool(old_stems) == bool(new_stems):
                        partial_result = self._update_first_chunk_on_rename(
                            old_doc, new_norm, identity
                        )
                        if partial_result is not None:
                            return partial_result

                # Extension changed, stem presence toggled, or contents modified -> full reindex.
                self.delete_file(old_norm)
                return self.index_file(new_norm, force=True)

            return self.index_file(new_norm)

    def delete_directory_prefix(
        self,
        dir_path: str | Path,
    ) -> list[IndexOperationResult]:
        """Remove all indexed documents strictly inside ``dir_path``."""
        dir_norm = Path(os.path.normpath(os.path.abspath(str(dir_path))))
        checker = (
            self.validator
            if self.validator is not None
            else PathValidator(root_dir=dir_norm.parent)
        )

        with self._write_lock:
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
            with self.conn:
                for doc_id in doc_ids:
                    self.bm25_obj.remove_document(doc_id, commit=False)
                placeholders = ",".join("?" for _ in doc_ids)
                self.conn.execute(
                    f"DELETE FROM doc_info WHERE id IN ({placeholders})",
                    doc_ids,
                )

            self.semantic_obj.remove_documents(doc_ids)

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
        """Remove orphan LanceDB rows and SQLite records with broken vector state."""
        with self._write_lock:
            doc_ids = {
                int(row[0])
                for row in self.conn.execute("SELECT id FROM doc_info").fetchall()
            }
            bm25_counts = {
                int(row[0]): int(row[1])
                for row in self.conn.execute(
                    """
                    SELECT document_id, COUNT(*)
                    FROM bm25_chunk_stats
                    GROUP BY document_id
                    """
                ).fetchall()
            }
            lance_counts = self.semantic_obj.document_chunk_counts()

            orphan_lance_ids = sorted(set(lance_counts.keys()) - doc_ids)
            if orphan_lance_ids:
                self.semantic_obj.remove_documents(orphan_lance_ids)

            incomplete_doc_ids = sorted(
                doc_id
                for doc_id in doc_ids
                if bm25_counts.get(doc_id, 0) == 0
                or lance_counts.get(doc_id, 0) != bm25_counts.get(doc_id, 0)
            )
            if incomplete_doc_ids:
                with self.conn:
                    for doc_id in incomplete_doc_ids:
                        self.bm25_obj.remove_document(doc_id, commit=False)
                    placeholders = ",".join("?" for _ in incomplete_doc_ids)
                    self.conn.execute(
                        f"DELETE FROM doc_info WHERE id IN ({placeholders})",
                        incomplete_doc_ids,
                    )
                self.semantic_obj.remove_documents(incomplete_doc_ids)

        return {
            "orphan_lancedb_docs_removed": len(orphan_lance_ids),
            "incomplete_docs_removed": len(incomplete_doc_ids),
        }

    def optimize(self, cleanup_older_than: timedelta | None = None):
        """Compact LanceDB fragments when convenient (e.g., after batch reconciliation)."""
        with self._write_lock:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                return self.semantic_obj.optimize(
                    cleanup_older_than=cleanup_older_than
                )
