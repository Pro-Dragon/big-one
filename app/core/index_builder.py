from datetime import timedelta
import os
from pathlib import Path
import re
import sqlite3
import warnings

from nltk.tokenize import sent_tokenize

from app.Extractor.extraction import extraction
from app.chunking.sentence_chunking import chunking
from app.config import (
    CHUNK_OVERLAP,
    CHUNK_SIZE,
    EXCLUDED_DIRS,
    INDEX_ROOT_DIR,
    PIPELINE_BATCH,
    SEARCH_DB_PATH,
    SUPPORTED_EXTENSIONS,
)
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch


def normalize_volume_id(value: int | str | None) -> str | None:
    """Normalize a volume identifier into an opaque lowercase string (TEXT-safe)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return f"{value:016x}" if value > 0 else None
    raw = str(value).strip().lower()
    if not raw:
        return None
    if raw.startswith("0x"):
        raw = raw[2:]
    return raw


def normalize_file_id(value: int | str | None) -> str | None:
    """Normalize a filesystem file ID into an opaque lowercase string."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return f"{value:016x}" if value > 0 else None
    raw = str(value).strip().lower()
    if not raw:
        return None
    if raw.startswith("0x"):
        raw = raw[2:]
    return raw

CHUNKSIZE = CHUNK_SIZE
OVERLAP = CHUNK_OVERLAP
DEFAULT_SEARCH_DB = SEARCH_DB_PATH


