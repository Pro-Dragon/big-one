# Big-one Performance & Benchmarks

**Last Updated:** 2026-12-30  
**Latest Live Corpus (`2026-12-30`):** `2,050` indexed docs (`D:\`, gen `8/8`) → `40,882` chunks, `2,341,539` BM25 postings *(uncompacted incremental fragments)*  
**Prior Baseline (`2026-11-30`):** `114` indexed files (`.pdf`: 81, `.txt`: 16, `.md`: 5, `.docx`: 2) → `1,399` chunks *(compacted)*  
**Hardware / Runtime:** Windows 11 (x64), Python 3.14, CPU inference (`all-MiniLM-L6-v2`, `384`-D float32 vectors), Tauri v2 + WebView2 (`159.0.4402.78`), Rust `1.101.0`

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

---

## 7. Live V1 Two-Process Benchmarks (2026-12-30 — Tauri v2 + Named Pipe + `D:\` Corpus)

Measured non-destructively against the live two-process desktop stack (`pythonw.exe` daemon owning the single `all-MiniLM-L6-v2` model + `big-one-ui.exe` Tauri v2 React client over `\\.\pipe\BigOneControl-9b0ed6209db39fbf`).

> **Important corpus caveat:** `selected_root` was set to the entire **`D:\` drive** (`16,318` dirs, `875,172` files scanned to find `2,060` supported files, including `D:\Antigravity IDE\...\ThirdPartyNotices.txt`). These numbers capture real uncompacted incremental-recovery conditions.

### A. Disk Footprint (`2,050` Docs / `40,882` Chunks — ~29× Baseline)

| Artifact | Size | Details |
|---|---:|---|
| **`big-one-ui.exe`** *(Tauri v2 release)* | **9.44 MB** | Standalone offline binary embedding `ui/dist/` (`252.8 kB` JS / `4.8 kB` CSS) |
| **`search.db` (+WAL/SHM)** | **135.33 MB** | `2,050` docs, `40,882` chunks, **`2,341,539` BM25 postings** *(unvacuumed)* |
| **`cache/lancedb/`** | **258.37 MB** | **`6,533` files total** — see fragmentation breakdown below |

#### LanceDB Fragmentation Finding (Major Optimization Opportunity)
| Subdirectory | Files | Size | Share |
|---|---:|---:|---:|
| `data/` *(actual 384-D vectors)* | 2,174 | **68.10 MB** | 26.4% |
| `_versions/` *(manifest snapshots)* | 2,180 | **190.01 MB** | **73.5%** |
| `_transactions/` | 2,179 | 0.26 MB | 0.1% |

Incremental per-document commits inside `IndexingWorker` create 1 fragment + 1 manifest version per write, inflating LanceDB **3.8×** (`258.37 MB` vs `~68 MB` data) because `table.optimize()` is not yet triggered automatically after large reconciliation/recovery batches.

### B. Real Memory Usage (`RSS` vs `USS` vs `Private` Commit)

Measured while `model_loaded=True`, `docs=2,050`, `chunks=40,882`, `2,174` uncompacted LanceDB fragments (note: Windows had paged much of the daemon's idle working set out to disk, which is why `RSS` was far below `Private`):

| Process | Count | `RSS` | `USS` *(Unique)* | `Private` Commit |
|---|---:|---:|---:|---:|
| **Python Daemon** (`pythonw.exe`, model loaded) | 1 | 35.5 MB | 28.4 MB | **1,574.3 MB** |
| **Tauri Rust Host** (`big-one-ui.exe`) | 1 | 8.6 MB | **2.6 MB** | **7.6 MB** |
| **WebView2 Children** (`msedgewebview2.exe`) | 6 | 153.9 MB | **63.1 MB** | **203.1 MB** |
| **Total GUI** *(Tauri + WebView2)* | 7 | 162.5 MB | **65.8 MB** | **210.8 MB** |
| **Total App** *(GUI + Daemon)* | 8 | 198.1 MB | 94.2 MB | **1,785.1 MB** |

*(Earlier cold idle measurement before model load on an empty temp DB: `216.9 MB` RSS daemon; Tauri host `32.3 MB` RSS; WebView2 6 procs `340.0 MB` summed RSS prior to Windows working-set trimming.)*

### C. Named Pipe RPC Latency (`20×` per op, live load)

| Operation | Min | Median | p95 | Max | Notes |
|---|---:|---:|---:|---:|---|
| `connect` *(10×)* | 0.47 ms | 70.84 ms | 143.91 ms | 143.91 ms | Initial connect was `0.40 ms`; contention while `reconcile_active=True` |
| `hello` | 0.41 ms | **1.91 ms** | 56.51 ms | 60.03 ms | Lock-free |
| `ping` | 0.40 ms | **1.27 ms** | 69.78 ms | 10,023.23 ms | Max spike coincided with heavy Windows paging |
| `status` | 54.07 ms | **73.46 ms** | 558.53 ms | 2,629.92 ms | Queries `get_all_documents(2,050)` + LanceDB `count()` across 2,174 fragments |
| `root_show` | 0.72 ms | **1.59 ms** | 2.39 ms | 2.90 ms | Fast SQLite state read |
| `failed_list` | 0.42 ms | **0.79 ms** | 1.14 ms | 1.17 ms | Fast SQLite read |
| `journal_history (50)` | 2.43 ms | **3.99 ms** | 4.91 ms | 5.34 ms | Read-only SQLite |

*(Before the `background.py` lock-free startup snapshot fix, `status` blocked for **`68,047.5 ms`** during the initial `D:\` startup scan while `hello` returned in `2.8 ms` and `root_show` in `4.7 ms`.)*

### D. Search Component Latency (`40,882` Chunks, Uncompacted)

| Component | Samples | Min | Median | p95 | Max |
|---|---:|---:|---:|---:|---:|
| **SQLite BM25** *(read-only, `2.34M` postings)* | 15× | 5.94 ms | **9.58 ms** | 90.32 ms | 95.28 ms |
| **LanceDB vector search** *(unindexed, `2,174` fragments, dummy 384-D vector)* | 10× | 266.01 ms | **525.16 ms** | 555.06 ms | 869.06 ms |

- **End-to-end live hybrid `search` RPC:** *Pending re-run* — the live daemon closed the pipe (`ERROR_NO_DATA = 232`) before the `search` RPC loop completed after paging spiked `ping` to `10.0 s` (`Private = 1.54 GB`).

### E. Startup, Scan & Live Indexing Throughput (Measured 2026-12-30)

| Phase | Measured | Notes |
|---|---|---|
| **Cold `pythonw.exe` → Named Pipe ready** *(empty temp DB)* | **10.46 s** | Import of `app.monitoring.background` alone measured **`7.05 s`** |
| **Cold `all-MiniLM-L6-v2` model load** | **20.61 s** | Lazy-loaded on first embed/search (`526.97 MB` RAM delta reported) |
| **Bare `os.walk('D:\\')`** *(internal exclusions applied)* | **9.95 s** | `16,318` dirs, `875,172` files → `2,060` supported, `1,169` excluded dirs skipped |
| **Full startup reconcile on `D:\`** | **~68 s** | Includes per-entry `lstat` / reparse-point / file-ID checks + Watchdog setup |
| **Live single-file CPU chunk encoding** *(`ThirdPartyNotices.txt`)* | **~28 chunks/s** | Measured `376 → 432` chunks in `2.0 s` (`572` chunks total; `1,798`-chunk file ≈ `~64 s`) |
| **Two-process daemon-kill → Tauri auto-exit** | **1.65 s** | `OpenProcess(SYNCHRONIZE)` / `WaitForSingleObject` + `1.5 s` notice (`exit code 0`) |

### F. One-Shot LanceDB Compaction Results (`2026-12-31`, `40,888` Chunks)

Executed offline after graceful daemon shutdown (`recover_operation_journal()` → `repair_consistency()` → `optimize(cleanup_older_than=0)`):
- **Journal recovery:** `0` rolled back, `0` rolled forward (`6.15 s` combined with consistency repair).
- **Consistency repair:** `0` orphan docs, `0` incomplete docs, `0` extra chunks *(index was already 100% consistent)*.
- **Optimize runtime:** **`8.93 s`**; live vector count preserved **`40,888 → 40,888`**.

| Metric | Before Optimize | After Optimize | Change |
|---|---:|---:|---:|
| **`data/`** | 2,175 files (**68.12 MB**) | **1 file** (**59.98 MB**) | **2,175 → 1** (−11.9%) |
| **`_versions/`** | 2,182 files (**190.34 MB**) | **2 files** (**0.16 MB**) | **−99.9%** |
| **`_transactions/`** | 2,181 files (**0.26 MB**) | **1 file** (**0.16 MB**) | **−99.95%** |
| **Total `cache/lancedb/`** | 6,538 files (**258.72 MB**) | **4 files** (**60.31 MB**) | **−76.7% (`198.41 MB` freed)** |
| **Vector search (10×, warm, unindexed)** | min `201.97 ms` / med **`222.24 ms`** / max `338.93 ms` | min `77.63 ms` / med **`85.91 ms`** / max `113.84 ms` | **2.6× faster** *(6.1× vs. `525 ms` paged run)* |

### G. Remaining Actionable Optimization Targets
1. **Automate periodic / post-recovery `table.optimize()`** so incremental `IndexingWorker` commits don't re-accumulate thousands of fragments and `_versions/` manifests.
2. **Avoid full-drive monitoring / expand dev-folder exclusions** (`target`, `.cargo`, `.rustup`, IDE install dirs) so startup doesn't walk `875k` non-document files.
3. **Cache `doc_count` / `vector_chunks` in `status()`** (or maintain counters on write) to drop `status` median from `73.5 ms` (`2.6 s` max) to `< 5 ms`.
4. **Re-run end-to-end hybrid `search` RPC benchmark** on the compacted index and on a focused folder (`Documents` / `Downloads`).
5. **ONNX INT8 model quantization** (still pending per `REFACTOR_PLAN.md`) to cut cold model load (`~20.6 s`) and daemon RAM (`527 MB`+ model footprint).

