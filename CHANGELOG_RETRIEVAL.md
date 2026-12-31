# Retrieval Pipeline Changes — Changelog (`2026-12-31`)

This file tracks every change made to Big-one's retrieval pipeline after evaluating against both the synthetic golden corpus (`evals/golden_dataset.json`) and your real `D:\` index (`evals/user_golden_dataset.json`, `2,050` docs / `40,888` compacted chunks).

> **Note:** No database schema changes were made. If a background daemon (`pythonw.exe`) was already running before these edits, restart it once (**Stop Engine & Quit** → reopen `big-one-ui.exe`) to load the updated Python code.

---

## 1. Summary of Code Changes (4 Production Files + 1 Eval Harness)

| File | Function / Constants | What Changed | Why |
|---|---|---|---|
| `app/config.py` | `RRF_BM25_WEIGHT`, `RRF_SEMANTIC_WEIGHT`, `SEMANTIC_MIN_COSINE`, `FILENAME_MATCH_BOOST` | Added 4 tunable constants (`1.0`, `1.0`, `0.36`, `0.004`). | Centralize fusion tuning without magic numbers inside `SearchEngine`. |
| `app/core/search_policy.py` | `resolve_eligible_document_ids()` | Added optional `allow_unfiltered_when_all_eligible: bool = False`. Returns `allowed_doc_ids=None` **only** when `recovery_state == "ACTIVE"`, zero rows in `doc_info` have another `search_generation`, and zero non-terminal `operation_journal` rows exist. Default stays `False` for full backward compatibility. | Avoids splitting `2,050` doc IDs into **6 batched LanceDB `WHERE document_id IN (400 ids)` scans** (~`944 ms`) when every doc is eligible. `retrive_docs()` still enforces `search_generation` in SQLite. |
| `app/search_methods/hybrid_search.py` | `HybridSearch.rrf_search_docs()` | Added document-level weighted RRF fusion. Collapses each ranked list (BM25 & Semantic) to the **best chunk per `document_id` before** summing RRF scores, skipping any chunk absent from `chunk_to_doc`. Kept legacy `rrf_search()` unchanged. | Previously, if BM25 and Semantic matched *different chunks* of the same document (e.g. `Tomato.docx` in `u-sem-02`), chunk-level RRF failed to reward the dual match. |
| `app/core/search_engine.py` | `SearchEngine.search()`, `_lookup_chunk_docs()`, `_apply_filename_boost()` | 1. Calls `resolve_eligible_document_ids(..., allow_unfiltered_when_all_eligible=True)`.<br>2. Drops semantic candidates below `SEMANTIC_MIN_COSINE` (`0.36`) before RRF fusion.<br>3. Maps candidate `chunk_id → document_id` in one batched SQLite query.<br>4. Fuses via `rrf_search_docs()` (falls back to `rrf_search()` if `chunk_to_doc` is empty).<br>5. Pulls a small candidate pool (`min(LIMIT * 4, 50)`) and adds bounded `FILENAME_MATCH_BOOST` (`0.004 × matched_query_tokens / total_query_tokens`) for matches in file name or parent folder name. | Fixes `Hit@1`, eliminates off-topic semantic noise on unanswerable queries, boosts file/folder name matches (like `Banana.docx`, `payment-gateway-2.o/README.md`, `RabbitMQ/ARCHITECTURE.md`), and cuts median latency by **2.8×**. |
| `evals/eval_retrieval.py` | `MODES`, `_run_one_mode()` | Added `hybrid_old` (legacy chunk-level RRF without fast path, cosine gate, or filename boost) alongside `hybrid` (exact production `SearchEngine.search()`). Fixed raw docstring `SyntaxWarning`. | Gives exact apples-to-apples before/after comparisons on every future eval run. |

---

## 2. Exact Before vs. After Results

### A. Real `D:\` Index (`2,050` Docs, `40,888` Compacted Chunks, `22` Positive + `4` Negative Queries)

| Mode | Hit@1 | Hit@3 | Hit@5 | Rec@3 | Rec@5 | Prec@5 | MRR@5 | NDCG@5 | Med ms | p95 ms |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `bm25` | 0.636 | 0.864 | 0.864 | 0.773 | 0.841 | 0.209 | 0.735 | 0.748 | 232.0 | 315.9 |
| `semantic` | 0.591 | 0.682 | 0.727 | 0.636 | 0.705 | 0.173 | 0.640 | 0.656 | 944.3 | 1,212.5 |
| `hybrid_old` *(before)* | 0.500 | 0.773 | 0.864 | 0.682 | 0.841 | 0.209 | 0.642 | 0.690 | 1,084.0 | 1,347.7 |
| **`hybrid` *(after)*** | **0.682** | **0.864** | **0.864** | **0.773** | 0.818 | 0.200 | **0.765** | **0.766** | **384.3** | **485.8** |

