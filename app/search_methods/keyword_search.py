from collections import Counter
import math
import sqlite3
import string
import unicodedata

from app.config import (
    BM25_B,
    BM25_K1,
    SEARCH_DB_PATH,
    STOP_WORDS_PATH,
)
from app.lib.load_data import load_stop_words as stop_words_function
from nltk.stem import PorterStemmer

DEFAULT_SEARCH_DB = SEARCH_DB_PATH
stop_words = stop_words_function(STOP_WORDS_PATH)
stemmer = PorterStemmer()
_ASCII_PUNCT_TABLE = str.maketrans("", "", string.punctuation)


CREATE_POSTINGS = """
    CREATE TABLE IF NOT EXISTS bm25_postings (
        term      TEXT    NOT NULL,
        chunk_id  INTEGER NOT NULL,
        frequency INTEGER NOT NULL,
        PRIMARY KEY (term, chunk_id)
    ) WITHOUT ROWID
"""

CREATE_CHUNK_STATS = """
    CREATE TABLE IF NOT EXISTS bm25_chunk_stats (
        chunk_id    INTEGER PRIMARY KEY,
        document_id INTEGER NOT NULL,
        length      INTEGER NOT NULL
    )
"""

CREATE_CHUNK_STATS_DOC_INDEX = """
    CREATE INDEX IF NOT EXISTS idx_bm25_chunk_stats_doc
    ON bm25_chunk_stats(document_id)
"""

CREATE_STATS = """
    CREATE TABLE IF NOT EXISTS bm25_stats (
        id           INTEGER PRIMARY KEY CHECK (id = 1),
        total_length INTEGER NOT NULL DEFAULT 0,
        chunk_count  INTEGER NOT NULL DEFAULT 0
    )
"""

CREATE_POSTINGS_CHUNK_INDEX = """
    CREATE INDEX IF NOT EXISTS idx_bm25_postings_chunk
    ON bm25_postings(chunk_id)
"""


