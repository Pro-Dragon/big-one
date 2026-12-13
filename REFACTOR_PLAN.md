# Big-one: Architecture Decisions & Implementation Plan

**Status:** Current Architecture Specification  
**Scope:** Immediate Implementation (This Version)  
**Author:** Big-one Team  

---

## 1. Executive Summary & Core Decisions

For this version of Big-one, we are establishing a clean, 100% offline, privacy-first dual-database architecture:

1. **LanceDB for Embeddings (Included in this version):**
   * **LanceDB** is our embedded, serverless vector database starting **right now**.
   * It completely replaces the flat `.npy` files (`cache/chunk_embeddings.npy`) and the SQLite `chunk_embeddings` table.
   * Runs 100% offline, embedded in-process, with zero server daemons.

2. **SQLite for Metadata & USN Synchronization:**
   * **SQLite (`search.db` & `state.db`)** manages file metadata (`doc_info`), NTFS permanent `file_id` tracking, and USN journal checkpointing.
   * Handles real-time events (`INDEX`, `DELETE`, renames) smoothly.

3. **No Raw Text Chunk Storage (Zero Text Duplication):**
   * We **do not store raw extracted text chunks** in SQLite or LanceDB.
   * The local filesystem remains the **single source of truth**.
   * Eliminates disk bloat and 25% overlap duplication. `search.db` stays tiny (megabytes).

4. **File-First Retrieval (No Raw Snippet Display):**
   * When a search query matches (via LanceDB semantic search or keyword search), the engine retrieves and presents the **matching file** (Title, Path, Extension, Size, Modified Date).
   * Clicking the search result opens the file natively (`os.startfile(path)`).

5. **ONNX Embedding Engine (100% Offline & Pre-Bundled):**
   * Convert `all-MiniLM-L6-v2` to an **ONNX INT8 quantized model (~23 MB)**.
   * Drop heavy PyTorch & `sentence_transformers` dependencies (~1.5 GB to 2 GB) in favor of lightweight `onnxruntime` (~50 MB).
   * Pre-bundle the `.onnx` model inside the app (`models/onnx/`).
   * **Zero internet calls:** The user never needs an internet connection to download model weights from Hugging Face on first launch.

---

## 2. Why This Architecture?

| Component | Responsibility | Why Selected |
| :--- | :--- | :--- |
| **SQLite (`state.db`)** | USN Journal, path resolution, rename tracking | High-speed transactional OLTP for streaming NTFS events. |
| **SQLite (`search.db`)** | `doc_info` (paths, file IDs, sizes, modified times) | Lightweight, single-file, zero setup, crash-proof (WAL). |
| **LanceDB (local)** | Vector embeddings storage & similarity search | Embedded (no server), fast columnar vector search, supports point updates & deletes without full rewrites. |
| **ONNX Runtime (CPU)** | Offline embedding generation | Pre-bundled (~23 MB), 3× faster CPU inference, zero PyTorch bloat, 100% offline. |
| **Filesystem** | Stores the actual file content | No text duplication in database, saves disk space. |

---

## 3. System Architecture Diagram

```
┌─────────────────────────────────────────────────────────────┐
│                       FILESYSTEM (C:\)                      │
│                (The Single Source of Truth)                 │
└──────────────┬───────────────────────────────┬──────────────┘
               │                               │
               ▼                               ▼
    ┌──────────────────────┐        ┌───────────────────────────────┐
    │  BigOneService       │        │  Big-one App                  │
    │  (Admin Process)     │        │  (User Space)                 │
    │                      │        │                               │
    │  NTFS USN Watcher    │        │  Named Pipe Client            │
    │                      │        │  Text Extraction              │
    │  state.db (SQLite)   │        │                               │
    │  - file_state        │        │  ┌─────────────────────────┐  │
    │  - change_log        │        │  │ ONNX Runtime Engine     │  │
    │  - usn_checkpoint    │        │  │ (Pre-bundled ~23 MB)    │  │
    └──────────────────────┘        │  └───────────┬─────────────┘  │
                                    │              │ embeddings     │
                                    │  ┌───────────▼─────────────┐  │
                                    │  │search.db (SQLite)       │  │
                                    │  │ - doc_info              │  │
                                    │  │ - checkpoint            │  │
                                    │  └───────────┬─────────────┘  │
                                    │              │ file_id        │
                                    │  ┌───────────▼─────────────┐  │
                                    │  │ LanceDB (Embedded)      │  │
                                    │  │ - vectors & file_ids    │  │
                                    │  └─────────────────────────┘  │
                                    └───────────────────────────────┘
```

---

## 4. Database Schemas

### 4.1. SQLite: `search.db`
Stores only file metadata and sync state.

```sql
CREATE TABLE IF NOT EXISTS doc_info (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER UNIQUE,         -- Permanent NTFS file reference number
    title TEXT NOT NULL,            -- Filename (e.g., "report.pdf")
    path TEXT UNIQUE NOT NULL,       -- Full path (e.g., "C:\Users\...\report.pdf")
    extension TEXT,                 -- e.g., ".pdf"
    size INTEGER,                   -- File size in bytes
    modified_time REAL              -- Last modified timestamp
);

CREATE TABLE IF NOT EXISTS app_checkpoint (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_usn INTEGER NOT NULL DEFAULT 0
);
```

> **Removed:** `doc_chunk_data` is deprecated/removed. No raw text is stored.

---

### 4.2. LanceDB Table Schema: `file_vectors`
Stores vector embeddings linked to `file_id`:

```python
import pyarrow as pa

vector_schema = pa.schema([
    pa.field("vector", pa.list_(pa.float32(), 384)),  # Embedding dimension
    pa.field("file_id", pa.int64()),                  # Links directly to doc_info.file_id
    pa.field("chunk_id", pa.int64()),                 # Chunk sequential ID
])
```