**Key deltas (`hybrid_old` → `hybrid`):**
- **Hit@1:** `0.500 → 0.682` (**+0.182** — now beats *both* BM25 `0.636` and Semantic `0.591`)
- **MRR@5:** `0.642 → 0.765` (**+0.123**)
- **NDCG@5:** `0.690 → 0.766` (**+0.076**)
- **Median latency:** `1,084.0 ms → 384.3 ms` (**2.8× faster**)
- **p95 latency:** `1,347.7 ms → 485.8 ms` (**2.8× faster**)
- **Negative max RRF score:** `0.0279 → 0.0164` *(semantic noise filtered out; remaining `0.0164` is BM25 single-word matches)*
- **Imperfect queries dropped:** `12 → 9`

**By category (`hybrid_old` → `hybrid`, `Hit@1 / Recall@5 / MRR@5 / NDCG@5`):**
- `exact_id`: `0.40/0.80/0.53/0.60` → **`0.60/0.80/0.70/0.73`**
- `hybrid_multi`: `0.50/1.00/0.71/0.78` → **`0.67/0.83/0.75/0.77`**
- `semantic_paraphrase`: `0.71/0.79/0.79/0.78` → **`1.00/0.86/1.00/0.92`**
- `typo_noisy`: `0.25/0.75/0.42/0.50` → **`0.25/0.75/0.46/0.53`**

### B. Synthetic Golden Corpus (`20` Docs, `38` Positive + `4` Negative Queries)

| Mode | Hit@1 | Hit@3 | Hit@5 | Rec@3 | Rec@5 | Prec@5 | MRR@5 | NDCG@5 | Med ms |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `hybrid_old` *(before)* | 1.000 | 1.000 | 1.000 | 0.991 | 0.991 | 0.253 | 1.000 | 0.987 | 53.3 |
| **`hybrid` *(after)*** | **1.000** | **1.000** | **1.000** | **0.991** | **1.000** | **0.258** | **1.000** | **0.989** | 57.6 |

- Imperfect queries: `1 → 0` (`mul-01` fixed).
- Negative queries: mean top-1 RRF dropped `0.0240 → 0.0082` (**−65.8%**), max `0.0320 → 0.0164`.

---

## 3. Regression Tests Verified

- `tests.test_lancedb_search` + `tests.test_final_recovery_and_multiprocess` + `tests.test_root_recovery` + `tests.test_safety_isolation_fixes`: **40/40 OK** (`68.747 s`).

---

## 4. Round 2 Updates — Fuzzy Typo Fallback, Multi-Term BM25 Gate & Weight Sweep (`2026-12-31`)

### Code Changes Added

| File | Function / Constants | What Changed | Why |
|---|---|---|---|
| `app/config.py` | `BM25_FUZZY_ENABLED`, `BM25_FUZZY_TERM_WEIGHT`, `BM25_FUZZY_MAX_EXPANSIONS`, `BM25_MIN_QUERY_TERMS_FOR_GATE`, `BM25_MIN_CHUNK_TERMS_MULTI` | Added config flags (`True`, `0.7`, `3`, `4`, `2`). Kept `RRF_BM25_WEIGHT = 1.0`, `RRF_SEMANTIC_WEIGHT = 1.0` after sweeping `(1.0..1.6, 1.0)`. | Tune fuzzy expansion and multi-term gating cleanly without hurting exact-match weighting. |
| `app/search_methods/keyword_search.py` | `_damerau_levenshtein_bounded()`, `_fuzzy_expand_term()`, `bm25_search_with_coverage()` | Added bounded Damerau-Levenshtein fuzzy vocabulary fallback (runs **only** when a term of length `>= 4` has `df == 0`; scans the clustered `WITHOUT ROWID` PK prefix range in `~1 ms` out of `387,029` distinct terms; edit distance `<= 1` for len `4–6`, `<= 2` for len `>= 7`, weighted `0.7`). Kept legacy `bm25_search()` signature unchanged (`enable_fuzzy=False`). | Recovers misspelled queries (`kafak→kafka`, `sprak→spark`, `parqeut→parquet`, `rabitmq→rabbitmq`, `archtectur→architectur`, `banan→banana`, `panma→panama`, `pucinai→puccinia`) with zero overhead on normal exact queries. |
| `app/core/search_engine.py` | `SearchEngine.__init__()`, `SearchEngine.search()` | Uses `bm25_search_with_coverage()` when available. For queries with `>= 4` unique stemmed terms, drops BM25-only chunks matching `< 2` distinct query terms unless the document also passed `SEMANTIC_MIN_COSINE` (`0.36`). | Suppresses incidental single-word BM25 noise on longer queries while keeping dual-matched documents intact. |

### RRF Weight Sweep (Real `D:\` Index — Why Equal `1.0 / 1.0` Was Kept)

| `(bm25_weight, semantic_weight)` | Hit@1 | Hit@3 | Hit@5 | Rec@5 | MRR@5 | NDCG@5 |
|---|---:|---:|---:|---:|---:|---:|
| **`(1.00, 1.00)` *(kept)*** | **0.727** | **0.864** | **0.864** | 0.818 | **0.788** | **0.783** |
| `(1.15, 1.00)` | 0.682 | 0.864 | 0.864 | 0.818 | 0.765 | 0.766 |
| `(1.25, 1.00)` | 0.682 | 0.864 | 0.864 | 0.818 | 0.765 | 0.766 |
| `(1.40, 1.00)` | 0.682 | 0.864 | 0.864 | 0.818 | 0.765 | 0.766 |
| `(1.60, 1.00)` | 0.682 | 0.818 | 0.864 | 0.818 | 0.761 | 0.763 |

