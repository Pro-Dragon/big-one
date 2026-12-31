from collections import Counter
import math
from pathlib import Path
import re
import sqlite3
import string
import unicodedata

from app.config import (
    BM25_B,
    BM25_FUZZY_ENABLED,
    BM25_FUZZY_MAX_EXPANSIONS,
    BM25_FUZZY_TERM_WEIGHT,
    BM25_K1,
    SEARCH_DB_PATH,
    STOP_WORDS_PATH,
)
from app.core.search_policy import (
    assert_search_available,
    resolve_doc_generation_column,
    resolve_search_eligibility,
)
from app.lib.load_data import load_stop_words as stop_words_function
from nltk.stem import PorterStemmer

_UNSET_GENERATION = object()

DEFAULT_SEARCH_DB = SEARCH_DB_PATH
stop_words = stop_words_function(STOP_WORDS_PATH)
stemmer = PorterStemmer()
_ASCII_PUNCT_TABLE = str.maketrans({ch: " " for ch in string.punctuation})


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

    def __init__(
        self,
        conn: sqlite3.Connection | None = None,
        *,
        read_only: bool = False,
    ):
        self._owns_conn = conn is None
        self._read_only = bool(read_only)
        if conn is None:
            if self._read_only:
                conn = sqlite3.connect(
                    f"{Path(DEFAULT_SEARCH_DB).resolve(strict=False).as_uri()}?mode=ro",
                    uri=True,
                    timeout=5.0,
                )
                conn.execute("PRAGMA query_only=ON")
            else:
                conn = sqlite3.connect(DEFAULT_SEARCH_DB)
        self.conn = conn
        if not self._read_only:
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

    @staticmethod
    def _damerau_levenshtein_bounded(a: str, b: str, max_dist: int) -> int:
        """Optimal string alignment distance with early exit when > max_dist."""
        la, lb = len(a), len(b)
        if abs(la - lb) > max_dist:
            return max_dist + 1
        prev2: list[int] = []
        prev = list(range(lb + 1))
        for i in range(1, la + 1):
            curr = [i] + [0] * lb
            row_min = curr[0]
            ca = a[i - 1]
            for j in range(1, lb + 1):
                cb = b[j - 1]
                cost = 0 if ca == cb else 1
                val = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
                if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                    val = min(val, prev2[j - 2] + 1)
                curr[j] = val
                if val < row_min:
                    row_min = val
            if row_min > max_dist:
                return max_dist + 1
            prev2 = prev
            prev = curr
        return prev[lb]

    def _fuzzy_expand_term(
        self,
        term: str,
        *,
        target_search_gen: int | None = None,
        gen_col: str = "search_generation",
    ) -> list[str]:
        """Find up to N close stemmed terms using the clustered PK prefix range."""
        if len(term) < 4 or not term[0].isalpha():
            return []
        prefix = term[:2] if len(term) >= 5 else term[:1]
        # Next ASCII prefix for half-open index range scan: [prefix, upper).
        upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        max_dist = 1 if len(term) <= 6 else 2
        min_len = max(1, len(term) - max_dist)
        max_len = len(term) + max_dist
        if target_search_gen is not None:
            rows = self.conn.execute(
                f"""
                SELECT DISTINCT p.term
                FROM bm25_postings AS p
                JOIN bm25_chunk_stats AS s ON p.chunk_id = s.chunk_id
                JOIN doc_info AS di ON s.document_id = di.id
                WHERE p.term >= ? AND p.term < ?
                  AND LENGTH(p.term) BETWEEN ? AND ?
                  AND di.{gen_col} = ?
                LIMIT 5000
                """,
                (prefix, upper, min_len, max_len, int(target_search_gen)),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT DISTINCT term FROM bm25_postings
                WHERE term >= ? AND term < ?
                  AND LENGTH(term) BETWEEN ? AND ?
                LIMIT 5000
                """,
                (prefix, upper, min_len, max_len),
            ).fetchall()
        matches: list[tuple[int, int, str]] = []
        for (cand,) in rows:
            if not cand or cand == term:
                continue
            if abs(len(cand) - len(term)) > max_dist:
                continue
            dist = self._damerau_levenshtein_bounded(term, cand, max_dist)
            if dist <= max_dist:
                matches.append((dist, abs(len(cand) - len(term)), cand))
        matches.sort()
        return [cand for _d, _ld, cand in matches[:BM25_FUZZY_MAX_EXPANSIONS]]

    def fuzzy_rewrite_query(
        self,
        query: str,
        *,
        searchable_generation: int | None | object = _UNSET_GENERATION,
    ) -> str:
        """Replace zero-df query tokens (len >= 4) with their closest ASCII fuzzy term.

        Returns the original ``query`` unchanged when every token already exists
        in the index (or no close ASCII match is found), so normal exact queries
        incur no extra embedding call.
        """
        raw_words = re.findall(r"[A-Za-z0-9]+", str(query))
        if not raw_words or self.conn is None:
            return query

        target_search_gen: int | None
        if searchable_generation is _UNSET_GENERATION:
            eligibility = resolve_search_eligibility(self.conn)
            target_search_gen = (
                eligibility.searchable_generation if eligibility.enforced else None
            )
        else:
            target_search_gen = searchable_generation  # type: ignore[assignment]

        gen_col = (
            resolve_doc_generation_column(self.conn)
            if target_search_gen is not None
            else "search_generation"
        )
        if target_search_gen is not None:
            doc_info_row = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'doc_info'"
            ).fetchone()
            if doc_info_row is None:
                return query

        changed = False
        rewritten: list[str] = []
        for word in raw_words:
            stems = sentence_preprocessing(word)
            if not stems:
                rewritten.append(word)
                continue
            stem = stems[0]
            if target_search_gen is not None:
                exists = self.conn.execute(
                    f"""
                    SELECT 1
                    FROM bm25_postings AS p
                    JOIN bm25_chunk_stats AS s ON p.chunk_id = s.chunk_id
                    JOIN doc_info AS di ON s.document_id = di.id
                    WHERE p.term = ? AND di.{gen_col} = ?
                    LIMIT 1
                    """,
                    (stem, int(target_search_gen)),
                ).fetchone()
            else:
                exists = self.conn.execute(
                    "SELECT 1 FROM bm25_postings WHERE term = ? LIMIT 1",
                    (stem,),
                ).fetchone()
            if exists is None and len(stem) >= 4:
                alts = [
                    cand
                    for cand in self._fuzzy_expand_term(
                        stem,
                        target_search_gen=target_search_gen,
                        gen_col=gen_col,
                    )
                    if cand.isascii()
                ]
                if alts:
                    rewritten.append(alts[0])
                    changed = True
                    continue
            rewritten.append(word)
        return " ".join(rewritten) if changed else query

    def bm25_search_with_coverage(
        self,
        query: str,
        limit: int,
        *,
        searchable_generation: int | None | object = _UNSET_GENERATION,
        enable_fuzzy: bool = BM25_FUZZY_ENABLED,
    ) -> tuple[list[tuple[int, float]], dict[int, int], int]:
        """Return ``(top_chunk_scores, chunk_distinct_term_hits, unique_query_term_count)``."""
        if limit <= 0:
            return [], {}, 0

        tokens = sentence_preprocessing(query)
        if not tokens:
            return [], {}, 0
        unique_query_terms = len(set(tokens))

        target_search_gen: int | None
        if searchable_generation is _UNSET_GENERATION:
            eligibility = assert_search_available(self.conn)
            target_search_gen = (
                eligibility.searchable_generation if eligibility.enforced else None
            )
        else:
            target_search_gen = searchable_generation  # type: ignore[assignment]

        gen_col = (
            resolve_doc_generation_column(self.conn)
            if target_search_gen is not None
            else "search_generation"
        )
        if target_search_gen is not None:
            doc_info_row = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'doc_info'"
            ).fetchone()
            if doc_info_row is None:
                return [], {}, unique_query_terms
            row = self.conn.execute(
                f"""
                SELECT COALESCE(SUM(s.length), 0), COUNT(*)
                FROM bm25_chunk_stats AS s
                JOIN doc_info AS di ON s.document_id = di.id
                WHERE di.{gen_col} = ?
                """,
                (int(target_search_gen),),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT total_length, chunk_count FROM bm25_stats WHERE id = 1"
            ).fetchone()

        if row is None or row[1] <= 0 or row[0] <= 0:
            return [], {}, unique_query_terms

        total_length, chunk_count = row
        avg_length = total_length / chunk_count

        scores: dict[int, float] = {}
        chunk_terms: dict[int, set[str]] = {}

        def _fetch_postings(t: str):
            if target_search_gen is not None:
                return self.conn.execute(
                    f"""
                    SELECT p.chunk_id, p.frequency, s.length
                    FROM bm25_postings    AS p
                    JOIN bm25_chunk_stats AS s  ON p.chunk_id = s.chunk_id
                    JOIN doc_info         AS di ON s.document_id = di.id
                    WHERE p.term = ? AND di.{gen_col} = ?
                    """,
                    (t, int(target_search_gen)),
                ).fetchall()
            return self.conn.execute(
                """
                SELECT p.chunk_id, p.frequency, s.length
                FROM bm25_postings    AS p
                JOIN bm25_chunk_stats AS s ON p.chunk_id = s.chunk_id
                WHERE p.term = ?
                """,
                (t,),
            ).fetchall()

        def _score_rows(rows, weight: float) -> dict[int, float]:
            df = len(rows)
            idf = math.log((chunk_count - df + 0.5) / (df + 0.5) + 1)
            out: dict[int, float] = {}
            for chunk_id, freq, chunk_len in rows:
                length_norm = 1 - BM25_B + BM25_B * (chunk_len / avg_length)
                tf_score = (freq * (BM25_K1 + 1)) / (freq + BM25_K1 * length_norm)
                out[chunk_id] = weight * idf * tf_score
            return out

        def _accumulate(rows, weight: float, query_term_label: str) -> None:
            for chunk_id, delta in _score_rows(rows, weight).items():
                scores[chunk_id] = scores.get(chunk_id, 0.0) + delta
                chunk_terms.setdefault(chunk_id, set()).add(query_term_label)

        for term in dict.fromkeys(tokens):
            rows = _fetch_postings(term)
            if rows:
                _accumulate(rows, 1.0, term)
                continue
            if enable_fuzzy:
                # Cap fuzzy contribution per (chunk_id, query_term) to the best variant
                # so matching 3 expansions never outscores an exact term match.
                best_fuzzy: dict[int, float] = {}
                for alt in self._fuzzy_expand_term(
                    term,
                    target_search_gen=target_search_gen,
                    gen_col=gen_col,
                ):
                    alt_rows = _fetch_postings(alt)
                    if alt_rows:
                        for cid, delta in _score_rows(
                            alt_rows, BM25_FUZZY_TERM_WEIGHT
                        ).items():
                            if delta > best_fuzzy.get(cid, 0.0):
                                best_fuzzy[cid] = delta
                for cid, delta in best_fuzzy.items():
                    scores[cid] = scores.get(cid, 0.0) + delta
                    chunk_terms.setdefault(cid, set()).add(term)

        ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)[:limit]
        coverage = {cid: len(chunk_terms[cid]) for cid, _ in ranked}
        return ranked, coverage, unique_query_terms

    def bm25_search(
        self,
        query: str,
        limit: int,
        *,
        searchable_generation: int | None | object = _UNSET_GENERATION,
    ) -> list[tuple[int, float]]:
        """Return top-limit (chunk_id, score) pairs for a query."""
        ranked, _coverage, _qterms = self.bm25_search_with_coverage(
            query,
            limit,
            searchable_generation=searchable_generation,
            enable_fuzzy=False,
        )
        return ranked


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
    # Replace Unicode punctuation (P), symbols like box-drawing/arrows/emoji (S),
    # and control/private-use glyphs like PDF bullets (C) with spaces so tokens
    # never glue together across separators.
    return "".join(
        " " if unicodedata.category(ch)[0] in ("P", "S", "C") else ch
        for ch in chunk_text
    )


# Keep stop words un-collapsed: stripping apostrophes turns contractions like
# "she'll"/"i'd"/"we'll" into real content words ("shell"/"id"/"well").
stop_words = {word.strip().lower() for word in stop_words if word.strip()}


def stop_word_removal(chunk_text: list[str]) -> list[str]:
    return [token for token in chunk_text if token not in stop_words]
