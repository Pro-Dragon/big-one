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

---

## 7. Round 3 — Realistic Laptop Eval & Tier-1 Controlled Ablations (`2026-12-31`)

Created a realistic 40-query laptop file-search evaluation dataset (`evals/user_golden_dataset.json`, git-ignored — 36 positive + 4 negative queries across `filename_short`, `exact_id`, `semantic_paraphrase`, `hybrid_multi`, `typo_noisy`, `multi_doc`, and `negative_unanswerable`) against the clean `C:\Users\DHANUSH` index (`126` docs, `1,446` chunks, `94` PDFs).

Every Tier-1 idea was tested **one variable at a time** against both datasets before touching production code. Ideas that hurt scores or weakened negative rejection were **discarded**.

### A. Single-Variable Ablation Results (Kept vs. Rejected)

| Experiment | Laptop `Hit@1` | Laptop `Rec@5` | Laptop `NDCG@5` | Laptop `Typo H@1` | Laptop `NegMax` | Synth `NDCG@5` | Decision |
|---|---:|---:|---:|---:|---:|---:|---|
| Baseline RRF (post-Round 2 + Batch D) | 0.944 | 0.912 | 0.908 | 0.600 | 0.000 | 0.989 | Baseline |
| Relative-to-top-1 score fusion (`α=0.3–0.6`) | 0.833–0.889 | 0.863–0.882 | 0.842–0.863 | 0.600 | 0.000–0.500 | 0.988–0.994 | **Rejected** — outlier BM25 compresses real hits; weak negative hits normalize to `1.0` |
| Multi-chunk semantic bonus (`0.08–0.15`) | 0.750–0.778 | 0.896 | 0.827–0.845 | 0.600 | 0.000 | 0.988 | **Rejected** — lets large multi-page PDFs overpower 1-chunk certificates/forms |
| Document-level multi-term gate | 0.944 | 0.912 | 0.908 | 0.600 | 0.016 | 0.989 | **Rejected** — zero positive gain, slightly weaker negative rejection |
| **Fuzzy → Semantic query rewriting** | **0.972** | 0.912 | **0.914** | **0.800** | **0.000** | 0.989 | **Kept** — fixes misspelled queries for dense embeddings too |
| **BM25F filename + parent-folder RRF (`1.0`)** | 0.944 | **0.922** | **0.911** | 0.600 | **0.000** | **0.994** | **Kept** — boosts multi-doc & CamelCase filenames; lets filename-only hits enter top-K |

*(Key edge case caught before shipping: splitting CamelCase with `[a-z0-9][A-Z]` broke alphanumeric IDs/roll numbers; restricting the split to lowercase→uppercase `[a-z][A-Z]` splits CamelCase filenames while keeping IDs intact.)*

### B. Production Code Changes (Round 3)

| File | Symbol / Constant | What Changed | Why |
|---|---|---|---|
| `app/config.py` | `RRF_FIELD_WEIGHT = 1.0`, `SEMANTIC_FUZZY_REWRITE = True`, `FILENAME_MATCH_BOOST = 0.0` | Added two switches and set legacy post-hoc boost to `0.0` (rollback = set `RRF_FIELD_WEIGHT = 0.0`, `FILENAME_MATCH_BOOST = 0.004`, `SEMANTIC_FUZZY_REWRITE = False`). | Replace unstemmed post-hoc top-50 bonus with a proper stemmed, IDF-weighted BM25F RRF branch without double-counting. |
| `app/search_methods/keyword_search.py` | `Bm25Search.fuzzy_rewrite_query()` | Replaces zero-`df` tokens (`len >= 4`) with their closest ASCII fuzzy term (skipping PDF ligature junk such as `ﬁ`), scoped to `searchable_generation`. Returns the original query unchanged when all tokens exist. | Propagates BM25 typo fixes to dense search with zero extra RAM and zero extra encoding on exact queries. |
| `app/core/search_engine.py` | `_split_path_field_tokens()`, `_score_filename_bm25f()`, `_fetch_docs_by_ids()`, `SearchEngine.search()` | 1. Calls `fuzzy_rewrite_query()` when enabled; if changed, merges raw + rewritten semantic candidates by max cosine per chunk.<br>2. Scores `filename stem + parent folder` with lowercase→uppercase CamelCase splitting + Porter stemming + BM25F (`k1=1.2, b=0.5`), strictly filtered by `search_generation`.<br>3. Fuses 3 RRF branches (`BM25 body`, `Semantic`, `BM25F filename+folder`) and resolves final hits from `doc_info` so filename-only matches can enter top-K even without body hits. | Improves typo recovery, multi-doc ranking, and filename lookup while preserving `search_generation` isolation and `failed_files` behavior. |
| `tests/test_tier1_retrieval_upgrades.py` | `TestTier1RetrievalUpgrades` | 5 focused tests covering CamelCase vs. alphanumeric IDs, `search_generation` isolation in BM25F, filename-only candidate entry, ASCII/generation-safe fuzzy rewriting, and semantic query propagation. | Guards all Round 3 invariants offline without touching live databases. |