### Round 2 Before → After Results

**Real `D:\` Index (`2,050` docs, `22` positive + `4` negative queries):**

| Version | Hit@1 | Hit@3 | Hit@5 | Rec@5 | MRR@5 | NDCG@5 | Med ms | p95 ms |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `hybrid_old` *(original)* | 0.500 | 0.773 | 0.864 | 0.841 | 0.642 | 0.690 | 1,115.8 | 1,259.1 |
| `hybrid` v2 *(Round 1)* | 0.682 | 0.864 | 0.864 | 0.818 | 0.765 | 0.766 | 384.3 | 485.8 |
| **`hybrid` v3 *(Round 2)*** | **0.727** | **0.864** | **0.864** | 0.818 | **0.788** | **0.783** | **375.0** | **488.1** |

- `hybrid_multi`: `Rec@5` `0.83 → 1.00`, `MRR@5` `0.75 → 0.81`, `NDCG@5` `0.77 → 0.86`.
- `typo_noisy`: `Hit@1` `0.25 → 0.50` (`u-typ-04` now hits `#1` in Hybrid via fuzzy expansion).
- **Real-world note:** Because Watchdog monitors `D:\`, `CHANGELOG_RETRIEVAL.md` itself gets indexed live — so avoid quoting literal eval test strings verbatim inside this changelog (observed affecting `u-ex-03` and `u-typ-03`).

**Synthetic Golden Corpus (`42` queries):**

| Version | Hit@1 | Rec@3 | Rec@5 | MRR@5 | NDCG@5 | Neg Mean RRF | Neg Max RRF |
|---|---:|---:|---:|---:|---:|---:|---:|
| `hybrid_old` | 1.000 | 0.991 | 0.991 | 1.000 | 0.987 | 0.0240 | 0.0320 |
| `hybrid` v2 | 1.000 | 0.991 | 1.000 | 1.000 | 0.989 | 0.0082 | 0.0164 |
| **`hybrid` v3** | **1.000** | 0.978 | 0.987 | **1.000** | 0.985 | **0.0041** | **0.0164** |

- Minor trade-off recorded honestly: `hyb-09` dropped secondary doc `resume_dhanush_2026.md` because only 1 query term landed in the same chunk while semantic cosine was `0.141`. Negative mean RRF dropped **−82.9%** vs. `hybrid_old`.

### Regression Tests Verified (Round 2)
- `tests.test_lancedb_search` + `tests.test_final_recovery_and_multiprocess` + `tests.test_root_recovery` + `tests.test_safety_isolation_fixes` + `tests.test_index_manager_step2`: **52/52 OK** (`55.450 s`).

---

## 5. Known Remaining Limits (Not Changed Yet)

1. **Tokenizer punctuation gluing (requires re-index to change safely):** `punctuation_removal()` strips `_`, `.`, `-` as `""` instead of `" "`, turning dotted/underscored filenames and hyphenated words into single glued tokens (e.g. `u-ex-05`, `u-hyb-01`, `u-hyb-03`). Changing this requires rebuilding BM25 postings, so it was intentionally deferred.
2. **Real `D:\` negative BM25 matches (`4/4` non-zero at `RRF ≈ 0.0164`):** The `D:\` corpus includes a large wordlist (`eff_long.txt`) and `387k` distinct tokens, so even out-of-scope queries match `>= 2` tokens inside some chunk.
3. **Rare scientific/Latin species names (`u-ex-03`):** MiniLM strongly embeds other plant-disease docs ahead of the exact Latin match, and raising `RRF_BM25_WEIGHT` hurt overall `Hit@1` (`0.727 → 0.682`).
4. **Slight `Rec@5` trade-off on synthetic `hyb-09` (`1.000 → 0.987`) and real corpus (`0.841 → 0.818`).**

---

## 6. How to Tune or Roll Back

All tuning knobs live in `app/config.py`:
- Set `SEMANTIC_MIN_COSINE = 0.0` to disable the semantic noise filter.
- Set `FILENAME_MATCH_BOOST = 0.0` to disable the file/folder name bonus.
- Set `BM25_FUZZY_ENABLED = False` to disable typo expansion.
- Set `BM25_MIN_CHUNK_TERMS_MULTI = 1` to disable the multi-term BM25 chunk gate.
- Adjust `RRF_BM25_WEIGHT` vs. `RRF_SEMANTIC_WEIGHT` (kept at `1.0 / 1.0`).

Re-run the comparison anytime:
```powershell
.\.venv\Scripts\python.exe -m evals.eval_retrieval --db search.db --lancedb cache/lancedb --dataset evals/user_golden_dataset.json
.\.venv\Scripts\python.exe -m evals.eval_retrieval
```

