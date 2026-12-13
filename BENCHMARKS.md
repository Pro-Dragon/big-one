# Big-one Performance & Benchmarks

**Last Updated:** 2026-11-30  
**Corpus Measured:** `114` indexed files (`.pdf`: 81, `.txt`: 16, `.md`: 5, `.docx`: 2) → `1,399` chunks  
**Hardware / Runtime:** Windows (x64), Python 3.14, CPU inference (`all-MiniLM-L6-v2`, `384`-D float32 vectors)

---

## 1. Current State of the Project

### Implemented Architecture & Optimizations
- **Vector Store (LanceDB):** Chunk embeddings moved out of legacy `.npy` / SQLite BLOBs into embedded LanceDB (`cache/lancedb/file_vectors.lance`) storing `(vector, chunk_id, document_id)` with cosine metric.
- **Zero Raw Text Storage:** Removed `doc_chunk_data` and legacy `cache/*.pkl` / `cache/chunk_embeddings.npy`. Files are resolved directly via `bm25_chunk_stats.document_id → doc_info`.
- **Clustered BM25 Storage (`WITHOUT ROWID`):** `bm25_postings` uses `PRIMARY KEY (term, chunk_id) WITHOUT ROWID` with `idx_bm25_postings_chunk(chunk_id)` for fast document deletes (removing the hidden `rowid` table and redundant `idx_bm25_postings_term`).
- **Clean Tokenization:** `punctuation_removal()` strips ASCII punctuation plus Unicode punctuation (`P`), symbol/box-drawing/emoji (`S`), and control/private-use glyphs (`C`) while preserving digits and non-ASCII letters (e.g. Telugu).
- **Decoupled CPU vs Disk Batching (`app/config.py`):**
  - `EMBEDDING_BATCH_SIZE = 8` for CPU-cache-friendly `model.encode()` passes (`1` chunk still = `1` vector).
  - `PIPELINE_BATCH = 512` for LanceDB + SQLite flushes.
  - `SemanticSearch.optimize(cleanup_older_than=timedelta(seconds=0))` runs at the end of `IndexBuild.build_files()` to compact fragments and prune old manifests.
- **Batched Metadata Retrieval:** `retrive_docs()` fetches winning document metadata in a single `WHERE chunk_id IN (...)` query instead of per-chunk SQL round-trips.

### Known Remaining Bottlenecks / Pending Work
- **Cold-start latency & RAM:** Loading PyTorch + `sentence-transformers` takes **~5.7 s** and **~500–555 MB RSS** on CPU (converting to quantized ONNX INT8 per `REFACTOR_PLAN.md` is the next big startup win).
- **Live incremental sync:** `service/` (`BigOneService`) and `app/` are not yet connected via `change_log` + `IndexManager`.
- **Filename-only fallback:** Unsupported extensions and empty/scanned files are currently skipped rather than indexed by filename.

---

## 2. Before vs After Optimization (Full 114-File / 1,399-Chunk Rebuild)

| Metric | Before Optimizations (`PIPELINE_BATCH = 32`, rowid BM25) | Current Optimized State (`PIPELINE_BATCH = 512`, `EMBEDDING_BATCH_SIZE = 8`, `WITHOUT ROWID`, `optimize`) | Change |
|---|---:|---:|---|
| **Full rebuild time** | 71.486 s | **51.410 s** | **−28.1%** (~20 s faster) |
| **SQLite `search.db` size** | 3,903,488 B (3.72 MiB) | **2,179,072 B (2.08 MiB)** | **−44.2%** |
| **BM25 postings rows** | 68,321 | **67,076** | **−1,245** symbol/noise postings |
| **Non-alphanumeric postings** | 1,599 | **330** *(legit non-ASCII text)* | Symbol/bullet noise eliminated |
| **LanceDB `data/`** | 44 files (2,194,895 B) | **1 file** (2,153,655 B) | **44 files → 1** |
| **LanceDB `_versions/`** | 46 files (99,893 B) | **2 files** (732 B) | **−99.3%** |
| **LanceDB `_transactions/`** | 45 files (5,668 B) | **1 file** (386 B) | **−93.2%** |
| **Vector search phase (in rebuild)** | 0.326 s | **0.028 s** | **~11.6× faster** |

---

## 3. Search Query Latency (Current State)

Measured read-only against the compacted `1,399`-chunk index (`search.db` + `cache/lancedb`):