### C. Official `evals.eval_retrieval` Before → After (Round 3)

**Laptop Dataset (`40` queries: `36` positive, `4` negative — live `search.db` read-only):**

| Version | Hit@1 | Hit@3 | Hit@5 | Rec@3 | Rec@5 | Prec@5 | MRR@5 | NDCG@5 | Neg Max | Med / p95 ms |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Baseline RRF | 0.944 | 0.972 | 1.000 | 0.870 | 0.912 | 0.300 | 0.965 | 0.908 | 0.0000 | 82.0 / 105.2 |
| **Round 3 (`hybrid`)** | **1.000** | **1.000** | **1.000** | **0.903** | **0.937** | **0.322** | **1.000** | **0.940** | **0.0000** | **57.6 / 99.5** |

Category deltas (`Hit@1 / Recall@5 / MRR@5 / NDCG@5`):
- `typo_noisy`: `0.60 / 0.80 / 0.75 / 0.74` → **`1.00 / 0.87 / 1.00 / 0.89`**
- `multi_doc`: `1.00 / 0.69 / 1.00 / 0.71` → **`1.00 / 0.75 / 1.00 / 0.77`**
- `semantic_paraphrase`: `1.00 / 0.95 / 1.00 / 0.98` → **`1.00 / 1.00 / 1.00 / 1.00`**
- `filename_short`: `1.00 / 1.00 / 1.00 / 0.97` → **`1.00 / 1.00 / 1.00 / 0.98`**
- `exact_id`: `1.00 / 0.88 / 1.00 / 0.97` → **`1.00 / 0.88 / 1.00 / 0.97`** (preserved)

**Synthetic Golden Corpus (`42` queries: `38` positive, `4` negative — isolated temp DB):**

| Version | Hit@1 | Rec@3 | Rec@5 | Prec@5 | MRR@5 | NDCG@5 | Multi-doc NDCG@5 | Neg Max |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Baseline RRF | 1.000 | 0.991 | 1.000 | 0.258 | 1.000 | 0.989 | 0.932 | 0.0164 |
| **Round 3 (`hybrid`)** | **1.000** | **0.991** | **1.000** | **0.258** | **1.000** | **0.994** | **0.962** | **0.0164** |

### D. Remaining / Next Candidates (Require Re-Index — Evaluated in Round 4)

1. **Token-aware chunking** — tested in Round 4 and **rejected** (`CHUNK_SIZE = 4` stayed sharper; see below).
2. **PDF Unicode NFKC ligature folding** — tested in Round 4 and **kept**.
3. **Section-heading / breadcrumb context** — tested in Round 4 and **rejected** (`#`/DOCX heading prefixing slightly lowered `40q` and `ligature` NDCG@5).

---

## 8. Round 4 — Deep Tier-2 Audit, Isolated Ablations & Windows 11 Built-in OCR (`2026-12-31`)

Before editing any code, ran a read-only audit across all `126` indexed files (`94` PDFs) using the exact `all-MiniLM-L6-v2` WordPiece tokenizer:
- **Truncation (> 256 WordPiece tokens):** `183 / 1,439` chunks (`12.7%`) across `30 / 126` docs (`23.8%`); `p50=110`, `p90=289`, `p95=430`, `max=13,509`.
- **Unicode ligatures in live `bm25_postings`:** `11` broken terms across `5 / 94` PDFs (e.g., `ﬁ`, `ﬂ`, `ﬀ` preventing exact matches on common words like *confirm*, *certificate*, *workflow*, *file*, *staff*).
- **Low-text image PDFs (`< 40` tokens + embedded images):** `27 / 94` PDFs (mostly certificates/badges whose text lives inside images).
- **PDF line-break hyphens:** `6 / 94` PDFs (`25` breaks total — minor).
- **Repeated PDF headers/footers (`>= 60%` of pages):** `3 / 94` PDFs — **skipped** (low payoff vs. risk of deleting real content).
- **Markdown `#` headings:** `9 / 9` `.md` files; `1,316 / 1,439` chunks (`91.5%`) have `chunk_index > 0`.

Expanded the git-ignored laptop eval (`evals/user_golden_dataset.json`) from `40` to **`51` queries** (`47` positive + `4` negative) by adding `3` deep-truncated queries (facts past token `256`), `3` ligature queries, and `5` OCR image-only PDF queries (text visible only inside images, absent from filenames).