class IndexBuild:
    """Builds and maintains document metadata, BM25 stats, and LanceDB embeddings."""

    def __init__(
        self,
        bm25_obj: Bm25Search,
        semantic_obj: SemanticSearch,
        conn: sqlite3.Connection | None = None,
        root_folder: str | Path | None = None,
    ):
        self._owns_conn = conn is None
        if conn is None:
            conn = sqlite3.connect(DEFAULT_SEARCH_DB)
        self.conn = conn
        self.folder = Path(root_folder) if root_folder is not None else INDEX_ROOT_DIR

        # Ensure BM25 shares the exact same SQLite connection as doc_info.
        if bm25_obj.conn is not self.conn:
            if getattr(bm25_obj, "_owns_conn", False) and bm25_obj.conn is not None:
                bm25_obj.conn.close()
                bm25_obj._owns_conn = False
            bm25_obj.conn = self.conn
            bm25_obj._create_tables()

        self.bm25_obj = bm25_obj
        self.semantic_obj = semantic_obj

        self.create_req_tables()
        self.chunk_id = self._next_chunk_id()
        self.batch: list[tuple[int, int, str]] = []

    def _next_chunk_id(self) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(chunk_id), 0) FROM bm25_chunk_stats"
        ).fetchone()
        max_id = int(row[0]) if row else 0
        hwm_tbl = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'index_id_highwater'"
        ).fetchone()
        if hwm_tbl is not None:
            hwm_row = self.conn.execute(
                "SELECT value FROM index_id_highwater WHERE name = 'next_chunk_id_hwm'"
            ).fetchone()
            if hwm_row is not None and hwm_row[0] is not None:
                max_id = max(max_id, int(hwm_row[0]) - 1)
        max_lance_fn = getattr(self.semantic_obj, "max_chunk_id", None)
        if callable(max_lance_fn):
            max_id = max(max_id, int(max_lance_fn() or 0))
        return max_id + 1

    def create_req_tables(self):
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS doc_info (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                volume_id       TEXT,
                file_id         TEXT,
                title           TEXT,
                path            TEXT NOT NULL,
                extension       TEXT,
                size            INTEGER,
                modified_time   REAL,
                first_chunk_id  INTEGER,
                root_generation INTEGER NOT NULL DEFAULT 0,
                search_generation INTEGER NOT NULL DEFAULT 0
            )
        """)

        self._migrate_doc_info_schema()

        self.conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_doc_info_path_gen
            ON doc_info(path, root_generation)
        """)
        self.conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_doc_info_vol_file_gen
            ON doc_info(volume_id, file_id, root_generation)
        """)
        self.conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_doc_info_search_gen
            ON doc_info(search_generation)
        """)

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS recovery_cleanup_docs (
                document_id INTEGER PRIMARY KEY
            )
        """)

        self.conn.execute("""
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
        """)
        self.conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_operation_journal_active
            ON operation_journal(phase)
            WHERE phase NOT IN ('DONE', 'ROLLED_BACK')
        """)
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS index_id_highwater (
                name  TEXT PRIMARY KEY,
                value INTEGER NOT NULL
            )
        """)

        # Tracks the last USN the app has fully processed.
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS app_checkpoint (
                id       INTEGER PRIMARY KEY CHECK (id = 1),
                last_usn INTEGER NOT NULL DEFAULT 0
            )
        """)
        self.conn.execute("""
            INSERT OR IGNORE INTO app_checkpoint (id, last_usn)
            VALUES (1, 0)
        """)

        self.conn.commit()

    def _migrate_doc_info_schema(self) -> None:
        """Rebuild legacy ``doc_info`` in place to scope uniqueness per (volume, file, gen)."""
        table_info = self.conn.execute("PRAGMA table_info(doc_info)").fetchall()
        cols = {row[1]: str(row[2] or "").upper() for row in table_info}
        index_names = {
            row[0]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'doc_info'"
            ).fetchall()
        }

        needs_rebuild = (
            "volume_id" not in cols
            or "file_id" not in cols
            or "modified_time" not in cols
            or "first_chunk_id" not in cols
            or "root_generation" not in cols
            or cols.get("file_id") != "TEXT"
            or cols.get("volume_id") != "TEXT"
            or "idx_doc_info_file_id" in index_names
            or "idx_doc_info_path" in index_names
            or any(name.startswith("sqlite_autoindex_doc_info") for name in index_names)
        )
        if not needs_rebuild:
            if "search_generation" not in cols:
                with self.conn:
                    self.conn.execute(
                        "ALTER TABLE doc_info ADD COLUMN search_generation INTEGER NOT NULL DEFAULT 0"
                    )
                    self.conn.execute(
                        "UPDATE doc_info SET search_generation = root_generation"
                    )
            return

        has_vol = "volume_id" in cols
        has_fid = "file_id" in cols
        has_mod = "modified_time" in cols
        has_first_chunk = "first_chunk_id" in cols
        has_gen = "root_generation" in cols
        has_search_gen = "search_generation" in cols

        select_parts = [
            "id",
            "volume_id" if has_vol else "NULL",
            "file_id" if has_fid else "NULL",
            "title",
            "path",
            "extension",
            "size",
            "modified_time" if has_mod else "NULL",
            "first_chunk_id" if has_first_chunk else "NULL",
            "root_generation" if has_gen else "0",
            "search_generation" if has_search_gen else ("root_generation" if has_gen else "0"),
        ]
        existing_rows = self.conn.execute(
            f"SELECT {', '.join(select_parts)} FROM doc_info ORDER BY id"
        ).fetchall()

        migrated_rows = [
            (
                int(r[0]),
                normalize_volume_id(r[1]),
                normalize_file_id(r[2]),
                r[3],
                r[4],
                r[5],
                r[6],
                r[7],
                r[8],
                int(r[9]) if r[9] is not None else 0,
                int(r[10]) if r[10] is not None else (int(r[9]) if r[9] is not None else 0),
            )
            for r in existing_rows
        ]

        with self.conn:
            self.conn.execute("DROP TABLE IF EXISTS doc_info_migrated")
            self.conn.execute("""
                CREATE TABLE doc_info_migrated (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    volume_id         TEXT,
                    file_id           TEXT,
                    title             TEXT,
                    path              TEXT NOT NULL,
                    extension         TEXT,
                    size              INTEGER,
                    modified_time     REAL,
                    first_chunk_id    INTEGER,
                    root_generation   INTEGER NOT NULL DEFAULT 0,
                    search_generation INTEGER NOT NULL DEFAULT 0
                )
            """)
            if migrated_rows:
                self.conn.executemany(
                    """
                    INSERT INTO doc_info_migrated (
                        id, volume_id, file_id, title, path, extension,
                        size, modified_time, first_chunk_id, root_generation,
                        search_generation
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    migrated_rows,
                )
            self.conn.execute("DROP INDEX IF EXISTS idx_doc_info_file_id")
            self.conn.execute("DROP INDEX IF EXISTS idx_doc_info_path")
            self.conn.execute("DROP TABLE doc_info")
            self.conn.execute("ALTER TABLE doc_info_migrated RENAME TO doc_info")

            max_id_row = self.conn.execute("SELECT COALESCE(MAX(id), 0) FROM doc_info").fetchone()
            max_id = int(max_id_row[0]) if max_id_row else 0
            if max_id > 0:
                seq_exists = self.conn.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name = 'doc_info'"
                ).fetchone()
                if seq_exists is None:
                    self.conn.execute(
                        "INSERT INTO sqlite_sequence (name, seq) VALUES ('doc_info', ?)",
                        (max_id,),
                    )
                elif int(seq_exists[0] or 0) < max_id:
                    self.conn.execute(
                        "UPDATE sqlite_sequence SET seq = ? WHERE name = 'doc_info'",
                        (max_id,),
                    )

    def clear_index(self):
        """Reset all indexed documents, BM25 tables, LanceDB vectors, and legacy tables."""
        # Clear LanceDB first so a vector-store failure never wipes SQLite HWMs
        # while leaving orphaned vectors behind.
        self.semantic_obj.clear()
        self.batch.clear()

        self.conn.execute("DROP TABLE IF EXISTS doc_chunk_data")
        self.conn.execute("DROP TABLE IF EXISTS chunk_embeddings")
        self.conn.execute("DELETE FROM doc_info")
        self.conn.execute("DELETE FROM operation_journal")
        self.conn.execute("DELETE FROM index_id_highwater")
        self.conn.commit()

        self.bm25_obj.clear()
        self.chunk_id = 1

    def close(self):
        if self._owns_conn and self.conn is not None:
            self.conn.close()
            self.conn = None

    def build_files(self, rebuild: bool = False):
        if rebuild:
            self.clear_index()

        for root, dirs, files in os.walk(self.folder):
            dirs[:] = [
                d for d in dirs
                if not d.startswith(".") and d.casefold() not in EXCLUDED_DIRS
            ]

            for file in files:
                file_path = os.path.join(root, file)
                ext = os.path.splitext(file_path)[1].lower()
                if ext not in SUPPORTED_EXTENSIONS:
                    continue

                # Skip already-indexed paths when resuming an existing build.
                already_indexed = self.conn.execute(
                    "SELECT 1 FROM doc_info WHERE path = ?",
                    (file_path,),
                ).fetchone()
                if already_indexed is not None:
                    continue

                try:
                    print(f"Current path : {file_path} File name : {file}")

                    text = extraction(file_path)
                    if text is None or not text.strip():
                        continue

                    size = os.path.getsize(file_path)
                    modified_time = os.path.getmtime(file_path)
                    stem_tokens = re.findall(r"[A-Za-z0-9]+", os.path.splitext(file)[0])
                    if stem_tokens:
                        text = f"{' '.join(stem_tokens)}. {text}"

                    sentences = sent_tokenize(text)
                    chunks = chunking(sentences, CHUNKSIZE, OVERLAP)
                    if not chunks:
                        continue

                except Exception as exc:
                    print(f"Skipping file: {file_path}")
                    print(f"   Reason: {type(exc).__name__}: {exc}")
                    continue

                document_id = self.build_doc_info(
                    file, file_path, ext, size, modified_time
                )
                self.build_doc_chunks_data(chunks, document_id)
                # Commit per document (never mid-document) so crashes cannot
                # leave a half-indexed file permanently skipped on resume.
                if self.batch:
                    self.semantic_obj.add_batch(self.batch)
                    self.batch.clear()
                self.semantic_obj.flush_batch()
                self.conn.commit()

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            self.semantic_obj.optimize(cleanup_older_than=timedelta(seconds=0))

    def build_doc_info(
        self,
        file: str,
        file_path: str,
        ext: str,
        size: int,
        modified_time: float,
        file_id: str | int | None = None,
        volume_id: str | int | None = None,
        root_generation: int = 0,
        search_generation: int | None = None,
    ) -> int:
        target_search_gen = int(root_generation) if search_generation is None else int(search_generation)
        cursor = self.conn.execute(
            """
            INSERT INTO doc_info (
                volume_id, file_id, title, path, extension, size, modified_time,
                root_generation, search_generation
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                normalize_volume_id(volume_id),
                normalize_file_id(file_id),
                file,
                file_path,
                ext,
                size,
                modified_time,
                int(root_generation),
                target_search_gen,
            ),
        )
        return int(cursor.lastrowid)

    def build_doc_chunks_data(self, chunks: list[str], document_id: int):
        for chunk in chunks:
            self.bm25_obj.add_document(self.chunk_id, document_id, chunk, commit=False)
            self.batch.append((self.chunk_id, document_id, chunk))
            self.chunk_id += 1

            if len(self.batch) >= PIPELINE_BATCH:
                self.semantic_obj.add_batch(self.batch)
                self.semantic_obj.flush_batch()
                self.batch.clear()
