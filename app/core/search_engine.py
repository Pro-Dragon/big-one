import os
import re
import sqlite3

from app.config import (
    BM25_FUZZY_ENABLED,
    BM25_MIN_CHUNK_TERMS_MULTI,
    BM25_MIN_QUERY_TERMS_FOR_GATE,
    DEFAULT_SEARCH_LIMIT,
    FILENAME_MATCH_BOOST,
    RRF_BM25_WEIGHT,
    RRF_CANDIDATE_MULTIPLIER,
    RRF_SEMANTIC_WEIGHT,
    SEARCH_CANDIDATE_BUFFER,
    SEMANTIC_MIN_COSINE,
    SQLITE_IN_BATCH_SIZE,
)
from app.core.retrieval import retrive_docs
from app.core.search_policy import (
    get_search_gate_for_connection,
    resolve_doc_generation_column,
    resolve_eligible_document_ids,
)
from app.monitoring.folder_store import match_failed_paths
from app.search_methods.hybrid_search import HybridSearch
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _lookup_chunk_docs(
    conn: sqlite3.Connection | None,
    chunk_ids: set[int],
    *,
    searchable_generation: int | None,
) -> dict[int, int]:
    """Batch-map candidate chunk_ids to eligible document_ids."""
    if conn is None or not chunk_ids:
        return {}
    mapping: dict[int, int] = {}
    gen_col = (
        resolve_doc_generation_column(conn)
        if searchable_generation is not None
        else "search_generation"
    )
    sorted_ids = sorted(chunk_ids)
    for start in range(0, len(sorted_ids), SQLITE_IN_BATCH_SIZE):
        batch = sorted_ids[start : start + SQLITE_IN_BATCH_SIZE]
        placeholders = ",".join("?" for _ in batch)
        if searchable_generation is not None:
            rows = conn.execute(
                f"""
                SELECT bcs.chunk_id, bcs.document_id
                FROM bm25_chunk_stats AS bcs
                JOIN doc_info AS di ON bcs.document_id = di.id
                WHERE bcs.chunk_id IN ({placeholders})
                  AND di.{gen_col} = ?
                """,
                [*batch, int(searchable_generation)],
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT chunk_id, document_id FROM bm25_chunk_stats WHERE chunk_id IN ({placeholders})",
                batch,
            ).fetchall()
        for cid, doc_id in rows:
            mapping[int(cid)] = int(doc_id)
    return mapping


def _apply_filename_boost(
    results: list[dict],
    query: str,
    *,
    limit: int,
    boost_weight: float = FILENAME_MATCH_BOOST,
) -> list[dict]:
    """Add a bounded RRF bonus when query tokens match file name or parent folder name."""
    if not results or boost_weight <= 0.0:
        return results[:limit]
    query_tokens = [tok for tok in _TOKEN_RE.findall(str(query).lower()) if len(tok) >= 2]
    if not query_tokens:
        return results[:limit]
    q_set = set(query_tokens)
    boosted: list[dict] = []
    for item in results:
        path = str(item.get("path") or "")
        name_text = f"{os.path.basename(path)} {os.path.basename(os.path.dirname(path))}".lower()
        name_tokens = set(_TOKEN_RE.findall(name_text))
        matched = len(q_set & name_tokens)
        if matched > 0:
            bonus = boost_weight * (matched / len(q_set))
            updated = dict(item)
            updated["score"] = float(item.get("score") or 0.0) + bonus
            boosted.append(updated)
        else:
            boosted.append(item)
    boosted.sort(key=lambda d: float(d.get("score") or 0.0), reverse=True)
    return boosted[:limit]