### A. Isolated Single-Variable Ablation Results (Temp SQLite + LanceDB — Live DB Untouched)

| Variant | Chunks | `Tr>256` | DB MB | 40q H@1 / NDCG@5 | 51q H@1 / NDCG@5 | Deep ND | Lig ND | OCR H@1 / ND | Neg Max | Decision |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| Baseline (Round 3) | 1,446 | 183 | 2.3 | 1.000 / 0.940 | 0.872 / 0.856 | 1.000 | 0.437 | 0.200 / 0.412 | 0.000 | Baseline |
| **`NFKC` Unicode normalization** | 1,446 | 183 | 2.3 | **1.000 / 0.940** | 0.872 / **0.869** | 1.000 | **0.647** | 0.200 / 0.412 | **0.000** | **Kept** |
| Token-capped chunking (`200` WP tokens, `32` overlap) | 1,356 | 0 | 2.2 | 0.944 / 0.939 | 0.830 / 0.845 | 1.000 | 0.465 | 0.200 / 0.300 | 0.000 | **Rejected** — merging small 4-sentence chunks into 200-token blocks diluted focused certs & short docs |
| Markdown `#` / DOCX heading prefix | 1,582 | 157 | 2.3 | 0.972 / 0.934 | 0.872 / 0.848 | 1.000 | 0.395 | 0.200 / 0.412 | 0.000 | **Rejected** — regressed `40q` and `ligature` NDCG@5 |
| **Windows 11 built-in OCR fallback** | 1,502 | 198 | 2.4 | **1.000 / 0.951** | **0.936 / 0.911** | 1.000 | 0.437 | **0.800 / 0.851** | **0.000** | **Kept** — `47` pages → `34,224` new chars in `36.2 s` (`~0.77 s/page`), zero extra deps/RAM |
| All 4 combined | 1,531 | 0 | 2.3 | 0.972 / 0.946 | 0.894 / 0.901 | 1.000 | 0.619 | 0.400 / 0.683 | 0.000 | **Not used** — dragged down by chunking + headings |

*(Note: A future follow-up worth testing later is **split-only-when-oversized** — keeping `CHUNK_SIZE = 4` for crisp short chunks and splitting only chunks exceeding `~240` WordPiece tokens — rather than merging small chunks together.)*

### B. Production Code Changes (Round 4)

| File | Symbol / Constant | What Changed | Why |
|---|---|---|---|
| `app/config.py` | `TEXT_NFKC_NORMALIZE = True`, `PDF_OCR_ENABLED = True`, `PDF_OCR_MIN_CHARS = 200`, `PDF_OCR_MAX_PAGES = 10`, `PDF_OCR_RENDER_WIDTH = 1800`, `PDF_OCR_TIMEOUT_SECONDS = 30` | Added centralized switches (1-line rollback for either feature). | Keep indexing bounded and rollback trivial. |
| `app/Extractor/extraction.py` | `extraction()` | Applies `unicodedata.normalize("NFKC", text)` across `.pdf`, `.docx`, `.txt`, and `.md`. | Folds PDF ligatures (`ﬁ/ﬂ/ﬀ/ﬃ/ﬄ`) consistently for both BM25 and embeddings. |
| `app/Extractor/pdf_extraction.py` | `ocr_pdf_pages_windows()`, `extract_pdf()` | Falls back to offline Windows 11 WinRT OCR (`Windows.Data.Pdf.PdfDocument` + `Windows.Media.Ocr.OcrEngine`) **only** when a PDF page has `< 200` extracted chars and embedded images (capped at `10` pages, `30 s` timeout). Passes file paths via UTF-8 JSON temp file (no string interpolation) with `CREATE_NO_WINDOW` (no console flash) and degrades gracefully on failure. | Zero pip installs, zero downloaded models, zero idle RAM, `0 ms` overhead on normal text PDFs. |
| `app/core/index_manager.py` | `_extract_leading_text()` | Applies `NFKC` on `.txt`/`.md`/`.docx`/`.pdf` and invokes `ocr_pdf_pages_windows()` for low-text image PDF pages during `RENAME_FIRST_CHUNK` reconstruction. | Keeps rename chunk-0 reconstruction consistent with full indexing. |
| `tests/test_tier2_nfkc_and_ocr.py` | `TestTier2NfkcAndOcr` | 5 focused tests covering NFKC folding, leading-text parity, OCR skipping on normal/imageless PDFs, page capping, and graceful fallback. | Offline verification without live DB writes. |

### C. Combined Production Verification (`NFKC + Windows OCR + Round 3`, Isolated Temp DB)