* **No text column:** LanceDB only holds the vector and the IDs.
* **Point Deletions / Updates:**
  When a file is modified or deleted via USN:
  ```python
  tbl.delete(f"file_id = {file_id}")
  ```

---

## 5. ONNX Embedding Engine (100% Offline)

### 5.1. Why Convert to ONNX?
* **Zero Hugging Face Downloads:** Standard `sentence-transformers` tries to connect to the Hugging Face Hub on first run. Pre-bundling the ONNX model files guarantees **zero network requests forever**.
* **Massive Dependency Reduction:** Eliminates PyTorch (~1.5–2 GB installation size). Replaced by `onnxruntime` (~50 MB) + `tokenizers` (~10 MB).
* **CPU Speed:** ONNX Runtime utilizes optimized INT8 SIMD instructions on modern x86/x64 CPUs, generating embeddings **2× to 3× faster** than PyTorch CPU.

### 5.2. Bundled Folder Structure
```
Big-one/
├── models/
│   ├── onnx/
│   │   ├── model_quantized.onnx    # Quantized INT8 model (~23 MB)
│   │   ├── tokenizer.json          # Fast tokenizer configuration
│   │   └── special_tokens_map.json
│   └── model_loader.py             # Loads the local ONNX session
```

### 5.3. Conversion Steps (Run Once During Dev)
To convert and quantize `all-MiniLM-L6-v2`:
```bash
# 1. Install conversion tool
pip install optimum[onnxruntime]

# 2. Export and quantize model to models/onnx/
optimum-cli export onnx --model sentence-transformers/all-MiniLM-L6-v2 --optimize O3 --device cpu models/onnx/
```

### 5.4. Loading with ONNX Runtime (`models/model_loader.py`)
```python
import onnxruntime as ort
from tokenizers import Tokenizer
import numpy as np

class OnnxEmbeddingModel:
    def __init__(self, model_dir="models/onnx"):
        self.session = ort.InferenceSession(
            f"{model_dir}/model_quantized.onnx",
            providers=["CPUExecutionProvider"]
        )
        self.tokenizer = Tokenizer.from_file(f"{model_dir}/tokenizer.json")

    def encode(self, texts: list[str]) -> np.ndarray:
        # 1. Tokenize texts
        encoded = self.tokenizer.encode_batch(texts)
        input_ids = np.array([e.ids for e in encoded], dtype=np.int64)
        attention_mask = np.array([e.attention_mask for e in encoded], dtype=np.int64)

        # 2. Run ONNX inference
        outputs = self.session.run(None, {
            "input_ids": input_ids,
            "attention_mask": attention_mask
        })

        # 3. Mean Pooling & Normalize
        token_embeddings = outputs[0]  # shape: (batch_size, seq_len, 384)
        input_mask_expanded = np.expand_dims(attention_mask, -1).astype(float)
        sum_embeddings = np.sum(token_embeddings * input_mask_expanded, axis=1)
        sum_mask = np.clip(input_mask_expanded.sum(axis=1), a_min=1e-9, a_max=None)
        embeddings = sum_embeddings / sum_mask

        # L2 Normalize
        norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
        return embeddings / np.clip(norms, a_min=1e-12, a_max=None)
```

---

## 6. Search & Retrieval Pipeline

```
User Query: "Quarterly Revenue"
         │
         ▼
ONNX Runtime Engine
   • Generates 384-d query vector in ~5ms (CPU)
         │
         ▼
LanceDB Vector Search
   • tbl.search(query_vec).metric("cosine").limit(10).to_list()
   • Returns top matched [file_id, score]
         │
         ▼
SQLite Lookup (`search.db`)
   • Query doc_info by matched file_ids
   • SELECT title, path, extension, size, modified_time
     FROM doc_info WHERE file_id IN (...)
         │
         ▼
Display File Cards in UI
   ┌───────────────────────────────────────────┐
   │ 📄 Quarterly_Report_2024.pdf               │
   │    C:\Users\Dhanush\Documents\Reports\... │
   │    Size: 2.4 MB  •  Modified: Yesterday   │
   └───────────────────────────────────────────┘
         │
   (User clicks)
         ▼
   os.startfile(path)
```

---

## 7. Implementation Checklist

- [ ] **1. Convert Model to ONNX:**
  - Export `all-MiniLM-L6-v2` to ONNX and quantize to INT8 (~23 MB).
  - Store model artifacts directly in `models/onnx/`.
  - Rewrite `models/model_loader.py` to use `onnxruntime` + `tokenizers` (removing PyTorch).
- [ ] **2. Install & Setup LanceDB:**
  - Add `lancedb` and `onnxruntime` to dependencies.
  - Remove `torch` and `sentence-transformers` from requirements.
  - Initialize local LanceDB directory (`cache/lancedb` or `data/lancedb`).
- [ ] **3. Refactor Semantic Search (`semantic_search.py`):**
  - Replace SQLite `chunk_embeddings` and `chunk_embeddings.npy` with LanceDB table.
  - Implement `add_batch()`, `delete_file(file_id)`, and `search(query_vec, limit)` with `.metric("cosine")`.
- [ ] **4. Refactor Index Builder (`index_builder.py`):**
  - Stop saving text to `doc_chunk_data`.
  - Store only file metadata in `doc_info`.
  - Pass embeddings directly to LanceDB with `file_id`.
- [ ] **5. Refactor Retrieval (`retrieval.py`):**
  - Accept `file_id` results from LanceDB.
  - Fetch metadata from `doc_info` and return file cards (no raw text).
- [ ] **6. Clean Up Obsolete Files:**
  - Remove `cache/chunk_embeddings.npy`.
