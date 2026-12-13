import sqlite3

from app.config import (
    DEFAULT_SEARCH_LIMIT,
    RRF_CANDIDATE_MULTIPLIER,
    SEARCH_CANDIDATE_BUFFER,
)
from app.core.retrieval import retrive_docs
from app.monitoring.folder_store import match_failed_paths
from app.search_methods.hybrid_search import HybridSearch
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch


class SearchEngine:
    def __init__(self, bm25: Bm25Search, semantic: SemanticSearch, profiler):
        self.bm25_obj = bm25
        self.semantic_obj = semantic
        self.hybrid_obj = HybridSearch()
        self.profiler = profiler

    def search(self, query, LIMIT=DEFAULT_SEARCH_LIMIT):
        bm25_results = self.bm25_obj.bm25_search(query, LIMIT + SEARCH_CANDIDATE_BUFFER)
        self.profiler.checkpoint("after bm25")
        semantic_results = self.semantic_obj.semantic_search(query, LIMIT + SEARCH_CANDIDATE_BUFFER)
        self.profiler.checkpoint("after semantic")
        hybrid_results = self.hybrid_obj.rrf_search(
            bm25_results,
            semantic_results,
            LIMIT * RRF_CANDIDATE_MULTIPLIER,
        )

        results = retrive_docs(hybrid_results, LIMIT, conn=self.bm25_obj.conn)
        failed_matches = self._search_failed_files(query, LIMIT, existing=results)
        if failed_matches:
            return results + failed_matches
        return results

    def _search_failed_files(
        self,
        query: str,
        limit: int,
        *,
        existing: list[dict],
    ) -> list[dict]:
        """Lightweight exact keyword lookup against ``failed_files`` after hybrid search."""
        conn = self.bm25_obj.conn
        if conn is None or limit <= 0:
            return []

        try:
            rows = conn.execute("SELECT path FROM failed_files ORDER BY path").fetchall()
        except sqlite3.OperationalError:
            return []

        return match_failed_paths(
            [row[0] for row in rows],
            query,
            limit=limit,
            exclude_paths=[doc["path"] for doc in existing if doc.get("path")],
        )