class Bm25Search:
    """Chunk-level Okapi BM25 index stored in SQLite (no raw text stored)."""

    def __init__(self, conn: sqlite3.Connection | None = None):
        self._owns_conn = conn is None
        if conn is None:
            conn = sqlite3.connect(DEFAULT_SEARCH_DB)
        self.conn = conn
        self._create_tables()

    def _migrate_postings_without_rowid(self):
        """Migrate legacy rowid bm25_postings tables to clustered WITHOUT ROWID storage."""
        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'bm25_postings'"
        ).fetchone()
        if row is None or "WITHOUT ROWID" in row[0].upper():
            return

        self.conn.execute("DROP TABLE IF EXISTS bm25_postings_new")
        self.conn.execute("""
            CREATE TABLE bm25_postings_new (
                term      TEXT    NOT NULL,
                chunk_id  INTEGER NOT NULL,
                frequency INTEGER NOT NULL,
                PRIMARY KEY (term, chunk_id)
            ) WITHOUT ROWID
        """)
        self.conn.execute("""
            INSERT OR REPLACE INTO bm25_postings_new (term, chunk_id, frequency)
            SELECT term, chunk_id, frequency FROM bm25_postings
        """)
        self.conn.execute("DROP TABLE bm25_postings")
        self.conn.execute("ALTER TABLE bm25_postings_new RENAME TO bm25_postings")

    def _create_tables(self):
        self.conn.execute(CREATE_POSTINGS)
        self._migrate_postings_without_rowid()
        self.conn.execute("DROP INDEX IF EXISTS idx_bm25_postings_term")
        self.conn.execute(CREATE_POSTINGS_CHUNK_INDEX)

        self.conn.execute(CREATE_CHUNK_STATS)

        # Migrate pre-existing bm25_chunk_stats tables that lacked document_id.
        cols = {
            row[1]
            for row in self.conn.execute("PRAGMA table_info(bm25_chunk_stats)").fetchall()
        }
        if "document_id" not in cols:
            self.conn.execute(
                "ALTER TABLE bm25_chunk_stats ADD COLUMN document_id INTEGER NOT NULL DEFAULT 0"
            )

        self.conn.execute(CREATE_CHUNK_STATS_DOC_INDEX)
        self.conn.execute(CREATE_STATS)

        self.conn.execute("""
            INSERT OR IGNORE INTO bm25_stats (id, total_length, chunk_count)
            VALUES (1, 0, 0)
        """)
        self.conn.commit()

    def clear(self):
        """Remove all BM25 entries and reset global stats."""
        self.conn.execute("DELETE FROM bm25_postings")
        self.conn.execute("DELETE FROM bm25_chunk_stats")
        self.conn.execute("UPDATE bm25_stats SET total_length = 0, chunk_count = 0 WHERE id = 1")
        self.conn.commit()

    def close(self):
        if self._owns_conn and self.conn is not None:
            self.conn.close()
            self.conn = None

    # ---------------------------------------------------
    # Adding a chunk to the index
    # ---------------------------------------------------

    def add_document(self, chunk_id: int, document_id: int, text: str, commit: bool = True):
        """Tokenise text and insert BM25 entries for a chunk without storing raw text."""
        existing = self.conn.execute(
            "SELECT 1 FROM bm25_chunk_stats WHERE chunk_id = ?",
            (chunk_id,),
        ).fetchone()
        if existing is not None:
            self.remove_chunk(chunk_id, commit=False)

        tokens = sentence_preprocessing(text)
        length = len(tokens)
        cnt = Counter(tokens)

        self.conn.executemany("""
            INSERT OR REPLACE INTO bm25_postings (term, chunk_id, frequency)
            VALUES (?, ?, ?)
        """, [(term, chunk_id, freq) for term, freq in cnt.items()])

        self.conn.execute("""
            INSERT OR REPLACE INTO bm25_chunk_stats (chunk_id, document_id, length)
            VALUES (?, ?, ?)
        """, (chunk_id, document_id, length))

        self.conn.execute("""
            UPDATE bm25_stats
            SET total_length = total_length + ?,
                chunk_count  = chunk_count  + 1
            WHERE id = 1
        """, (length,))

        if commit:
            self.conn.commit()

    # ---------------------------------------------------
    # Removing chunks / documents from the index
    # ---------------------------------------------------

    def remove_chunk(self, chunk_id: int, commit: bool = True):
        """Remove all BM25 entries for a single chunk."""
        row = self.conn.execute(
            "SELECT length FROM bm25_chunk_stats WHERE chunk_id = ?",
            (chunk_id,),
        ).fetchone()

        if row is None:
            return

        length = row[0]

        self.conn.execute(
            "DELETE FROM bm25_postings WHERE chunk_id = ?",
            (chunk_id,),
        )
        self.conn.execute(
            "DELETE FROM bm25_chunk_stats WHERE chunk_id = ?",
            (chunk_id,),
        )
        self.conn.execute("""
            UPDATE bm25_stats
            SET total_length = total_length - ?,
                chunk_count  = chunk_count  - 1
            WHERE id = 1
        """, (length,))

        if commit:
            self.conn.commit()

    def remove_document(self, document_id: int, commit: bool = True):
        """Remove all BM25 entries belonging to a document."""
        rows = self.conn.execute(
            "SELECT chunk_id, length FROM bm25_chunk_stats WHERE document_id = ?",
            (document_id,),
        ).fetchall()

        if not rows:
            return

        total_removed_length = sum(row[1] for row in rows)
        removed_count = len(rows)

        self.conn.execute(
            """
            DELETE FROM bm25_postings
            WHERE chunk_id IN (
                SELECT chunk_id FROM bm25_chunk_stats WHERE document_id = ?
            )
            """,
            (document_id,),
        )
        self.conn.execute(
            "DELETE FROM bm25_chunk_stats WHERE document_id = ?",
            (document_id,),
        )
        self.conn.execute(
            """
            UPDATE bm25_stats
            SET total_length = total_length - ?,
                chunk_count  = chunk_count  - ?
            WHERE id = 1
            """,
            (total_removed_length, removed_count),
        )

        if commit:
            self.conn.commit()

    # ---------------------------------------------------
    # Search
    # ---------------------------------------------------

    def bm25_search(self, query: str, limit: int) -> list[tuple[int, float]]:
        """Return top-limit (chunk_id, score) pairs for a query."""
        if limit <= 0:
            return []

        tokens = sentence_preprocessing(query)
        if not tokens:
            return []

        row = self.conn.execute(
            "SELECT total_length, chunk_count FROM bm25_stats WHERE id = 1"
        ).fetchone()

        if row is None or row[1] == 0 or row[0] == 0:
            return []

        total_length, chunk_count = row
        avg_length = total_length / chunk_count

        scores: dict[int, float] = {}

        for term in tokens:
            rows = self.conn.execute("""
                SELECT p.chunk_id, p.frequency, s.length
                FROM bm25_postings    AS p
                JOIN bm25_chunk_stats AS s ON p.chunk_id = s.chunk_id
                WHERE p.term = ?
            """, (term,)).fetchall()

            if not rows:
                continue

            df = len(rows)
            idf = math.log((chunk_count - df + 0.5) / (df + 0.5) + 1)

            for chunk_id, freq, chunk_len in rows:
                length_norm = 1 - BM25_B + BM25_B * (chunk_len / avg_length)
                tf_score = (freq * (BM25_K1 + 1)) / (freq + BM25_K1 * length_norm)
                score = idf * tf_score

                scores[chunk_id] = scores.get(chunk_id, 0.0) + score

        return sorted(
            scores.items(),
            key=lambda item: item[1],
            reverse=True,
        )[:limit]


def sentence_preprocessing(chunk_text: str) -> list[str]:
    chunk_text = chunk_text.lower()
    chunk_text = punctuation_removal(chunk_text)
    chunk_text = chunk_text.split()
    chunk_text = stop_word_removal(chunk_text)
    return [stemmer.stem(word) for word in chunk_text]


def punctuation_removal(chunk_text: str) -> str:
    chunk_text = chunk_text.translate(_ASCII_PUNCT_TABLE)
    if chunk_text.isascii():
        return chunk_text
    # Strip Unicode punctuation (P), symbols like box-drawing/arrows/emoji (S),
    # and control/private-use glyphs like PDF bullets (C) while keeping letters & digits.
    return "".join(
        ch for ch in chunk_text
        if unicodedata.category(ch)[0] not in ("P", "S", "C")
    )


stop_words = {punctuation_removal(word) for word in stop_words}


def stop_word_removal(chunk_text: list[str]) -> list[str]:
    return [token for token in chunk_text if token not in stop_words]