- **Original 40q laptop set:** `Hit@1 =` **`1.000`** | `Rec@5 =` **`0.956`** *(vs. `0.912` pre-Round-3)* | `MRR@5 =` **`1.000`** | `NDCG@5 =` **`0.951`** *(vs. `0.908` pre-Round-3)* | `Neg Max =` **`0.0000`**
- **Full 51q laptop set:** `Hit@1 =` **`0.936`** *(vs. `0.872`)* | `Rec@5 =` **`0.943`** | `MRR@5 =` **`0.956`** | `NDCG@5 =` **`0.924`** *(vs. `0.856`)* | `Neg Max =` **`0.0000`**
- Category highlights: `deep_truncated` `1.000 / 1.000`, `ocr_image_pdf` **`0.800 / 0.851`** *(vs. `0.200 / 0.412`)*, `ligature` `NDCG@5 =` **`0.647`** *(vs. `0.437`)*, `typo_noisy` **`1.000 / 0.950`**, `multi_doc` **`1.000 / 0.809`**.
- **Chunks:** `1,451` | **Isolated full rebuild (including per-PDF Windows OCR):** `214.5 s`.
- **Unit & regression tests:** `27/27 OK` (`4.247 s`).
- **Live index note:** Live `search.db` was **not** overwritten while the background daemon holds the ownership lock. Run a clean rebuild (after **Stop Engine & Quit**) to apply `NFKC` + Windows OCR to already-indexed PDFs on disk.

---

## 9. Full Leave-One-Out Audit — All Changes from Rounds 1–4 (`2026-12-31`)

Re-tested **every** midnight and Round 3–4 retrieval change one-at-a-time (`CURRENT_ALL_ON` minus one switch) plus the original pre-Round-1 baseline (`OLD_IDX+OLD_SEARCH`) in isolated temp indexes on both the `51`-query laptop dataset and `42`-query synthetic golden corpus.

| Config | 51q H@1 / R@5 / ND@5 / NegMx | 40q H@1 / ND@5 | Synth H@1 / ND@5 / NegMn | Verdict |
|---|---|---|---|---|
| **`CURRENT_ALL_ON`** | **`0.936 / 0.943 / 0.924 / 0.000`** | **`1.000 / 0.951`** | **`1.000 / 0.994 / 0.0041`** | **Best overall — keep all** |
| Minus R1 cosine gate (`0.36 → 0.0`) | `0.936 / 0.928 / 0.911 / 0.033` | `1.000 / 0.948` | `0.921 / 0.962 / 0.0318` | **Keep** (hurts both + negatives) |
| Minus R1 doc-level RRF (`chunk_rrf`, no BM25F) | `0.830 / 0.920 / 0.872 / 0.016` | `0.861 / 0.873` | `1.000 / 0.988 / 0.0164` | **Keep** (vs. `minus_R3_bm25f`: cleaner negatives & typos) |
| Minus R2 BM25 fuzzy fallback | `0.872 / 0.900 / 0.877 / 0.000` | `0.917 / 0.889` | `1.000 / 0.994 / 0.0041` | **Keep** (`Typo H@1: 1.00 → 0.40`) |
| Minus R2 multi-term chunk gate (`2 → 1`) | `0.936 / 0.954 / 0.929 / 0.016` | `1.000 / 0.951` | `1.000 / 0.994 / 0.0164` | **Keep** (slight recall gain only by leaking negatives: `0.000→0.016` laptop, `4×` worse synth) |
| Minus R3 fuzzy → semantic rewrite | `0.915 / 0.936 / 0.910 / 0.000` | `0.972 / 0.933` | `1.000 / 0.994 / 0.0041` | **Keep** (`Typo H@1: 1.00 → 0.80`) |
| Minus R3 BM25F (`0.0`, no fn) | `0.809 / 0.908 / 0.869 / 0.000` | `0.806 / 0.861` | `1.000 / 0.988 / 0.0041` | **Keep** (biggest search-time win) |
| Swap R3 BM25F → old `0.004` boost | `0.872 / 0.920 / 0.897 / 0.000` | `0.917 / 0.907` | `1.000 / 0.989 / 0.0041` | **Keep BM25F** (beats old boost across every metric) |
| Minus R4 `NFKC` + Windows OCR | `0.872 / 0.881 / 0.856 / 0.000` | `1.000 / 0.940` | n/a | **Keep** (`Ocr H@1: 0.80→0.20`, `Lig ND: 0.65→0.44`) |
| **`OLD_IDX+OLD_SEARCH` (Day 1)** | `0.702 / 0.780 / 0.733 / 0.032` | `0.833 / 0.837` | `1.000 / 0.987 / 0.0240` | **Baseline (+0.234 51q H@1 / +0.191 ND@5 gain today)** |

**Conclusion:** Nothing needed to be rolled back — every active retrieval setting from Rounds 1–4 is validated against its older version.

