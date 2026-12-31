import math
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
    RRF_FIELD_WEIGHT,
    RRF_K,
    RRF_SEMANTIC_WEIGHT,
    SEARCH_CANDIDATE_BUFFER,
    SEMANTIC_FUZZY_REWRITE,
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
from app.search_methods.keyword_search import Bm25Search, sentence_preprocessing
from app.search_methods.semantic_search import SemanticSearch

_TOKEN_RE = re.compile(r"[a-z0-9]+")
# Split lowercase->uppercase transitions only so CamelCase filenames like
# "QuarterlyProjectReport" tokenize while IDs like "AB12C3456" stay intact.
_CAMEL_RE = re.compile(r"([a-z])([A-Z])")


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


def _split_path_field_tokens(path: str) -> list[str]:
    """Tokenize filename stem + parent folder with lowercase->uppercase CamelCase splitting."""
    base = os.path.splitext(os.path.basename(path))[0]
    parent = os.path.basename(os.path.dirname(path))
    base_split = _CAMEL_RE.sub(r"\1 \2", base)
    parent_split = _CAMEL_RE.sub(r"\1 \2", parent)
    return sentence_preprocessing(f"{base_split} {parent_split}")


def _score_filename_bm25f(
    conn: sqlite3.Connection | None,
    query: str,
    *,
    searchable_generation: int | None,
    k1: float = 1.2,
    b: float = 0.5,
) -> dict[int, float]:
    """Compute BM25F-style IDF-weighted scores over filename stem + parent folder."""
    if conn is None:
        return {}
    q_tokens = list(dict.fromkeys(sentence_preprocessing(query)))
    if not q_tokens:
        return {}

    has_doc_info = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'doc_info'"
    ).fetchone()
    if has_doc_info is None:
        return {}

    if searchable_generation is not None:
        gen_col = resolve_doc_generation_column(conn)
        rows = conn.execute(
            f"SELECT id, path FROM doc_info WHERE {gen_col} = ?",
            (int(searchable_generation),),
        ).fetchall()
    else:
        rows = conn.execute("SELECT id, path FROM doc_info").fetchall()
    if not rows:
        return {}

    q_set = set(q_tokens)
    df: dict[str, int] = {}
    doc_counts: dict[int, tuple[int, dict[str, int]]] = {}
    total_len = 0
    for raw_id, path in rows:
        did = int(raw_id)
        toks = _split_path_field_tokens(str(path or ""))
        dl = len(toks)
        total_len += dl
        if not toks:
            continue
        counts: dict[str, int] = {}
        matched_any = False
        for tok in toks:
            if tok in q_set:
                counts[tok] = counts.get(tok, 0) + 1
                matched_any = True
        if matched_any:
            doc_counts[did] = (dl, counts)
            for tok in counts:
                df[tok] = df.get(tok, 0) + 1

    if not doc_counts:
        return {}
    n_docs = len(rows)
    avg_len = max(total_len / max(1, n_docs), 1e-6)
    idf = {
        tok: math.log((n_docs - freq + 0.5) / (freq + 0.5) + 1.0)
        for tok, freq in df.items()
    }
    scores: dict[int, float] = {}
    for did, (dl, counts) in doc_counts.items():
        score = 0.0
        for qt, tf in counts.items():
            denom = tf + k1 * (1.0 - b + b * (dl / avg_len))
            score += idf[qt] * (tf * (k1 + 1.0)) / denom
        if score > 0.0:
            scores[did] = score
    return scores


