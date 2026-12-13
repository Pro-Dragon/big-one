# How LanceDB Works in Big-one

This document explains how `SemanticSearch` (`app/search_methods/semantic_search.py`) uses **LanceDB** (`cache/lancedb/file_vectors.lance`), what files it creates on disk, and why there are multiple files.

---

## 1. Core Concept: Append-Only Fragments + Versioning

Unlike a single mutable `.npy` array or SQLite file that gets rewritten in place, LanceDB stores tables in the **Lance columnar format** using **immutable fragments** and **MVCC version manifests**:

- Every write (`table.add(...)`) creates a **new fragment file** instead of modifying existing data files.
- Every commit records a **transaction** and a new **version manifest** pointing to the active set of fragments.
- Every delete (`table.delete(...)`) writes a small **deletion tombstone** instead of rewriting big vector files on disk.

This makes incremental inserts and deletes fast, crash-safe (atomic version commits), and usable without a separate database server process.

---

## 2. Table Schema (`file_vectors`)

Configured in `app/search_methods/semantic_search.py`:

| Column | Arrow Type | Purpose |
|---|---|---|
| `vector` | `fixed_size_list<float>[384]` | 384-D `all-MiniLM-L6-v2` chunk embedding |
| `chunk_id` | `int64` | Links vector hits back to `bm25_chunk_stats` / `HybridSearch` RRF |
| `document_id` | `int64` | Links chunks to `doc_info.id` for fast per-file deletion (`document_id = ...`) |

At query time (`semantic_search()`):
1. The query string is embedded into a 384-D `float32` vector.
2. LanceDB scans the active fragments with `.metric("cosine")`.
3. It projects `["chunk_id", "_distance"]` and converts cosine distance (`0` = identical, `1` = orthogonal, `2` = opposite) into cosine similarity via `1.0 - _distance`.

---

## 3. Directory & File Layout on Disk

Under `cache/lancedb/file_vectors.lance/`, LanceDB creates these folders and file types:

### Observed Layout After Rebuilding 1,399 Chunks (`PIPELINE_BATCH = 32`)

| Subdirectory | File Extension | Observed Count | Observed Size | What It Is |
|---|---|---|---|---|
| `data/` | `.lance` | **44** | ~2.19 MB | **Columnar data fragments.** Each `table.add()` call writes one `.lance` file. Because `1,399` chunks were flushed in batches of `32` (`43 × 32 + 23 = 1,399`), there are `44` fragment files. *(The binary-prefixed names prevent hotspotting in object stores.)* |
| `_transactions/` | `.txn` | **45** | ~5.7 KB | **Transaction logs.** One tiny file per write operation (`create_table` + `44` `table.add()` batches). |
| `_versions/` | `.manifest` + `latest_version_hint.json` | **46** (`45` manifests + `1` JSON hint) | ~99.9 KB | **Version snapshots.** Version `1` is the empty table creation, and versions `2..45` correspond to each added batch. Manifest numbers count down from `2^64 - 1` (`18446744073709551615 - version`) so newest versions sort first. `latest_version_hint.json` caches `{"version": 45}`. |

### Additional Folders Created Later (On Demand)

| Subdirectory | Created When | Purpose |
|---|---|---|
| `_deletions/` | `table.delete(...)` is called | Stores small **deletion vectors** (tombstones) marking deleted `chunk_id`/`document_id` rows without rewriting `.lance` data files. |
| `_indices/` | `table.create_index(...)` is called | Stores vector ANN indexes (e.g., IVF-PQ or HNSW). Not needed at ~1.4k chunks because flat SIMD scan is already fast; useful once scaling to tens/hundreds of thousands of chunks. |

---

## 4. Why So Many `.lance` Files — And Compaction

- **During bulk builds:** Every `flush_batch()` creates a new `.lance` fragment, `.txn`, and `.manifest`. Larger batches (or calling `table.optimize()` after a full rebuild) mean fewer files.
- **During live updates later:** Small incremental `add_single()` / `remove_document()` events naturally accumulate small fragments and deletion files over time.
- **Compaction / Cleanup:** `SemanticSearch.optimize()` wraps `table.optimize()`, which `IndexBuild.build_files()` now calls automatically at the end of a full build (`cleanup_older_than=timedelta(seconds=0)`). This compacts all batch fragments into **1 `.lance` file** and trims old `.manifest` / `.txn` files. *(During live background updates later, use a non-zero window such as `timedelta(minutes=5)` so concurrent reads never fail.)*

---

## 5. Batch Sizes: Embedding vs LanceDB Flush

**Rule of thumb:** Changing batch size **never changes the total vector count** — `1 chunk = 1 vector` always (`1,399` chunks always produce `1,399` vectors). Now configured in `app/config.py`:

1. **`EMBEDDING_BATCH_SIZE = 8` (`model.encode(texts, batch_size=8)`):**
   - Controls how many chunks the CPU runs through the transformer per forward pass.
   - If you pass a 512-chunk list with `batch_size=8`, the model processes 8 chunks at a time (`64` CPU passes) and returns one `(512, 384)` array.
   - On CPU, smaller mini-batches (`8–16`) stay inside CPU L2/L3 cache and are faster with lower RAM than larger batches (`64–256`).

2. **`PIPELINE_BATCH = 512` (LanceDB flush size):**
   - Controls how many vectors are accumulated before calling `table.add(...)`.
   - Flushing at `8` still produces `1,399` total vectors, but creates `175` `.lance` fragment files and bloats `_versions/` manifests quadratically (`O(batches²)`).
   - Flushing at `512` sits at the sweet spot: ~10× faster LanceDB writes and ~72× smaller `_versions/` manifests than `32`, while keeping RAM bounded and crash-recovery granularity small.

### Measured Benchmarks on Local Hardware

**CPU `SentenceTransformer.encode()` sweep (512 chunks, `all-MiniLM-L6-v2`):**

| `batch_size` | Time | Throughput | Process RSS |
|---:|---:|---:|---:|
| **8** | **5.216 s** | **98.2 chunks/s** | **566.6 MB** |
| **16** | **5.483 s** | **93.4 chunks/s** | **575.7 MB** |
| 32 | 6.049 s | 84.6 chunks/s | 641.7 MB |
| 64 | 6.372 s | 80.4 chunks/s | 684.6 MB |
| 128 | 6.591 s | 77.7 chunks/s | 585.5 MB |
| 256 | 6.262 s | 81.8 chunks/s | 745.7 MB |

**LanceDB `table.add()` flush sweep (2,048 × 384-D vectors):**

| `flush_size` | Write Time | `.lance` Files | `_versions/` Size | Total Size |
|---:|---:|---:|---:|---:|
| 32 | 0.786 s | 64 | 198,875 B | 3,423,619 B |
| 128 | 0.180 s | 16 | 17,917 B | 3,198,901 B |
| 256 | 0.127 s | 8 | 6,446 B | 3,173,318 B |
| **512** | **0.079 s** | **4** | **2,760 B** | **3,160,364 B** |
| 1024 | 0.065 s | 2 | 1,423 B | 3,154,197 B |