class SearchEngine:
    def __init__(
        self,
        bm25: Bm25Search,
        semantic: SemanticSearch,
        profiler,
        *,
        min_semantic_cosine: float = SEMANTIC_MIN_COSINE,
        bm25_weight: float = RRF_BM25_WEIGHT,
        semantic_weight: float = RRF_SEMANTIC_WEIGHT,
        filename_boost: float = FILENAME_MATCH_BOOST,
        enable_fuzzy: bool = BM25_FUZZY_ENABLED,
        min_chunk_terms_multi: int = BM25_MIN_CHUNK_TERMS_MULTI,
    ):
        self.bm25_obj = bm25
        self.semantic_obj = semantic
        self.hybrid_obj = HybridSearch()
        self.profiler = profiler
        self.min_semantic_cosine = float(min_semantic_cosine)
        self.bm25_weight = float(bm25_weight)
        self.semantic_weight = float(semantic_weight)
        self.filename_boost = float(filename_boost)
        self.enable_fuzzy = bool(enable_fuzzy)
        self.min_chunk_terms_multi = int(min_chunk_terms_multi)

    def search(self, query, LIMIT=DEFAULT_SEARCH_LIMIT):
        gate = get_search_gate_for_connection(self.bm25_obj.conn)
        if gate is not None:
            gate.enter_search()
        try:
            eligibility, eligible_doc_ids = resolve_eligible_document_ids(
                self.bm25_obj.conn,
                require_available=True,
                allow_unfiltered_when_all_eligible=True,
            )
            searchable_gen = (
                eligibility.searchable_generation if eligibility.enforced else None
            )

            cov_fn = getattr(self.bm25_obj, "bm25_search_with_coverage", None)
            if callable(cov_fn):
                bm25_results, bm25_coverage, unique_qterms = cov_fn(
                    query,
                    LIMIT + SEARCH_CANDIDATE_BUFFER,
                    searchable_generation=searchable_gen,
                    enable_fuzzy=self.enable_fuzzy,
                )
            else:
                bm25_results = self.bm25_obj.bm25_search(
                    query,
                    LIMIT + SEARCH_CANDIDATE_BUFFER,
                    searchable_generation=searchable_gen,
                )
                bm25_coverage = {}
                unique_qterms = 0
            self.profiler.checkpoint("after bm25")
            raw_semantic_results = self.semantic_obj.semantic_search(
                query,
                LIMIT + SEARCH_CANDIDATE_BUFFER,
                allowed_doc_ids=eligible_doc_ids,
            )
            semantic_results = (
                [
                    (cid, sim)
                    for cid, sim in raw_semantic_results
                    if float(sim) >= self.min_semantic_cosine
                ]
                if self.min_semantic_cosine > 0.0
                else raw_semantic_results
            )
            self.profiler.checkpoint("after semantic")

            candidate_cids = {int(cid) for cid, _ in bm25_results} | {
                int(cid) for cid, _ in semantic_results
            }
            chunk_to_doc = _lookup_chunk_docs(
                self.bm25_obj.conn,
                candidate_cids,
                searchable_generation=searchable_gen,
            )

            # Drop incidental single-word BM25-only matches on longer queries
            # when the document did not also pass the semantic cosine threshold.
            if (
                self.min_chunk_terms_multi > 1
                and unique_qterms >= BM25_MIN_QUERY_TERMS_FOR_GATE
                and bm25_coverage
                and chunk_to_doc
            ):
                sem_doc_ids = {
                    chunk_to_doc[int(cid)]
                    for cid, _ in semantic_results
                    if int(cid) in chunk_to_doc
                }
                bm25_results = [
                    (cid, sc)
                    for cid, sc in bm25_results
                    if bm25_coverage.get(int(cid), 0) >= self.min_chunk_terms_multi
                    or chunk_to_doc.get(int(cid)) in sem_doc_ids
                ]
            if chunk_to_doc:
                hybrid_results = self.hybrid_obj.rrf_search_docs(
                    bm25_results,
                    semantic_results,
                    chunk_to_doc,
                    LIMIT * RRF_CANDIDATE_MULTIPLIER,
                    bm25_weight=self.bm25_weight,
                    semantic_weight=self.semantic_weight,
                )
            else:
                hybrid_results = self.hybrid_obj.rrf_search(
                    bm25_results,
                    semantic_results,
                    LIMIT * RRF_CANDIDATE_MULTIPLIER,
                )

            # Pull a small pool before applying filename boost so promoted docs enter top LIMIT.
            pool_limit = max(LIMIT, min(LIMIT * 4, 50)) if self.filename_boost > 0.0 else LIMIT
            results = retrive_docs(
                hybrid_results,
                pool_limit,
                conn=self.bm25_obj.conn,
                searchable_generation=searchable_gen,
                enforce_policy=False,
            )
            results = _apply_filename_boost(
                results,
                query,
                limit=LIMIT,
                boost_weight=self.filename_boost,
            )
            failed_matches = self._search_failed_files(query, LIMIT, existing=results)
            if failed_matches:
                return results + failed_matches
            return results
        finally:
            if gate is not None:
                gate.exit_search()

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