def _fetch_docs_by_ids(
    conn: sqlite3.Connection | None,
    ranked_doc_ids: list[tuple[int, float]],
    doc_best_chunk: dict[int, int],
    *,
    searchable_generation: int | None,
) -> list[dict]:
    """Fetch doc_info rows in ranked order while preserving generation isolation."""
    if conn is None or not ranked_doc_ids:
        return []
    ids = [int(did) for did, _ in ranked_doc_ids]
    rows_by_id: dict[int, tuple] = {}
    gen_col = (
        resolve_doc_generation_column(conn)
        if searchable_generation is not None
        else "search_generation"
    )
    for start in range(0, len(ids), SQLITE_IN_BATCH_SIZE):
        batch = ids[start : start + SQLITE_IN_BATCH_SIZE]
        placeholders = ",".join("?" for _ in batch)
        if searchable_generation is not None:
            sql = f"""
                SELECT id, title, path, extension, size, modified_time, first_chunk_id
                FROM doc_info
                WHERE id IN ({placeholders}) AND {gen_col} = ?
            """
            params = [*batch, int(searchable_generation)]
        else:
            sql = f"""
                SELECT id, title, path, extension, size, modified_time, first_chunk_id
                FROM doc_info
                WHERE id IN ({placeholders})
            """
            params = batch
        for row in conn.execute(sql, params).fetchall():
            rows_by_id[int(row[0])] = row

    results: list[dict] = []
    for did, score in ranked_doc_ids:
        row = rows_by_id.get(int(did))
        if row is None:
            continue
        fallback_cid = int(row[6]) if row[6] is not None else -1
        results.append({
            "document_id": int(did),
            "chunk_id": int(doc_best_chunk.get(int(did), fallback_cid)),
            "score": float(score),
            "title": row[1],
            "path": row[2],
            "extension": row[3],
            "size": row[4],
            "modified_time": row[5],
        })
    return results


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
        field_weight: float = RRF_FIELD_WEIGHT,
        filename_boost: float = FILENAME_MATCH_BOOST,
        enable_fuzzy: bool = BM25_FUZZY_ENABLED,
        semantic_fuzzy_rewrite: bool = SEMANTIC_FUZZY_REWRITE,
        min_chunk_terms_multi: int = BM25_MIN_CHUNK_TERMS_MULTI,
    ):
        self.bm25_obj = bm25
        self.semantic_obj = semantic
        self.hybrid_obj = HybridSearch()
        self.profiler = profiler
        self.min_semantic_cosine = float(min_semantic_cosine)
        self.bm25_weight = float(bm25_weight)
        self.semantic_weight = float(semantic_weight)
        self.field_weight = float(field_weight)
        self.filename_boost = float(filename_boost)
        self.enable_fuzzy = bool(enable_fuzzy)
        self.semantic_fuzzy_rewrite = bool(semantic_fuzzy_rewrite)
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

            sem_query = query
            if self.enable_fuzzy and self.semantic_fuzzy_rewrite:
                rewrite_fn = getattr(self.bm25_obj, "fuzzy_rewrite_query", None)
                if callable(rewrite_fn):
                    sem_query = rewrite_fn(
                        query, searchable_generation=searchable_gen
                    )

            raw_semantic_results = self.semantic_obj.semantic_search(
                sem_query,
                LIMIT + SEARCH_CANDIDATE_BUFFER,
                allowed_doc_ids=eligible_doc_ids,
            )
            if sem_query != query:
                raw_orig_results = self.semantic_obj.semantic_search(
                    query,
                    LIMIT + SEARCH_CANDIDATE_BUFFER,
                    allowed_doc_ids=eligible_doc_ids,
                )
                best_sem: dict[int, float] = {}
                for cid, sim in raw_semantic_results + raw_orig_results:
                    cid_int = int(cid)
                    sim_f = float(sim)
                    if self.min_semantic_cosine > 0.0 and sim_f < self.min_semantic_cosine:
                        continue
                    if sim_f > best_sem.get(cid_int, -1.0):
                        best_sem[cid_int] = sim_f
                semantic_results = sorted(
                    best_sem.items(), key=lambda pair: pair[1], reverse=True
                )
            else:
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

            if self.field_weight > 0.0 and LIMIT > 0:
                field_scores = _score_filename_bm25f(
                    self.bm25_obj.conn,
                    sem_query if sem_query != query else query,
                    searchable_generation=searchable_gen,
                )
                doc_scores: dict[int, float] = {}
                doc_best_chunk: dict[int, int] = {}

                if self.bm25_weight != 0.0:
                    seen_bm: set[int] = set()
                    rank = 0
                    for raw_cid, _sc in bm25_results:
                        cid = int(raw_cid)
                        did = chunk_to_doc.get(cid)
                        if did is None or did in seen_bm:
                            continue
                        seen_bm.add(did)
                        rank += 1
                        doc_scores[did] = doc_scores.get(did, 0.0) + (
                            self.bm25_weight / (RRF_K + rank)
                        )
                        doc_best_chunk.setdefault(did, cid)

                if self.semantic_weight != 0.0:
                    seen_sem: set[int] = set()
                    rank = 0
                    for raw_cid, _sc in semantic_results:
                        cid = int(raw_cid)
                        did = chunk_to_doc.get(cid)
                        if did is None or did in seen_sem:
                            continue
                        seen_sem.add(did)
                        rank += 1
                        doc_scores[did] = doc_scores.get(did, 0.0) + (
                            self.semantic_weight / (RRF_K + rank)
                        )
                        doc_best_chunk.setdefault(did, cid)

                for rank, (did, _sc) in enumerate(
                    sorted(field_scores.items(), key=lambda item: item[1], reverse=True)
                ):
                    doc_scores[did] = doc_scores.get(did, 0.0) + (
                        self.field_weight / (RRF_K + rank + 1)
                    )

                ranked_docs = sorted(
                    doc_scores.items(), key=lambda item: item[1], reverse=True
                )[:LIMIT]
                results = _fetch_docs_by_ids(
                    self.bm25_obj.conn,
                    ranked_docs,
                    doc_best_chunk,
                    searchable_generation=searchable_gen,
                )
            else:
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
