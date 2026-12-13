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
            "SELECT COALESCE(MAX(chunk_id), 0) + 1 FROM bm25_chunk_stats"
        ).fetchone()
        return int(row[0]) if row else 1

    def create_req_tables(self):
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS doc_info (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id       INTEGER UNIQUE,
                title         TEXT,
                path          TEXT UNIQUE,
                extension     TEXT,
                size          INTEGER,
                modified_time REAL
            )
        """)

        # Safely migrate older search.db files missing file_id or modified_time.
        cols = {
            row[1]
            for row in self.conn.execute("PRAGMA table_info(doc_info)").fetchall()
        }
        if "file_id" not in cols:
            self.conn.execute("ALTER TABLE doc_info ADD COLUMN file_id INTEGER")
        if "modified_time" not in cols:
            self.conn.execute("ALTER TABLE doc_info ADD COLUMN modified_time REAL")

        self.conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_doc_info_file_id
            ON doc_info(file_id)
        """)
        self.conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_doc_info_path
            ON doc_info(path)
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

    def clear_index(self):
        """Reset all indexed documents, BM25 tables, LanceDB vectors, and legacy tables."""
        self.conn.execute("DROP TABLE IF EXISTS doc_chunk_data")
        self.conn.execute("DROP TABLE IF EXISTS chunk_embeddings")
        self.conn.execute("DELETE FROM doc_info")
        self.conn.commit()

        self.bm25_obj.clear()
        self.semantic_obj.clear()
        self.batch.clear()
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
        file_id: int | None = None,
    ) -> int:
        cursor = self.conn.execute(
            """
            INSERT INTO doc_info (file_id, title, path, extension, size, modified_time)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (file_id, file, file_path, ext, size, modified_time),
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
                self.conn.commit()