| Operation | Latency | Process RSS | Notes |
|---|---:|---:|---|
| **Cold query** (`"dhanush"`, limit 5) | **5.782 s** | 553.97 MB | Dominated by lazy loading `SentenceTransformer` (`5.736 s` model load) |
| **Warm query #1** (`"python certificate"`, limit 5) | **25.3 ms** | 554.51 MB | BM25 `~3 ms` + LanceDB `~23 ms` + RRF & SQLite lookup |
| **Warm query #2** (`"resume internship"`, limit 5) | **20.7 ms** | 554.55 MB | BM25 `~2 ms` + LanceDB `~19 ms` |

---

## 4. Component Micro-Benchmarks (Local Hardware)

### A. CPU `SentenceTransformer.encode()` Batch Size (512 Chunks)
| `batch_size` | Time | Throughput | Process RSS |
|---:|---:|---:|---:|
| **8** *(active)* | **5.216 s** | **98.2 chunks/s** | **566.6 MB** |
| 16 | 5.483 s | 93.4 chunks/s | 575.7 MB |
| 32 | 6.049 s | 84.6 chunks/s | 641.7 MB |
| 64 | 6.372 s | 80.4 chunks/s | 684.6 MB |
| 128 | 6.591 s | 77.7 chunks/s | 585.5 MB |
| 256 | 6.262 s | 81.8 chunks/s | 745.7 MB |

### B. LanceDB `table.add()` Flush Size (2,048 × 384-D Vectors)
| `flush_size` | Write Time | `.lance` Files | `_versions/` Size | Total Size |
|---:|---:|---:|---:|---:|
| 32 | 0.786 s | 64 | 198,875 B | 3,423,619 B |
| 128 | 0.180 s | 16 | 17,917 B | 3,198,901 B |
| 256 | 0.127 s | 8 | 6,446 B | 3,173,318 B |
| **512** *(active)* | **0.079 s** | **4** | **2,760 B** | **3,160,364 B** |
| 1024 | 0.065 s | 2 | 1,423 B | 3,154,197 B |

### C. SQLite `bm25_postings` Layout (68,321 Legacy Rows)
| Schema | Size | 1,000 Term Lookups | 50 Chunk Deletes |
|---|---:|---:|---:|
| Old (`PK` + redundant `idx_bm25_postings_term`) | 3,788,800 B | 100.7 ms | 140.4 ms |
| `WITHOUT ROWID` only | 1,208,320 B | 83.8 ms | 96.9 ms *(full scan)* |
| **`WITHOUT ROWID` + `idx_bm25_postings_chunk`** *(active)* | **2,330,624 B** | **92.0 ms** | **15.9 ms** *(~9× faster)* |

### D. LanceDB Compaction (`table.optimize`)
Tested on the uncompacted `44`-fragment index (`cleanup_older_than=timedelta(seconds=0)`):
- Execution time: **0.187 s**
- Collapsed `44` `.lance` files → **1**, `46` `_versions/` files (99.9 KB) → **2** (4.2 KB), and `45` `.txn` files → **1**.

---

## 5. Large-Scale Storage Projections (Current Compacted Layout)

Based on the measured current footprint (**~1,558 B/chunk** in `search.db` + **~1,540 B/chunk** in compacted LanceDB = **~3,098 B/chunk total**):

| Scale | `search.db` (SQLite) | `cache/lancedb` (Compacted) | Total Disk Usage |
|---|---:|---:|---:|
| **100,000 chunks** (~8–10k docs) | ~148.5 MiB | ~146.9 MiB | **~295 MiB** |
| **500,000 chunks** (~40–50k docs) | ~742.7 MiB | ~734.4 MiB | **~1.44 GiB** |
| **1,000,000 chunks** (~80–100k docs) | ~1.45 GiB | ~1.43 GiB | **~2.88 GiB** |

*(Note: Once exceeding ~50k–100k chunks, call `table.create_index()` in LanceDB to add an ANN index in `_indices/` so vector queries stay fast without scanning the full dataset.)*

---

## 6. Rebuilding & Verification Commands

**Force full index rebuild (clean + compact + `VACUUM`):**
```powershell
.\.venv\Scripts\python.exe -u -c "import sqlite3; from app.config import SEARCH_DB_PATH; from app.core.index_builder import IndexBuild; from app.search_methods.keyword_search import Bm25Search; from app.search_methods.semantic_search import SemanticSearch; c = sqlite3.connect(SEARCH_DB_PATH); b = IndexBuild(Bm25Search(c), SemanticSearch(), conn=c); b.build_files(rebuild=True); c.execute('VACUUM'); c.close()"
```

**Test suites:**
```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_lancedb_search -v
py -3.14 -m pytest tests/ --ignore=tests/test_usn_reader.py --ignore=tests/test_lancedb_search.py -v
```

