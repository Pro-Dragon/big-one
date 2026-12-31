r"""Reusable offline retrieval evaluation harness for Big-one.

Compares BM25, Semantic (LanceDB), and Hybrid (RRF) through the exact
production retrieval path (``Bm25Search``, ``SemanticSearch``, ``HybridSearch``,
``retrive_docs``) without touching the user's live ``search.db`` unless
``--db`` and ``--lancedb`` are explicitly provided (always read-only).

Usage:
    .\.venv\Scripts\python.exe -m evals.eval_retrieval
    .\.venv\Scripts\python.exe -m evals.eval_retrieval --json-out evals/golden_results.json
    .\.venv\Scripts\python.exe -m evals.eval_retrieval --db search.db --lancedb cache/lancedb --dataset my_golden.json
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
import os
from pathlib import Path
import sqlite3
import statistics
import sys
import tempfile
import time
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.config import (  # noqa: E402
    RRF_CANDIDATE_MULTIPLIER,
    RRF_K,
    SEARCH_CANDIDATE_BUFFER,
)
from app.core.index_manager import IndexManager  # noqa: E402
from app.core.retrieval import retrive_docs  # noqa: E402
from app.core.search_engine import SearchEngine  # noqa: E402
from app.core.search_policy import resolve_eligible_document_ids  # noqa: E402
from app.search_methods.hybrid_search import HybridSearch  # noqa: E402
from app.search_methods.keyword_search import Bm25Search  # noqa: E402
from app.search_methods.semantic_search import SemanticSearch  # noqa: E402
from evals.build_golden_corpus import build_corpus  # noqa: E402

DEFAULT_DATASET = Path(__file__).resolve().parent / "golden_dataset.json"
MODES = ("bm25", "semantic", "hybrid_old", "hybrid")


class _NullProfiler:
    def checkpoint(self, _label: str) -> None:
        return None


def _norm_key(raw: str) -> str:
    return os.path.normcase(os.path.normpath(raw))


def _match_doc_key(result_path: str, relevant: dict[str, int]) -> str | None:
    """Match a retrieved full path against dataset keys (relative filename or full path)."""
    if not result_path:
        return None
    norm_res = _norm_key(result_path)
    base_res = os.path.basename(result_path).casefold()
    for rel_key in relevant:
        if os.path.isabs(rel_key) or "\\" in rel_key or "/" in rel_key:
            norm_k = _norm_key(rel_key)
            if norm_res == norm_k or norm_res.endswith("\\" + norm_k.lstrip("\\")):
                return rel_key
        elif base_res == rel_key.casefold():
            return rel_key
    return None


def _dcg(rels: list[int], k: int) -> float:
    score = 0.0
    for idx, rel in enumerate(rels[:k]):
        if rel > 0:
            score += (2.0**rel - 1.0) / math.log2(idx + 2.0)
    return score


def score_ranking(retrieved_paths: list[str], relevant: dict[str, int], k: int = 5) -> dict[str, float]:
    """Compute Hit@1/3/5, Recall@3/5, Precision@5, MRR@5, and graded NDCG@5."""
    rel_gains: list[int] = []
    matched_keys_3: set[str] = set()
    matched_keys_5: set[str] = set()
    rr = 0.0

    for idx, path in enumerate(retrieved_paths[:k]):
        matched = _match_doc_key(path, relevant)
        gain = int(relevant[matched]) if matched is not None else 0
        rel_gains.append(gain)
        if matched is not None and gain > 0:
            if idx < 3:
                matched_keys_3.add(matched)
            matched_keys_5.add(matched)
            if rr == 0.0:
                rr = 1.0 / float(idx + 1)

    total_rel = sum(1 for g in relevant.values() if g > 0)
    ideal = sorted((int(g) for g in relevant.values() if g > 0), reverse=True)
    idcg = _dcg(ideal, k)
    ndcg = (_dcg(rel_gains, k) / idcg) if idcg > 0 else 0.0

    return {
        "hit1": 1.0 if (rel_gains and rel_gains[0] > 0) else 0.0,
        "hit3": 1.0 if any(g > 0 for g in rel_gains[:3]) else 0.0,
        "hit5": 1.0 if any(g > 0 for g in rel_gains[:5]) else 0.0,
        "recall3": (len(matched_keys_3) / total_rel) if total_rel > 0 else 0.0,
        "recall5": (len(matched_keys_5) / total_rel) if total_rel > 0 else 0.0,
        "precision5": sum(1 for g in rel_gains[:5] if g > 0) / float(k),
        "mrr5": rr,
        "ndcg5": ndcg,
    }


def _avg_metrics(rows: list[dict[str, float]]) -> dict[str, float]:
    if not rows:
        return {}
    keys = rows[0].keys()
    return {k: sum(r[k] for r in rows) / len(rows) for k in keys}


def _latency_summary(samples_ms: list[float]) -> dict[str, float]:
    if not samples_ms:
        return {"min": 0.0, "med": 0.0, "p95": 0.0, "max": 0.0}
    s = sorted(samples_ms)
    return {
        "min": s[0],
        "med": statistics.median(s),
        "p95": s[min(len(s) - 1, int(round(0.95 * (len(s) - 1))))],
        "max": s[-1],
    }


def _run_one_mode(
    mode: str,
    query: str,
    *,
    limit: int,
    conn: sqlite3.Connection,
    bm25: Bm25Search,
    semantic: SemanticSearch,
    hybrid: HybridSearch,
    searchable_gen: int | None,
    allowed_doc_ids: list[int] | set[int] | None,
    candidate_buffer: int,
    rrf_multiplier: int,
) -> tuple[list[dict[str, Any]], float]:
    cand_limit = limit + candidate_buffer
    t0 = time.perf_counter()

    if mode == "bm25":
        bm25_rows = bm25.bm25_search(
            query, cand_limit, searchable_generation=searchable_gen
        )
        fused = dict(bm25_rows[: limit * rrf_multiplier])
    elif mode == "semantic":
        sem_rows = semantic.semantic_search(
            query, cand_limit, allowed_doc_ids=allowed_doc_ids
        )
        fused = dict(sem_rows[: limit * rrf_multiplier])
    elif mode == "hybrid_old":
        # Legacy chunk-level RRF without unfiltered fast path, cosine gate, or filename boost.
        bm25_rows = bm25.bm25_search(
            query, cand_limit, searchable_generation=searchable_gen
        )
        sem_rows = semantic.semantic_search(
            query, cand_limit, allowed_doc_ids=allowed_doc_ids
        )
        fused = hybrid.rrf_search(bm25_rows, sem_rows, limit * rrf_multiplier)
    else:
        # Exact production SearchEngine path (unfiltered fast path + cosine gate +
        # document-level RRF + filename/folder boost).
        engine = SearchEngine(bm25, semantic, _NullProfiler())
        docs = engine.search(query, LIMIT=limit)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return docs, elapsed_ms

    docs = retrive_docs(
        fused,
        limit,
        conn=conn,
        searchable_generation=searchable_gen,
        enforce_policy=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return docs, elapsed_ms


def _evaluate(
    dataset: dict[str, Any],
    *,
    conn: sqlite3.Connection,
    bm25: Bm25Search,
    semantic: SemanticSearch,
    top_k: int,
    candidate_buffer: int,
    rrf_multiplier: int,
) -> dict[str, Any]:
    hybrid = HybridSearch()
    elig, allowed_ids = resolve_eligible_document_ids(conn, require_available=False)
    searchable_gen = elig.searchable_generation if elig.enforced else None

    # Warm the embedding model once before timing queries.
    _ = semantic.generate_embedding("warmup query")

    queries = dataset["queries"]
    overall: dict[str, list[dict[str, float]]] = {m: [] for m in MODES}
    by_cat: dict[str, dict[str, list[dict[str, float]]]] = {
        m: defaultdict(list) for m in MODES
    }
    latencies: dict[str, list[float]] = {m: [] for m in MODES}
    negatives: dict[str, list[dict[str, Any]]] = {m: [] for m in MODES}
    per_query: list[dict[str, Any]] = []

    for q in queries:
        qid = q["id"]
        cat = q.get("category", "uncategorized")
        text = q["query"]
        relevant: dict[str, int] = {k: int(v) for k, v in (q.get("relevant") or {}).items()}
        is_positive = any(g > 0 for g in relevant.values())

        entry: dict[str, Any] = {
            "id": qid,
            "category": cat,
            "query": text,
            "relevant": relevant,
            "modes": {},
        }
        for mode in MODES:
            docs, elapsed_ms = _run_one_mode(
                mode,
                text,
                limit=top_k,
                conn=conn,
                bm25=bm25,
                semantic=semantic,
                hybrid=hybrid,
                searchable_gen=searchable_gen,
                allowed_doc_ids=allowed_ids,
                candidate_buffer=candidate_buffer,
                rrf_multiplier=rrf_multiplier,
            )
            paths = [d["path"] for d in docs]
            top_items = [
                {
                    "file": os.path.basename(d["path"]),
                    "score": round(float(d["score"]), 5),
                }
                for d in docs[:top_k]
            ]
            latencies[mode].append(elapsed_ms)

            if is_positive:
                m = score_ranking(paths, relevant, k=top_k)
                overall[mode].append(m)
                by_cat[mode][cat].append(m)
                entry["modes"][mode] = {
                    "metrics": {k: round(v, 4) for k, v in m.items()},
                    "latency_ms": round(elapsed_ms, 2),
                    "top": top_items,
                }
            else:
                top1_score = float(docs[0]["score"]) if docs else 0.0
                negatives[mode].append(
                    {
                        "id": qid,
                        "query": text,
                        "top1_score": round(top1_score, 5),
                        "top1_file": os.path.basename(docs[0]["path"]) if docs else None,
                    }
                )
                entry["modes"][mode] = {
                    "latency_ms": round(elapsed_ms, 2),
                    "top": top_items,
                }
        per_query.append(entry)

    return {
        "config": {
            "top_k": top_k,
            "rrf_k": RRF_K,
            "candidate_buffer": candidate_buffer,
            "rrf_multiplier": rrf_multiplier,
            "total_queries": len(queries),
            "positive_queries": sum(len(overall["hybrid"]) for _ in (0,)),
            "negative_queries": len(negatives["hybrid"]),
        },
        "overall": {m: _avg_metrics(overall[m]) for m in MODES},
        "by_category": {
            cat: {m: _avg_metrics(by_cat[m][cat]) for m in MODES}
            for cat in sorted(by_cat["hybrid"].keys())
        },
        "latency_ms": {m: _latency_summary(latencies[m]) for m in MODES},
        "negatives": {
            m: {
                "count": len(negatives[m]),
                "mean_top1_score": (
                    sum(x["top1_score"] for x in negatives[m]) / len(negatives[m])
                    if negatives[m]
                    else 0.0
                ),
                "max_top1_score": (
                    max(x["top1_score"] for x in negatives[m]) if negatives[m] else 0.0
                ),
                "cases": negatives[m],
            }
            for m in MODES
        },
        "per_query": per_query,
    }


def _print_report(report: dict[str, Any]) -> None:
    cfg = report["config"]
    print("\n=== BIG-ONE RETRIEVAL EVALUATION ===")
    print(
        f"Queries: {cfg['total_queries']} ({cfg['positive_queries']} positive, "
        f"{cfg['negative_queries']} negative) | top_k={cfg['top_k']} | RRF_K={cfg['rrf_k']}"
    )

    print("\n--- Overall (Positive Queries) ---")
    header = (
        f"{'Mode':<10} {'Hit@1':>7} {'Hit@3':>7} {'Hit@5':>7} "
        f"{'Rec@3':>7} {'Rec@5':>7} {'Prec@5':>7} {'MRR@5':>7} {'NDCG@5':>7} "
        f"{'Med ms':>8} {'p95 ms':>8}"
    )
    print(header)
    print("-" * len(header))
    for mode in MODES:
        m = report["overall"][mode]
        lat = report["latency_ms"][mode]
        print(
            f"{mode:<10} {m['hit1']:>7.3f} {m['hit3']:>7.3f} {m['hit5']:>7.3f} "
            f"{m['recall3']:>7.3f} {m['recall5']:>7.3f} {m['precision5']:>7.3f} "
            f"{m['mrr5']:>7.3f} {m['ndcg5']:>7.3f} {lat['med']:>8.1f} {lat['p95']:>8.1f}"
        )

    print("\n--- By Category (Hit@1 / Recall@5 / MRR@5 / NDCG@5) ---")
    for cat, modes in report["by_category"].items():
        parts = []
        for mode in MODES:
            m = modes[mode]
            parts.append(
                f"{mode}={m['hit1']:.2f}/{m['recall5']:.2f}/{m['mrr5']:.2f}/{m['ndcg5']:.2f}"
            )
        print(f"  {cat:<20} " + "  |  ".join(parts))

    print("\n--- Negative / Unanswerable Queries (Top-1 Scores — No Confidence Cutoff Yet) ---")
    for mode in MODES:
        neg = report["negatives"][mode]
        print(
            f"  {mode:<10} count={neg['count']}  mean_top1={neg['mean_top1_score']:.4f}  "
            f"max_top1={neg['max_top1_score']:.4f}"
        )

    issues = []
    for entry in report["per_query"]:
        if not entry["relevant"]:
            continue
        hm = entry["modes"]["hybrid"]["metrics"]
        if hm["hit1"] < 1.0 or hm["recall5"] < 1.0:
            issues.append(entry)

    print(f"\n--- Hybrid Imperfect Queries ({len(issues)} where Hit@1<1 or Recall@5<1) ---")
    for entry in issues:
        exp = ", ".join(f"{k}(g={v})" for k, v in entry["relevant"].items())
        print(f"  [{entry['id']}] ({entry['category']}) {entry['query']}")
        print(f"      Expected: {exp}")
        for mode in MODES:
            top3 = ", ".join(f"{x['file']}({x['score']})" for x in entry["modes"][mode]["top"][:3])
            print(f"      {mode:<8}: {top3}")


def _index_golden_corpus(corpus_dir: Path, db_path: Path, lance_dir: Path) -> None:
    paths = sorted(p for p in corpus_dir.iterdir() if p.is_file())
    mem = sqlite3.connect(":memory:")
    bm25 = Bm25Search(mem)
    sem = SemanticSearch(db_path=lance_dir)
    mgr = IndexManager(bm25_obj=bm25, semantic_obj=sem, db_path=db_path)
    if bm25.conn is not mem:
        mem.close()
    try:
        for p in paths:
            res = mgr.index_file(p)
            if res.status not in ("indexed", "updated", "unchanged"):
                raise RuntimeError(f"Failed to index golden doc {p}: {res}")
    finally:
        mgr.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate Big-one retrieval pipeline.")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--db", type=Path, default=None, help="Existing SQLite DB (read-only)")
    parser.add_argument("--lancedb", type=Path, default=None, help="Existing LanceDB dir (read-only)")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--regenerate-corpus", action="store_true")
    args = parser.parse_args(argv)

    dataset = json.loads(args.dataset.read_text(encoding="utf-8"))

    if args.db is not None and args.lancedb is not None:
        conn = sqlite3.connect(
            f"file:{args.db.resolve(strict=False)}?mode=ro",
            uri=True,
            timeout=10.0,
        )
        try:
            conn.execute("PRAGMA query_only=ON")
            bm25 = Bm25Search(conn=conn, read_only=True)
            semantic = SemanticSearch(db_path=args.lancedb, read_only=True)
            report = _evaluate(
                dataset,
                conn=conn,
                bm25=bm25,
                semantic=semantic,
                top_k=max(5, int(args.top_k)),
                candidate_buffer=SEARCH_CANDIDATE_BUFFER,
                rrf_multiplier=RRF_CANDIDATE_MULTIPLIER,
            )
        finally:
            conn.close()
    else:
        corpus_rel = dataset.get("corpus_dir", "golden_corpus")
        corpus_dir = (args.dataset.parent / corpus_rel).resolve()
        if args.regenerate_corpus or not corpus_dir.exists() or not any(corpus_dir.iterdir()):
            build_corpus(corpus_dir)

        with tempfile.TemporaryDirectory(prefix="bigone_eval_") as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "eval.db"
            lance_dir = tmp_path / "lancedb"
            t0 = time.perf_counter()
            _index_golden_corpus(corpus_dir, db_path, lance_dir)
            idx_s = time.perf_counter() - t0
            print(f"Indexed golden corpus ({corpus_dir.name}) in {idx_s:.2f}s (isolated temp store).")

            conn = sqlite3.connect(
                f"file:{db_path.resolve()}?mode=ro",
                uri=True,
                timeout=10.0,
            )
            try:
                conn.execute("PRAGMA query_only=ON")
                bm25 = Bm25Search(conn=conn, read_only=True)
                semantic = SemanticSearch(db_path=lance_dir, read_only=True)
                report = _evaluate(
                    dataset,
                    conn=conn,
                    bm25=bm25,
                    semantic=semantic,
                    top_k=max(5, int(args.top_k)),
                    candidate_buffer=SEARCH_CANDIDATE_BUFFER,
                    rrf_multiplier=RRF_CANDIDATE_MULTIPLIER,
                )
                report["corpus_index_seconds"] = round(idx_s, 3)
            finally:
                conn.close()

    _print_report(report)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"\nSaved JSON report to {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

