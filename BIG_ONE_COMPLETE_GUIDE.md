# Big-one — Complete System Architecture & Field Reference

> **Purpose:** Single authoritative reference explaining every active feature, workflow, component, class, enum, dataclass field, database table/column/index, config constant, lock rule, state machine, crash-recovery rule, CLI flag, and test suite in **Big-one** (V1 user-mode architecture).
>
> **Workspace:** `d:\Personal Projects\Big-one` | **Platform:** Windows 11, Python 3.14+ (`uv` / `.venv`) | **Active Entrypoint:** `python -m app.monitoring`

---

## Table of Contents

1. [What Big-one Is & Features Provided](#1-what-big-one-is--features-provided)
2. [Active vs. Archived Repository Map](#2-active-vs-archived-repository-map)
3. [End-to-End Architecture & State Machines](#3-end-to-end-architecture--state-machines)
4. [Configuration Reference (`app/config.py`)](#4-configuration-reference-appconfigpy)
5. [Persistence Schemas (SQLite, LanceDB, Lock File)](#5-persistence-schemas-sqlite-lancedb-lock-file)
6. [Extraction, Chunking, Models & Search Stack](#6-extraction-chunking-models--search-stack)
7. [Core Indexing, Journal & Search Policy (`app/core/`)](#7-core-indexing-journal--search-policy-appcore)
8. [Monitoring, Desired-State Ledger & Recovery (`app/monitoring/`)](#8-monitoring-desired-state-ledger--recovery-appmonitoring)
9. [Concurrency, Lock Ordering & Consistency Guarantees](#9-concurrency-lock-ordering--consistency-guarantees)
10. [Real-World Edge Cases & Failure Handling](#10-real-world-edge-cases--failure-handling)
11. [CLI Commands, Exit Codes & Python API](#11-cli-commands-exit-codes--python-api)
12. [Test Suite Map & Verification Status](#12-test-suite-map--verification-status)
13. [Known Limitations & Deferred Items](#13-known-limitations--deferred-items)
14. [Two-Process Desktop GUI & Named Pipe IPC](#14-two-process-desktop-gui--named-pipe-ipc)
15. [Golden Retrieval Evaluation, Benchmarks & Storage Compaction](#15-golden-retrieval-evaluation-benchmarks--storage-compaction)
16. [Post-Audit Hardening & Bugfix Summary (Batches A–D)](#16-post-audit-hardening--bugfix-summary-batches-ad)

---

## 1. What Big-one Is & Features Provided

Big-one is a **lightweight, offline-first, privacy-first Windows desktop file-search application**. It indexes **one user-selected parent folder** (recursively) without requiring administrator privileges or Windows Services.

### Core Capabilities

| Feature | How It Works |
|---|---|
| **Offline hybrid search** | Combines SQLite Okapi **BM25** lexical search and **LanceDB** 384-dim dense vector search (`all-MiniLM-L6-v2` on CPU) fused via **Reciprocal Rank Fusion (RRF)**, plus exact keyword fallback on `failed_files` names. No raw document text is stored in SQLite or LanceDB. |
| **Supported file types** | `.pdf`, `.docx`, `.txt`, `.md` (case-insensitive). Office temporary lock files beginning with `~$` (e.g., `~$report.docx`) are ignored. |
| **Single fixed parent folder** | Exactly one configured parent directory at a time (may be a local drive root such as `C:\`). Relocating or replacing it goes through the explicit root-recovery state machine. |
| **Live user-mode monitoring** | `watchdog` (`WindowsApiEmitter` / `ReadDirectoryChangesW`) watches the root recursively, protected by `_SafeWindowsApiEmitter` against read errors and buffer overflows. |
| **Path-based desired-state ledger** | In-memory ledger keyed by `(root_generation, normalized_path_key)`. Guarantees **at most 1 active `PROCESSING` attempt and 1 queued entry** per path. **Zero fixed-time debouncing** on ordinary events. |
| **Single indexing worker** | One daemon thread (`BigOneIndexingWorker`) handles reconciliation, directory expansions, and live ledger entries sequentially. Watchdog never blocks on extraction, embedding, LanceDB, or SQLite. |
| **TOCTOU / stale-result protection** | Two-phase leaf-lock `committing` fence + high-precision in-memory `(st_size, st_mtime_ns)` re-stat before SQLite commit. Obsolete attempts roll back staged vectors without publishing stale content. |
| **Smart rename & move reuse** | Same stem + same ext + matching metadata + verified `(volume_id, file_id)` → metadata-only SQLite update (`0` embeddings). Changed stem + same ext + matching metadata + verified `(volume_id, file_id)` → regenerates **only chunk 0** under a brand-new `staged_doc_id` with bounded-memory batched tail vector copying (`1` embedding). Otherwise full re-index. |
| **Coordinated moves & directory expansion** | File moves link source & destination via `move_id`. Directory deletes/creates/moves expand in batches into the per-file ledger tagged with `(origin_dir_key, origin_dir_seq)` so newer directory events eagerly and lazily invalidate obsolete children. |
| **Durable crash-recovery journal** | SQLite `operation_journal` (`WAL`, `synchronous=FULL`, `BEGIN IMMEDIATE`) tracks `PREPARED` → `VECTORS_STAGED` → `SQLITE_COMMITTED` → `DONE` / `ROLLED_BACK`. Every `INDEX_REPLACE` and `RENAME_FIRST_CHUNK` uses a unique `staged_doc_id` and high-water-mark IDs across SQLite, journal, and LanceDB. |
| **Zero-gap startup reconciliation** | Captures `baseline_seq` **before** starting Watchdog, keeps live-event dispatch `HELD` while Watchdog captures live events into the ledger, runs full reconciliation + worker execution + dirty/overflow follow-ups, then releases live dispatch. **No automatic periodic full reconciliation.** |
| **Cross-path reconciliation move resolution** | Evaluates source `A` and destination `B` independently against `baseline_seq` so a live `CREATE` at `A` never discards an original moved document at `B`. |
| **Safe root & index recovery** | Distinguishes `TEMPORARILY_UNAVAILABLE` (e.g., unplugged USB/ACL error) from `RECOVERY_REQUIRED` (deleted/volume mismatch). Disables search and drains active searches (`InFlightSearchGate`) before destructive cleanup. Preserves old index until new-root scan finishes cleanly. |
| **Resilient per-file error handling** | Inaccessible/locked files retry with backoff, then transition to `exhausted = True` / `desired_state = UNKNOWN` and persist to `failed_files` without deleting existing docs or deadlocking startup. Unparseable/corrupt individual files log to `failed_files` and do not deadlock root recovery (only `sqlite3.Error` marks a cycle fatal). |
| **Single-owner process lock** | Non-blocking OS byte-range lock (`msvcrt.locking` on Windows) at `<canonical_db>.monitor.lock` released automatically by the OS on crash/exit. Read-only CLI commands (`status`, `search`, `root show`, `failed`) run safely while the daemon is active. |
| **Optional Windows logon startup** | Per-user Task Scheduler (`schtasks.exe`, `/SC ONLOGON`, `/RL LIMITED`, prefers `pythonw.exe` in `.venv`). |

---

## 2. Active vs. Archived Repository Map

### Active V1 System

| Path | Role |
|---|---|
| `app/config.py` | Central configuration constants. |
| `app/Extractor/{extraction,pdf_extraction,docx_extraction,text_extraction}.py` | Text extraction for `.pdf`, `.docx`, `.txt`, `.md`. |
| `app/chunking/sentence_chunking.py` | Sliding-window sentence chunker. |
| `app/lib/{load_data.py,stop_words.txt}` | Stop-word loader and word list. |
| `models/model_loader.py` | Offline CPU `SentenceTransformer("all-MiniLM-L6-v2")` loader. |
| `app/search_methods/keyword_search.py` | `Bm25Search` (SQLite Okapi BM25, no raw text stored). |
| `app/search_methods/semantic_search.py` | `SemanticSearch` (LanceDB `file_vectors` table + batched helpers). |
| `app/search_methods/hybrid_search.py` | `HybridSearch` (Reciprocal Rank Fusion). |
| `app/core/retrieval.py` | `retrive_docs` / `retrieve_docs` (SQLite join & dedup). |
| `app/core/search_policy.py` | Authoritative `SearchEligibility`, `InFlightSearchGate`, `SearchUnavailableError`. |
| `app/core/search_engine.py` | `SearchEngine` orchestrating BM25 + LanceDB + RRF + `failed_files`. |
| `app/core/index_builder.py` | Schema creation/migration (`doc_info`, `operation_journal`, `index_id_highwater`, `recovery_cleanup_docs`, legacy `app_checkpoint`) + batch builder `IndexBuild`. |
| `app/core/index_manager.py` | `IndexManager`: durable journal, ID high-water allocator, incremental index/rename/move/delete, `PublicationGuard`, `repair_consistency()`. |
| `app/core/main.py` | Standalone build+search demo script (outside monitoring daemon). |
| `app/monitoring/process_lock.py` | `ProcessOwnershipLock` OS-managed DB exclusivity lock. |
| `app/monitoring/path_validator.py` | Lexical normalization, `path_key`, exclusions, reparse-point blocking, root health, `stat_volume_id`, shared connection lock registry. |
| `app/monitoring/events.py` | `EventType`, `MonitorEvent`, `EventSink`, `EventProvider`. |
| `app/monitoring/event_handler.py` | `BigOneEventHandler` translating raw `watchdog` callbacks to validated `MonitorEvent`s. |
| `app/monitoring/event_queue.py` | `CoalescingEventQueue`: path-based desired-state ledger, dir ledger, deduplicated ready queues, `committing` fence, dispatch gate. |
| `app/monitoring/reconcile_queue.py` | `ReconciliationQueue`: single-cycle coordinator, follow-up/dirty flags, recovery epoch cancellation, Watchdog handoff. |
| `app/monitoring/reconciler.py` | `Reconciler`: iterative safe scanner, offline `(volume_id, file_id)` rename matching, batched directory expansion, obsolete recovery cleanup. |
| `app/monitoring/watcher.py` | `WatchdogWatcher` and `_SafeWindowsApiEmitter`. |
| `app/monitoring/worker.py` | Single `BigOneIndexingWorker` (`IndexingWorker`). |
| `app/monitoring/folder_store.py` | `FolderStore`: single-root persistence, legacy migration, recovery state machine, `failed_files`, `recovery_cleanup_docs`. |
| `app/monitoring/monitor_manager.py` | `MonitorManager`: top-level lifecycle, startup sequence, health checks, root recovery, read-only `search()`, `status()`. |
| `app/monitoring/background.py` | CLI (`bigone-monitor`), daemon runner, Named Pipe RPC dispatcher, Task Scheduler helpers. |
| `app/monitoring/control_pipe.py` | Current-user-SID Named Pipe server/client (`ControlPipeServer`, `ControlPipeClient`, `DaemonProcessMonitor`, `control_pipe_name()`). |
| `app/monitoring/__main__.py` | Allows `python -m app.monitoring`. |
| `app/monitoring/__init__.py` | Lazy package exports. |
| `ui/` (`ui/src/`, `ui/src-tauri/`) | **Primary Desktop Client:** Tauri v2 (Rust shell) + React/Vite/TypeScript UI (`big-one-ui.exe`, ~9.44 MB). |
| `app/gui/` | **Fallback Desktop Client:** PySide6-Essentials thin client sharing the exact same Named Pipe protocol (kept intact until removed explicitly). |
| `evals/` | Golden retrieval evaluation suite (`build_golden_corpus.py`, `golden_dataset.json`, `eval_retrieval.py`, `golden_corpus/`, `README.md`). |
| `open_files.py`, `profiler.py` | Small helpers (`open_in_explorer`, space-safe `reveal_in_explorer`, RSS/timing `Profiler`). |
| `CHANGELOG_RETRIEVAL.md`, `CHANGELOG_BUGFIXES.md`, `BENCHMARKS.md` | Authoritative logs for retrieval eval rounds, audit bugfix batches A–D, and live benchmarks/compaction. |

### Disconnected / Archived / Prototype Files (NOT Used by Active V1)

- `service/*` (`bootstrap.py`, `change_processor.py`, `config.py`, `deduplicator.py`, `main.py`, `models.py`, `normalizer.py`, `path_resolver.py`, `pipe_server.py`, `rename_tracker.py`, `state_store.py`, `usn_decoder.py`, `usn_reader.py`) — archived V2 Windows Service / NTFS USN Journal design.
- `app/ipc/pipe_client.py` — V2 Named Pipe client (unused by V1).
- Root prototype/scratch scripts: `bigone_service.py`, `change_manager.py`, `client.py`, `file_id_test.py`, `normalizer.py`, `pipeline_test.py`, `reason_decoder.py`, `root_filter.py`, `server.py`, `test_live_usn.py`, `testing.py`, `watcher/file_watcher.py`, `test_state.db`.
- Legacy docs: `ARCHITECTURE.md`, `README.md`, `REFACTOR_PLAN.md`, `implementation_plan.md` (written across earlier V1/V2 iterations; this guide, `BENCHMARKS.md`, `CHANGELOG_RETRIEVAL.md`, and `CHANGELOG_BUGFIXES.md` reflect the **actual current code**).

---

## 3. End-to-End Architecture & State Machines

### 3.1 Live Event & Indexing Pipeline

```mermaid
flowchart LR
    OS["Windows NTFS / ReadDirectoryChangesW"] --> EMIT["_SafeWindowsApiEmitter\n(WatchdogWatcher)"]
    EMIT -->|"raw event"| HANDLER["BigOneEventHandler"]
    EMIT -->|"error / buffer_overflow"| ERR["on_error -> _health_wake +\nmark_startup_dirty() +\nRECONCILE_DIR/FULL"]
    HANDLER -->|"PathValidator.is_path_monitored()\nnormalized MonitorEvent"| LEDGER["CoalescingEventQueue\n(Desired-State Ledger +\n_dir_ledger + _ready_queue)"]
    REC["Reconciler\n(scan + expand_dir_*)"] -->|"reconcile events\n(baseline_seq)"| RQ["ReconciliationQueue\n(single active cycle)"]
    REC -->|"dir-expanded child ops\n(origin_dir_key/seq)"| LEDGER
    RQ -->|"Priority 1"| WORKER["Single IndexingWorker\n(BigOneIndexingWorker)"]
    LEDGER -->|"Priority 2\n(held until gate OPEN)"| WORKER
    WORKER -->|"PublicationGuard +\nFileMetadataSnapshot"| IM["IndexManager"]
    IM --> J["operation_journal\n(SQLite WAL, FULL sync)"]
    IM --> DB["SQLite search.db\n(doc_info + BM25)"]
    IM --> LDB["LanceDB file_vectors\n(384-dim cosine MVCC)"]
```

### 3.2 Mandatory Startup Sequence & Dispatch Gate

```mermaid
flowchart TD
    S0["1. Acquire ProcessOwnershipLock\n(<db>.monitor.lock)"] --> S1["2. index_manager.recover_operation_journal()\n(roll back PREPARED/VECTORS_STAGED,\nroll forward SQLITE_COMMITTED)"]
    S1 --> S2{"recovery_state ==\nCLEANING_OBSOLETE?"}
    S2 -->|Yes| S3["3a. reconciler.drain_pending_cleanup()\n(calls repair_consistency inside)"]
    S2 -->|No| S4["3b. index_manager.repair_consistency()\n(skips active staged IDs;\ntransient errors logged)"]
    S3 --> S5["4. check_root_health() +\npre-seed handler._known_dirs"]
    S4 --> S5
    S5 --> S6{"Root healthy\n(ACTIVE / RECOVERING_*)?"}
    S6 -->|No| IDLE["Watchdog idle;\nenter_recovery(cur_gen);\nperiodic health check only"]
    S6 -->|Yes| S7["5. watchdog_queue.set_hold_live_dispatch(True)\nreconcile_queue.set_startup_mode(True)\nbaseline_seq = watchdog_queue.capture_baseline_seq()\n(BEFORE Watchdog starts!)"]
    S7 --> S8["6. watcher.start() (capture mode)\nLive events enter ledger immediately\nwith live_seq > baseline_seq"]
    S8 --> S9["7. worker.start()\n(drains ReconciliationQueue ONLY)"]
    S9 --> S10["8. reconciler.reconcile_all(\napply_directly=False, baseline_seq=baseline_seq)"]
    S10 --> S11{"Cycle complete?\n(scan ok, pending=0, in_flight=0,\nno follow_up/dirty, ACTIVE)"}
    S11 -->|"Dirty / overflow / cancelled"| S12["Keep gate HELD;\ncapture new baseline_seq;\nre-run reconcile_all()"]
    S12 --> S11
    S11 -->|"Yes"| S13["9. set_startup_mode(False)\nset_hold_live_dispatch(False)\nLIVE_ACTIVE: worker drains ledger"]
```

**Why `capture_baseline_seq()` happens BEFORE `watcher.start()`:** If Watchdog started first, a live event could arrive and increment `live_seq` to `1` before `baseline_seq` was captured as `1`, making `live_seq > baseline_seq` (`1 > 1`) evaluate `False` and letting a stale scan result overwrite a live event. Capturing under the ledger lock before `watcher.start()` guarantees every event Watchdog admits has `live_seq > baseline_seq`.

### 3.3 Operation Journal Phase Machine

```mermaid
stateDiagram-v2
    [*] --> PREPARED: durable BEGIN IMMEDIATE\n(reserve staged_doc_id & chunk_ids,\nbump sqlite_sequence & highwater)
    PREPARED --> VECTORS_STAGED: LanceDB add_embeddings\n(+ batched tail copy for RENAME_FIRST_CHUNK)
    PREPARED --> ROLLED_BACK: failure / stale abort\nbefore SQLite commit
    VECTORS_STAGED --> ROLLED_BACK: stale begin_commit() / lstat mismatch /\nSQLite tx error (deletes staged_doc_id)
    VECTORS_STAGED --> SQLITE_COMMITTED: single atomic SQLite tx\n(doc_info + BM25 + phase update)
    PREPARED --> SQLITE_COMMITTED: DELETE or RENAME_META\n(no new vectors staged)
    SQLITE_COMMITTED --> DONE: LanceDB delete superseded_doc_ids\n(idempotent; bounded history prune)
    DONE --> [*]
    ROLLED_BACK --> [*]
```

### 3.4 Fixed-Root Recovery State Machine

```mermaid
stateDiagram-v2
    [*] --> UNCONFIGURED
    UNCONFIGURED --> ACTIVE: configure_initial_root(path)
    ACTIVE --> TEMPORARILY_UNAVAILABLE: unplugged drive / ACL / temp OS error\n(search ENABLED; index preserved)
    TEMPORARILY_UNAVAILABLE --> ACTIVE: root returns healthy\n(reconcile_all triggered)
    ACTIVE --> RECOVERY_REQUIRED: root deleted / not a dir /\nreparse point / volume mismatch /\ninitiate_recovery()
    TEMPORARILY_UNAVAILABLE --> RECOVERY_REQUIRED: permanently invalid /\ninitiate_recovery()
    RECOVERY_REQUIRED --> RECOVERING_SAME_VOLUME: begin_root_recovery(new_path)\n(same volume_id)
    RECOVERY_REQUIRED --> RECOVERING_CROSS_VOLUME: begin_root_recovery(new_path)\n(different volume_id)
    TEMPORARILY_UNAVAILABLE --> RECOVERING_SAME_VOLUME: begin_root_recovery(new_path)
    TEMPORARILY_UNAVAILABLE --> RECOVERING_CROSS_VOLUME: begin_root_recovery(new_path)
    RECOVERING_SAME_VOLUME --> RECOVERY_REQUIRED: cancel_recovery()\n(old index preserved)
    RECOVERING_CROSS_VOLUME --> RECOVERY_REQUIRED: cancel_recovery()\n(deletes partial new-gen docs)
    RECOVERING_SAME_VOLUME --> CLEANING_OBSOLETE: clean scan -> begin_obsolete_cleanup()
    RECOVERING_CROSS_VOLUME --> CLEANING_OBSOLETE: clean scan -> begin_obsolete_cleanup()
    CLEANING_OBSOLETE --> ACTIVE: drain_pending_cleanup() succeeds
```

**Search availability (`RECOVERY_SEARCH_DISABLED_STATES`):**
- **Enabled:** `UNCONFIGURED`, `ACTIVE`, `TEMPORARILY_UNAVAILABLE`
- **Disabled (`SearchUnavailableError`):** `RECOVERY_REQUIRED`, `RECOVERING_SAME_VOLUME`, `RECOVERING_CROSS_VOLUME`, `CLEANING_OBSOLETE`

---

## 4. Configuration Reference (`app/config.py`)

| Constant | Default Value | Purpose |
|---|---|---|
| `PROJECT_ROOT` | `Path(__file__).resolve().parents[1]` | Repository root directory. |
| `SEARCH_DB_PATH` | `PROJECT_ROOT / "search.db"` | Default SQLite database path. |
| `LANCEDB_DIR` | `PROJECT_ROOT / "cache" / "lancedb"` | Default LanceDB directory. |
| `LANCEDB_TABLE_NAME` | `"file_vectors"` | LanceDB table name for chunk embeddings. |
| `STOP_WORDS_PATH` | `PROJECT_ROOT / "app" / "lib" / "stop_words.txt"` | Stop-word list for BM25 preprocessing. |
| `INDEX_ROOT_DIR` | `Path.home()` | Default base dir for relative paths (NOT a security jail; local folders anywhere are valid selections). |
| `SUPPORTED_EXTENSIONS` | `{".pdf", ".docx", ".txt", ".md"}` | Indexed file extensions. |
| `EXCLUDED_DIR_NAMES` | `{"AppData", "venv", "__pycache__", "node_modules", "cache", "CacheStorage"}` | Base excluded directories (case-folded into `EXCLUDED_DIRS`). |
| `CHUNK_SIZE` | `4` | Sentences per chunk. |
| `CHUNK_OVERLAP` | `1` | Trailing sentences overlapped into next chunk. |
| `PIPELINE_BATCH` | `512` | Chunk flush batch size in `IndexBuild.build_files()`. |
| `SQLITE_IN_BATCH_SIZE` | `900` | Max IDs per `WHERE ... IN (...)` clause (below SQLite's 999 parameter limit). |
| `EMBEDDING_MODEL_NAME` | `"all-MiniLM-L6-v2"` | Local Hugging Face sentence-transformer model name. |
| `EMBEDDING_DIM` | `384` | Arrow vector dimension in LanceDB. |
| `EMBEDDING_BATCH_SIZE` | `8` | `model.encode()` mini-batch size on CPU. |
| `EMBEDDING_DEVICE` | `"cpu"` | Inference device. |
| `EMBEDDING_LOCAL_FILES_ONLY` | `True` | Passed as `local_files_only=True` to `SentenceTransformer`. |
| `LANCEDB_METRIC` | `"cosine"` | Distance metric (`similarity = 1.0 - _distance`). |
| `BM25_K1` | `1.5` | Okapi BM25 term-frequency saturation. |
| `BM25_B` | `0.75` | Okapi BM25 length normalization strength. |
| `RRF_K` | `60` | Reciprocal Rank Fusion smoothing constant (`1 / (60 + rank)`). |
| `RRF_BM25_WEIGHT` | `1.0` | BM25 branch weight in document-level `rrf_search_docs()` (equal `1.0 / 1.0` beat `1.15–1.60` in eval sweep). |
| `RRF_SEMANTIC_WEIGHT` | `1.0` | Semantic branch weight in document-level `rrf_search_docs()`. |
| `SEMANTIC_MIN_COSINE` | `0.36` | Minimum cosine similarity required for semantic candidates to enter RRF fusion (filters off-topic noise). |
| `FILENAME_MATCH_BOOST` | `0.004` | Bounded additive RRF bonus when query tokens match file name or parent folder name. |
| `BM25_FUZZY_ENABLED` | `True` | Enables bounded Damerau-Levenshtein fuzzy vocabulary fallback when exact term `df == 0`. |
| `BM25_FUZZY_TERM_WEIGHT` | `0.7` | Multiplier applied to fuzzy-expanded BM25 term scores. |
| `BM25_FUZZY_MAX_EXPANSIONS` | `3` | Max fuzzy candidate terms evaluated per missing query term. |
| `BM25_MIN_QUERY_TERMS_FOR_GATE` | `4` | Minimum unique stemmed query terms before multi-term BM25 chunk gating applies. |
| `BM25_MIN_CHUNK_TERMS_MULTI` | `2` | For long queries, require `>= 2` distinct query terms in the same BM25 chunk unless the doc also passed `SEMANTIC_MIN_COSINE`. |
| `DEFAULT_SEARCH_LIMIT` | `5` | Default deduplicated document results returned. |
| `SEARCH_CANDIDATE_BUFFER` | `500` | Extra chunks fetched per method (`limit + 500`) before RRF. |
| `RRF_CANDIDATE_MULTIPLIER` | `500` | Max fused chunks considered before dedup (`limit * 500`). |
| `DEFAULT_QUERY` | `"health"` | Query used only by standalone `app/core/main.py`. |
| `MONITOR_EXTRA_EXCLUDED_DIR_NAMES` | `{"Application Data", "Local Settings", "Cookies", "NetHood", "PrintHood", "Recent", "SendTo", "Start Menu", "Templates", "My Documents", "OneDriveTemp", "$RECYCLE.BIN", "System Volume Information", "target", "cargo", "rustup", "site-packages"}` | Windows profile/system and dev-toolchain exclusions merged into `MONITOR_EXCLUDED_DIRS` (plus any dot-prefixed dir `.*`). |
| `MONITOR_EXCLUDED_DIR_SUFFIXES` | `(".dist-info", ".egg-info")` | Case-insensitive directory suffixes excluded by `PathValidator.is_excluded_relative()` (matches e.g. `pkg.dist-info`, `pkg.egg-info`). |
| `MONITOR_DEBOUNCE_SECONDS` | `0.0` | Legacy compatibility constant; ordinary intake has zero fixed-time debounce. |
| `MONITOR_FILE_STABILITY_WAIT_SECONDS` | `0.0` | Legacy stability sleep default; retries handle sharing violations instead. |
| `MONITOR_FILE_RETRY_ATTEMPTS` | `5` | Max retries for locked/transient file failures (note: `IndexManager` clamps `>= 1`; `IndexingWorker` clamps `>= 0`). |
| `MONITOR_FILE_RETRY_DELAY_SECONDS` | `0.5` | Retry backoff delay (seconds) on transient/locked errors only. |
| `RECONCILIATION_INTERVAL_SECONDS` | `86400` (24h) | Kept for `is_periodic_due()` helper / `--interval` CLI flag; automatic periodic full reconciliation is **disabled**. |
| `OPERATION_JOURNAL_HISTORY_LIMIT` | `500` | Max terminal (`DONE` / `ROLLED_BACK`) rows retained in `operation_journal`. All active rows are always kept. |
| `RENAME_VECTOR_COPY_BATCH_SIZE` | `512` | Max vectors buffered per batch during `RENAME_FIRST_CHUNK` copy and LanceDB columnar scans. |
| `LANCE_OPTIMIZE_EVERY_N_WRITES` | `50` | Trigger `IndexManager.maybe_optimize(force=False)` after this many `JOURNAL_DONE` writes during Watchdog processing. |
| `LANCE_OPTIMIZE_RETENTION_SECONDS` | `120` | Safe online version-retention window (seconds) so concurrent searches are not invalidated during compaction. |

---

## 5. Persistence Schemas (SQLite, LanceDB, Lock File)

### 5.1 SQLite Durability Settings (`search.db`)
- **Writer (`IndexManager` owning connection):** `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=FULL` (`2`, fsync on every commit), `PRAGMA busy_timeout=5000`, `check_same_thread=False`, `timeout=30`. Externally injected connections are inspected and warned if not `wal`/`memory` or `synchronous < 2`.
- **Readers (`MonitorManager.search`, CLI `status`/`search`/`root show`/`failed`):** opened with URI `?mode=ro`, `PRAGMA busy_timeout=5000`, `PRAGMA query_only=ON`. WAL allows concurrent reads without blocking on writer transactions.
- **Note:** `FolderStore` opening its own DB (e.g., CLI `setup`/`recover`) sets `PRAGMA busy_timeout=5000` (does not override `journal_mode` if DB is new; `IndexManager` sets `WAL` + `FULL`).
- **Write transactions inside `IndexManager`:** use `_immediate_tx()` (`BEGIN IMMEDIATE` ... `COMMIT` / `ROLLBACK`).

### 5.2 SQLite Tables, Columns & Indexes

#### `doc_info` (created/migrated in `index_builder.py` + `index_manager.py`)
| Column | Type | Meaning |
|---|---|---|
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | Unique document ID (allocated monotonically across `doc_info`, `sqlite_sequence`, `operation_journal`, `index_id_highwater`, and LanceDB). |
| `volume_id` | `TEXT` | Normalized lowercase opaque volume identifier (e.g., `vol32:xxxxxxxx` or 16-hex `st_dev`). |
| `file_id` | `TEXT` | Normalized lowercase opaque filesystem file ID (NTFS `st_ino`, 16-hex). |
| `title` | `TEXT` | Filename (`path.name`). |
| `path` | `TEXT NOT NULL` | Canonical absolute path string. |
| `extension` | `TEXT` | Lowercase extension (e.g., `.pdf`). |
| `size` | `INTEGER` | File size in bytes (`st.st_size`). |
| `modified_time` | `REAL` | Float modification time (`st.st_mtime`; compared with `_MTIME_EPSILON = 1e-6`). |
| `first_chunk_id` | `INTEGER` | Chunk ID of chunk 0 (stores filename stem tokens + leading text). |
| `root_generation` | `INTEGER NOT NULL DEFAULT 0` | Root generation owning this document record. |
| `search_generation` | `INTEGER NOT NULL DEFAULT 0` | Generation under which this document is eligible for search. |

Indexes:
- `idx_doc_info_path_gen` — `UNIQUE (path, root_generation)`
- `idx_doc_info_vol_file_gen` — `UNIQUE (volume_id, file_id, root_generation)` (NULLs allowed; hardlinks leave secondary copy with `file_id = NULL`)
- `idx_doc_info_search_gen` — `(search_generation)`

#### `bm25_postings` (`WITHOUT ROWID`, `keyword_search.py`)
| Column | Type | Meaning |
|---|---|---|
| `term` | `TEXT NOT NULL` | Lowercased, punctuation-stripped, stop-word-filtered, Porter-stemmed token. |
| `chunk_id` | `INTEGER NOT NULL` | Chunk ID. |
| `frequency` | `INTEGER NOT NULL` | Term count within that chunk. |

Primary key: `(term, chunk_id)`. Secondary index: `idx_bm25_postings_chunk (chunk_id)`.

#### `bm25_chunk_stats` (`keyword_search.py`)
| Column | Type | Meaning |
|---|---|---|
| `chunk_id` | `INTEGER PRIMARY KEY` | Unique chunk ID (every indexed chunk inserts a row, even if `length = 0` for stopword-only chunks). |
| `document_id` | `INTEGER NOT NULL` | Owning `doc_info.id`. |
| `length` | `INTEGER NOT NULL` | Token count after preprocessing (`0` allowed). |

Index: `idx_bm25_chunk_stats_doc (document_id)`.

#### `bm25_stats` (`keyword_search.py`)
| Column | Type | Meaning |
|---|---|---|
| `id` | `INTEGER PRIMARY KEY CHECK (id = 1)` | Singleton row (`id = 1`). |
| `total_length` | `INTEGER NOT NULL DEFAULT 0` | Sum of all chunk lengths (used in unenforced BM25 mode). |
| `chunk_count` | `INTEGER NOT NULL DEFAULT 0` | Total indexed chunk count. |

#### `operation_journal` (`index_builder.py` / `index_manager.py`)
| Column | Type | Meaning |
|---|---|---|
| `op_id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | Unique durable operation ID. |
| `op_type` | `TEXT NOT NULL` | `'INDEX_REPLACE'`, `'DELETE'`, `'RENAME_META'`, or `'RENAME_FIRST_CHUNK'`. |
| `phase` | `TEXT NOT NULL` | `'PREPARED'`, `'VECTORS_STAGED'`, `'SQLITE_COMMITTED'`, `'DONE'`, or `'ROLLED_BACK'`. |
| `root_generation` | `INTEGER NOT NULL DEFAULT 0` | Root generation of the operation. |
| `target_path` | `TEXT NOT NULL` | Canonical destination/target path (or `'doc_ids:<n>'` for bulk ID deletes). |
| `source_path` | `TEXT` | Canonical source path for renames/moves; else `NULL`. |
| `staged_doc_id` | `INTEGER` | Brand-new unique `document_id` for `INDEX_REPLACE` / `RENAME_FIRST_CHUNK` (never an existing committed ID). |
| `staged_chunk_start` | `INTEGER` | Inclusive first reserved `chunk_id`. |
| `staged_chunk_end` | `INTEGER` | Inclusive last reserved `chunk_id`. |
| `superseded_doc_ids` | `TEXT NOT NULL DEFAULT '[]'` | JSON array of old `document_id`s to delete from LanceDB after `SQLITE_COMMITTED`. |
| `expected_size` | `INTEGER` | File size snapshot at prepare time (diagnostic/validation). |
| `expected_mtime_ns` | `INTEGER` | Optional nanosecond mtime snapshot column (populated when passed; currently `None` by default in prepare calls, while pre-publication checks compare `FileMetadataSnapshot` in memory). |
| `last_error` | `TEXT` | Error/abort reason on rollback or failure. |
| `created_at` | `REAL NOT NULL` | Wall-clock creation timestamp (`time.time()`). |
| `updated_at` | `REAL NOT NULL` | Wall-clock last phase transition timestamp. |

Partial index: `idx_operation_journal_active ON operation_journal(phase) WHERE phase NOT IN ('DONE', 'ROLLED_BACK')`.

#### `index_id_highwater` (`index_builder.py` / `index_manager.py`)
Separate from `monitoring_state` so standalone `IndexManager` databases do **not** accidentally activate `search_policy.enforced = True`.

| Column | Type | Meaning |
|---|---|---|
| `name` | `TEXT PRIMARY KEY` | `'next_doc_id_hwm'` or `'next_chunk_id_hwm'` (stores highest reserved/seen ID). |
| `value` | `INTEGER NOT NULL` | Monotonically advanced via `MAX(...)`. |

#### `monitoring_state` (`folder_store.py`)
Schema: `(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL)`.

All persisted keys:
- `selected_root`: canonical absolute path of the single monitored folder.
- `root_volume_id`: normalized volume ID of `selected_root`.
- `folders_configured`: `'1'` once configured/migrated.
- `selection_version`: monotonic integer bumped on selection/recovery transitions.
- `single_root_migrated`: `'1'` once legacy `monitored_folders` migration completes.
- `root_generation`: monotonic integer isolating generations across roots/recoveries.
- `searchable_generation`: generation currently eligible for search (frozen during recovery until cleanup begins).
- `recovery_state`: one of `UNCONFIGURED`, `ACTIVE`, `TEMPORARILY_UNAVAILABLE`, `RECOVERY_REQUIRED`, `RECOVERING_SAME_VOLUME`, `RECOVERING_CROSS_VOLUME`, `CLEANING_OBSOLETE`.
- `previous_root`: old root preserved during recovery/cleanup.
- `previous_volume_id`: old volume ID preserved during recovery.
- `last_health_reason`: diagnostic reason when unavailable or recovery required.
- `last_reconciled_at`: float wall-clock timestamp of last completed full reconciliation.

#### `failed_files` (`folder_store.py`)
Schema: `(path TEXT PRIMARY KEY COLLATE NOCASE)`. Stores inaccessible, locked-after-retries, or unparseable file/dir paths. Used by `SearchEngine._search_failed_files()` for exact filename keyword fallback.

#### `recovery_cleanup_docs` (`index_builder.py` / `folder_store.py`)
Schema: `(document_id INTEGER PRIMARY KEY)`. Persists bulk obsolete old-root document IDs during `CLEANING_OBSOLETE` so `drain_pending_cleanup()` resumes idempotently across crashes.

#### `app_checkpoint` (`index_builder.py` — legacy USN marker)
Schema: `(id INTEGER PRIMARY KEY CHECK (id = 1), last_usn INTEGER NOT NULL DEFAULT 0)`. Unused by V1.

### 5.3 LanceDB Schema (`cache/lancedb`, table `file_vectors`)

| Field | Arrow Type | Meaning |
|---|---|---|
| `vector` | `list<float32>[384]` | Normalized dense embedding vector. |
| `chunk_id` | `int64` | Matches `bm25_chunk_stats.chunk_id` (uniqueness enforced by Big-one's allocator, not LanceDB). |
| `document_id` | `int64` | Matches `doc_info.id` (immutable per committed doc ID). |

Semantics verified on LanceDB `0.41.0`:
- Each `table.add()` and `table.delete(where)` commits a new MVCC manifest version atomically.
- `table.delete()` on an absent `document_id` is idempotent (succeeds with no error).
- LanceDB has **no** multi-operation transaction across `add` + `delete` and **no** shared transaction with SQLite.
- Columnar scans use `.to_batches(batch_size=512)` (no `pylance` dependency).

### 5.4 OS Lock File (`<canonical_db_path>.monitor.lock`)
Managed by `ProcessOwnershipLock` (`msvcrt.locking(..., LK_NBLCK, 1)` on Windows with `O_NOINHERIT`, `fcntl.flock` fallback on POSIX). Automatically released by the OS on normal exit or crash.

---

## 6. Extraction, Chunking, Models & Search Stack

### 6.1 Extractors (`app/Extractor/`)
- `extraction.py` → `extraction(file_path)`: dispatches by lowercase extension (mirrored in `IndexManager._extract_leading_text()` for fast chunk-0 rename extraction):
  - `.pdf` → `pdf_extraction.extract_pdf(file_path)`: opens `pypdf.PdfReader`; if `reader.is_encrypted`, attempts `reader.decrypt("")` so readable owner-restricted PDFs still index (returns `""` only when decryption fails); joins `(page.extract_text() or "")` with `"\n"`.
  - `.docx` → `docx_extraction.extract_docx(file_path)`: opens via `with open(file_path, "rb")` (guarantees `ZipFile` close on corrupt OOXML), extracts `doc.paragraphs` **and** `doc.tables` (deduplicating merged cells via `id(cell._tc)`), joined with `"\n"`.
  - `.txt`, `.md` → `text_extraction.extract_text(file_path)`: reads binary bytes; decodes UTF-16 BOM (`\xff\xfe`/`\xfe\xff`), then `utf-8-sig` (strips UTF-8 BOM), falling back to `cp1252` (`errors="replace"`).
  - Other extensions → returns `None`.
- Filename stem tokens: `IndexManager._stem_tokens(path)` extracts `re.findall(r"[A-Za-z0-9]+", path.stem)` and prepends `"{' '.join(stem_tokens)}. "` **only to chunk 0** before sentence tokenization.

### 6.2 Chunking (`app/chunking/sentence_chunking.py`)
- `chunking(sentences, chunk_size=CHUNK_SIZE, overlap=CHUNK_OVERLAP)`:
  - Validates `chunk_size > 0` and `0 <= overlap < chunk_size` (raises `ValueError` otherwise).
  - Returns `[]` on empty input, handles `len(sentences) <= chunk_size` cleanly, steps by `chunk_size - overlap` (`4 - 1 = 3`), and skips whitespace-only chunks.

### 6.3 Model Loader (`models/model_loader.py`)
- Sets `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1` (`setdefault`) and loads `SentenceTransformer("all-MiniLM-L6-v2", local_files_only=True, device="cpu")` lazily when first embedding is requested.
- Emits progress via Python `logging` (`logger.info(...)`) — **never `stdout`** — so CLI JSON commands (`search`, `reconcile`) remain cleanly parseable.
- Raises actionable `RuntimeError` if `OSError` indicates model not cached locally.

### 6.4 `Bm25Search` (`app/search_methods/keyword_search.py`)
- Preprocessing (`sentence_preprocessing`): lowercase → `punctuation_removal` (replaces ASCII punctuation and Unicode categories `P`, `S`, `C` with `" "` so tokens never glue across `-`, `_`, `.`, `/`, or zero-width chars, matching filename-stem tokenization) → whitespace split → stop-word removal (`app/lib/stop_words.txt`, kept **un-collapsed** so apostrophe contractions like `"she'll"`/`"i'd"`/`"we'll"` do not swallow real words like `shell`/`id`/`well`) → `PorterStemmer`.
- Fields: `_owns_conn: bool`, `_read_only: bool`, `conn: sqlite3.Connection`.
- Read-only URIs escaped with `Path(DEFAULT_SEARCH_DB).resolve(strict=False).as_uri()`.
- Methods: `clear()`, `close()`, `add_document(chunk_id, document_id, text, commit=True)`, `remove_chunk(chunk_id, commit=True)`, `remove_document(document_id, commit=True)`, `bm25_search_with_coverage(query, limit, *, searchable_generation=_UNSET_GENERATION, enable_fuzzy=BM25_FUZZY_ENABLED)`, `bm25_search(...)` (legacy wrapper with `enable_fuzzy=False`).
  - **Bounded fuzzy fallback:** When an exact stemmed term of length `>= 4` has `df == 0`, `_fuzzy_expand_term()` scans the clustered `WITHOUT ROWID` primary key prefix range filtered by `LENGTH(p.term) BETWEEN ...` and active `target_search_gen` (`LIMIT 5000`), using `_damerau_levenshtein_bounded()` (dist `<= 1` for len 4–6, `<= 2` for len `>= 7`, weight `0.7`, max `3` expansions). Fuzzy contribution per `(chunk_id, query_term)` is capped to the single best variant (`max`), and query tokens are deduplicated via `dict.fromkeys(tokens)`.
  - Uses `resolve_doc_generation_column(conn)` so legacy pre-`search_generation` DBs fall back cleanly to `root_generation`.

### 6.5 `SemanticSearch` (`app/search_methods/semantic_search.py`)
- Fields: `db_path: Path`, `_read_only: bool`, `table_name: str`, `embedding_dim: int`, `_encoder`, `_encode_lock`, `_pending_lock`, `_model_loading`, `_model_loaded`, `_pending: list[tuple[int, int, str]]`, `db`, `table`.
- Properties: `is_model_loaded`, `is_model_loading` (surfaced to GUIs via `status()`).
- **Mini-batch lock interleaving:** `generate_embedding(chunks, on_progress=...)` acquires `_encode_lock` **per 8-chunk mini-batch**, letting search queries interleave between batches during long indexing runs while reporting live `(done, total)` progress.
- **Safety hardening:** `_require_writable()` blocks mutating calls when `read_only=True`; `flush_batch()` snapshots and clears `_pending` under `_pending_lock` before encoding; `optimize()` only skips when `self.table is None` (so 0-row tables still prune deleted versions/fragments); full-table scans (`max_chunk_id`, `max_document_id`, `document_chunk_counts`, `document_chunk_ids`) use `.limit(None)` to prevent `.limit(self.count())` TOCTOU truncation.
- Filter batches use `_LANCE_FILTER_BATCH = 400` with `prefilter=True`.

### 6.6 `HybridSearch` (`app/search_methods/hybrid_search.py`)
- `rrf_score(rank)` = `1 / (RRF_K + rank)` (`rank` is 1-based).
- `rrf_search_docs(bm25_scores, semantic_scores, chunk_to_doc, limit=10, *, bm25_weight=1.0, semantic_weight=1.0)`: **document-level weighted RRF** — collapses each branch to the best chunk per `document_id` **before** summing scores (rewarding dual matches on different chunks of the same doc). Skips zero-weight branches and guards `limit <= 0`.
- `rrf_search(bm25_scores, semantic_scores, limit=10)`: legacy chunk-level RRF (now deduplicates each ranked list keeping first/best occurrence per `chunk_id` and guards `limit <= 0`).

---

## 7. Core Indexing, Journal & Search Policy (`app/core/`)

### 7.1 `retrieval.py`
- `retrive_docs(chunk_scores, LIMIT, conn=None, *, searchable_generation=None, enforce_policy=True)` (aliased as `retrieve_docs`):
  - Batches `chunk_id`s by `SQLITE_IN_BATCH_SIZE` (`900`).
  - Uses `resolve_doc_generation_column(conn)` for legacy pre-`search_generation` DB compatibility.
  - Executes `INNER JOIN` on `bm25_chunk_stats AS bcs JOIN doc_info AS di ON bcs.document_id = di.id` (filtering `di.<gen_col> = ?` when enforced).
  - Deduplicates by `document_id` keeping the highest-ranked chunk.
  - Result dict fields: `document_id`, `chunk_id`, `score`, `title`, `path`, `extension`, `size`, `modified_time`.

### 7.2 `search_policy.py`
- **Recovery state constants:** `RECOVERY_UNCONFIGURED`, `RECOVERY_ACTIVE`, `RECOVERY_TEMP_UNAVAILABLE`, `RECOVERY_REQUIRED`, `RECOVERY_SAME_VOLUME`, `RECOVERY_CROSS_VOLUME`, `RECOVERY_CLEANING_OBSOLETE`, `RECOVERY_SEARCH_DISABLED_STATES`.
- **`SearchUnavailableError(recovery_state, reason="recovery_in_progress", message=None)`** — fields: `recovery_state`, `reason`, `message`.
- **`InFlightSearchGate`** (process-local per canonical DB key via `get_search_gate(db_path)` / `get_search_gate_for_connection(conn)`):
  - Fields: `_cond: threading.Condition`, `_active: int`, `_blocking: bool`.
  - Methods: `enter_search(...)` (rejects immediately if `_blocking`), `exit_search()`, `begin_recovery(timeout=None)` (sets `_blocking=True`, waits until `_active == 0`), `end_recovery()`, `is_blocking()`, `active_count()`.
- **`SearchEligibility` (frozen dataclass):**
  - `enforced: bool` — `True` iff `monitoring_state` table exists.
  - `searchable_generation: int | None`
  - `recovery_state: str | None`
  - `root_generation: int | None`
  - `search_enabled: bool = True`
  - `unavailable_reason: str | None = None`
  - `unavailable_message: str | None = None`
- Functions: `canonical_db_key`, `resolve_doc_generation_column`, `derive_legacy_searchable_generation`, `describe_search_availability`, `resolve_search_eligibility`, `assert_search_available`, `resolve_eligible_document_ids(..., allow_unfiltered_when_all_eligible=False)` (fast unfiltered LanceDB scan when `ACTIVE`, zero other-generation rows, and zero active `operation_journal` rows).

### 7.3 `search_engine.py`
- `SearchEngine(bm25, semantic, profiler, *, min_semantic_cosine=0.36, bm25_weight=1.0, semantic_weight=1.0, filename_boost=0.004, enable_fuzzy=True, min_chunk_terms_multi=2)`:
  - Wraps `search(query, LIMIT=5)` inside `gate.enter_search()` / `gate.exit_search()`.
  - Calls `resolve_eligible_document_ids(..., allow_unfiltered_when_all_eligible=True)` → `bm25_search_with_coverage(limit+500, enable_fuzzy=...)` → `semantic_search(limit+500, allowed_doc_ids=eligible_doc_ids)` filtered by `sim >= min_semantic_cosine` → `_lookup_chunk_docs()` → multi-term BM25 chunk gate (for queries with `>= 4` unique stemmed terms, drops BM25-only chunks matching `< 2` terms unless doc also passed semantic threshold) → `rrf_search_docs()` → `retrive_docs(pool_limit)` → `_apply_filename_boost()` → appends `failed_files` keyword matches (`match_failed_paths`, `is_failed=True, source="failed_files", score=0.0`).

### 7.4 `index_builder.py`
- `normalize_volume_id(value)` / `normalize_file_id(value)`: lowercase hex string normalization (`0x` stripped; non-positive ints → `None`; booleans rejected).
- `IndexBuild(bm25_obj, semantic_obj, conn=None, root_folder=None)`:
  - Creates/migrates `doc_info`, `operation_journal`, `index_id_highwater`, `recovery_cleanup_docs`, `app_checkpoint`.
  - `_next_chunk_id()` checks `bm25_chunk_stats`, `index_id_highwater` (`WHERE name = 'next_chunk_id_hwm'`), and `semantic_obj.max_chunk_id()` to avoid orphan vector collisions.
  - `clear_index()` clears **LanceDB first**, then wipes SQLite tables/HWMs and commits.
  - `build_files(rebuild=False)` commits **per document** (never mid-document), skipping empty texts/chunk lists.

### 7.5 `index_manager.py`
- **Exception:** `FileLockedError(PermissionError)` — raised when file stays locked/unstable after `retry_attempts`.
- **Journal constants:** `JOURNAL_PREPARED`, `JOURNAL_VECTORS_STAGED`, `JOURNAL_SQLITE_COMMITTED`, `JOURNAL_DONE`, `JOURNAL_ROLLED_BACK`.
- **High-water keys:** `_HWM_NEXT_DOC_ID = "next_doc_id_hwm"`, `_HWM_NEXT_CHUNK_ID = "next_chunk_id_hwm"`.
- **Recent hardening:**
  - Live chunk progress via `_current_chunk_progress: tuple[int, int] | None` (surfaced to GUIs via `status()`).
  - Automatic online LanceDB compaction via `_writes_since_optimize` (incremented after commit when `_journal_set_phase_locked()` records `JOURNAL_DONE`) and `maybe_optimize(*, force=False, min_writes=50, cleanup_older_than=None)` using `LANCE_OPTIMIZE_RETENTION_SECONDS = 120`. Direct `optimize()` also resets `_writes_since_optimize = 0`.
  - `_cleanup_staged_vectors_safely()` returns `bool`; rollback sites mark `JOURNAL_ROLLED_BACK` **only** when cleanup succeeded (leaving failed cleanups non-terminal for `recover_operation_journal()`).
  - `index_file()` empty-chunk branch acquires `_write_lock`, re-queries `existing`, and enforces `publication_guard.begin_commit()` + `final_meta == start_meta` before deleting.
  - `RENAME_META` asserts `cur.rowcount == 1`; `_update_first_chunk_on_rename()` re-checks `old_doc.id` exists inside `_immediate_tx()`.
  - `repair_consistency()` also removes orphan `bm25_chunk_stats` / `bm25_postings` rows whose `document_id` is absent from `doc_info`.

#### Dataclasses & Protocols
- **`FileMetadataSnapshot` (frozen):** `size: int`, `mtime_ns: int`.
- **`PublicationGuard` (Protocol):** `begin_commit() -> bool`, `abort_commit() -> None`.
- **`FileIdentity` (frozen):** `file_id: str | None`, `size: int`, `modified_time: float`, `volume_id: str | None = None`.
- **`IndexedDocument` (frozen):** `id: int`, `file_id: str | None`, `title: str`, `path: str`, `extension: str`, `size: int`, `modified_time: float`, `volume_id: str | None = None`, `root_generation: int = 0`, `search_generation: int = 0`.
- **`IndexOperationResult` (frozen):** `status: str`, `path: str`, `document_id: int | None = None`, `chunk_count: int = 0`, `reason: str | None = None`.
  - Observed `status` values: `"indexed"`, `"updated"`, `"unchanged"`, `"renamed"`, `"deleted"`, `"not_found"`, `"skipped_unsupported"`, `"skipped_empty"`, `"skipped_exists"`, `"stale_aborted"`, `"stale_modified"`, `"stale_missing"`, `"unknown_inaccessible"`, `"identity_mismatch"`, `"metadata_mismatch"`.

#### `IndexManager` Instance Fields
`_owns_conn`, `conn`, `bm25_obj`, `semantic_obj`, `validator`, `stability_wait`, `retry_attempts`, `retry_delay`, `_next_chunk_id`, `_write_lock` (shared connection `RLock`), `_doc_locks_guard`, `_doc_locks: dict[str, threading.RLock]`.

#### Key Methods & Guarantees
- **ID allocation (`refresh_id_highwater`, `_journal_prepare_locked`):** Takes max across `doc_info.id`, `sqlite_sequence['doc_info']`, `operation_journal.staged_doc_id`, `index_id_highwater`, and `semantic_obj.max_document_id()` (and analogous sources for `chunk_id`), advancing `sqlite_sequence` and `index_id_highwater` inside the `PREPARED` `BEGIN IMMEDIATE` transaction.
- **`recover_operation_journal()`:** Idempotent fresh-process recovery (see [Section 9.2](#92-crash-recovery-matrix-operation_journal)). Prunes terminal rows beyond `OPERATION_JOURNAL_HISTORY_LIMIT` (`500`) and refreshes high-water marks.
- **`index_file(raw_path, *, force=False, root_generation=None, search_generation=None, supersede_doc_id=None, publication_guard=None, expected_meta=None)`:**
  1. Validates extension; captures `identity` and `start_meta` (`st_size`, `st_mtime_ns`).
  2. Skips unchanged doc (backfilling missing `volume_id`/`file_id`).
  3. Empty content (`not chunks`) → deletes existing/`supersede_doc_id` (via journaled `delete_documents_by_ids`) and returns `skipped_empty`.
  4. Extracts & embeds outside `_write_lock` and outside ledger `_cond`.
  5. Reserves `staged_doc_id` + `chunk_ids` in `PREPARED`.
  6. Writes vectors to LanceDB under `staged_doc_id` → commits `VECTORS_STAGED`.
  7. Calls `publication_guard.begin_commit()` (if `False` → deletes staged vectors, marks `ROLLED_BACK`, returns `stale_aborted`).
  8. Re-stats `final_meta`; mismatch/missing/inaccessible → `abort_commit()`, deletes staged vectors, marks `ROLLED_BACK` (never deletes previous valid doc).
  9. Atomic SQLite `BEGIN IMMEDIATE` tx: deletes superseded docs/BM25, inserts `staged_doc_id`/BM25, sets `phase = 'SQLITE_COMMITTED'`.
  10. Removes superseded vectors from LanceDB (tolerating error; logged for journal/repair) → marks `DONE`.
- **`_update_first_chunk_on_rename(...)`:** Never mutates `old_doc.id`. Reserves unique `staged_doc_id` + fresh `chunk_id`s for chunk 0 and all tail chunks; generates **1** embedding for chunk 0; streams tail vectors in batches of `RENAME_VECTOR_COPY_BATCH_SIZE` (`512`) via `copy_document_vectors_batched()`; verifies `copied == len(tail_chunk_map)` (else rolls back & falls back to full `index_file(force=True)`); validates `begin_commit()` + `final_meta`; copies tail BM25 rows + adds chunk 0 + deletes old/overwritten docs + marks `SQLITE_COMMITTED` in one SQLite tx; removes old LanceDB docs → `DONE`.
- **`rename_or_move(...)`:** Requires `_identity_matches_for_reuse()` (both old and new must have non-null matching `(volume_id, file_id)`), same extension, and matching metadata before choosing `RENAME_META` (0 embeddings) or `RENAME_FIRST_CHUNK` (1 embedding). Otherwise falls back to full `index_file(force=True, supersede_doc_id=old_doc.id)`.
- **`rename_doc_by_id(doc_id, new_raw_path, *, expected_volume_id=None, expected_file_id=None, target_root_generation=None, target_search_generation=None, require_metadata_match=False, publication_guard=None)`:** Relocates a specific `doc_id` without touching its old path on disk (used by cross-path reconciliation moves).
- **`delete_file(...)`:** Journals `DELETE` (`PREPARED` → `SQLITE_COMMITTED` → LanceDB delete → `DONE`). Honors `only_if_missing` via `_is_definitely_missing()` (returns `False` on `PermissionError`!).
- **`delete_documents_by_ids(doc_ids)`:** Journals `DELETE`, **propagates** LanceDB errors after `SQLITE_COMMITTED` so `drain_pending_cleanup()` retains `recovery_cleanup_docs` for retry while `operation_journal` stays at `SQLITE_COMMITTED`.
- **`delete_directory_prefix(dir_path, *, root_generation=None)`:** Bulk-removes docs inside `dir_path` (journaled as `DELETE`).
- **`repair_consistency()`:** Returns `{"orphan_lancedb_docs_removed", "incomplete_docs_removed", "extra_chunks_removed"}`:
  - Skips `staged_doc_id` values in non-terminal `operation_journal` rows.
  - Compares actual `chunk_id` **sets** (`bm25_ids` vs. `lance_ids`):
    - Orphan LanceDB `doc_id` (not in `doc_info`, not active staged) → deleted from LanceDB.
    - Empty `bm25_ids` (proven invalid: neither `IndexBuild` nor `IndexManager` creates zero-chunk docs) OR `bm25_ids - lance_ids` non-empty → doc deleted from SQLite + LanceDB.
    - Non-empty `bm25_ids` strictly subset of `lance_ids` → deletes **only** `lance_ids - bm25_ids` (preserves intact doc!).
  - Refreshes ID high-water marks at end.

---

## 8. Monitoring, Desired-State Ledger & Recovery (`app/monitoring/`)

### 8.1 `process_lock.py`
- `ProcessLockError(db_path, lock_path)`
- `canonical_db_lock_path(db_path)` → `<normcase(resolved_db)>.monitor.lock`
- `ProcessOwnershipLock(db_path)` — fields: `db_path`, `lock_path`, `_fd`, `_guard`; property `is_acquired`; methods `acquire()`, `release()`, context manager.
- `is_process_lock_held(db_path) -> bool` — non-destructive probe.

### 8.2 `path_validator.py`
- Module helpers:
  - `get_connection_lock(conn)` / `release_connection_lock(conn)` — shared `RLock` registry keyed by `id(conn)` (ensures `IndexManager._write_lock` and `FolderStore._lock` are the exact same lock!).
  - `stat_volume_id(path)` — `os.lstat().st_dev` with Win32 `GetVolumeInformationW` fallback (`vol32:xxxxxxxx`).
  - `normalize_drive_case(path_str)` — uppercases Windows drive letter (`c:\` → `C:\`).
  - `canonical_lexical_path(raw_path)` / `normalize_path_key(raw_path)` — pure lexical normalization (no disk I/O; safe on deleted paths).
- **`FolderValidationResult` (frozen):** `valid: bool`, `root_path: str | None`, `resolved_path: Path | None`, `relative_path: str | None`, `reason: str | None`, `volume_id: str | None`.
- **`RootHealthResult` (frozen):** `status: str` (`"healthy" | "temporarily_unavailable" | "recovery_required"`), `reason: str | None`, `resolved_path: Path | None`, `volume_id: str | None`.
- **`PathValidator(root_dir=None, supported_extensions=None)`:**
  - Fields: `root_dir`, `_root_normcase`, `supported_extensions`, `_excluded_dirs`.
  - Methods: `path_key`, `canonical_path_str`, `normalize_path` (rejects empty, NUL, drive-relative `C:foo`, UNC unless `root_dir` is UNC, escaping relative `..`), `is_within_directory`, `to_relative`, `canonicalize_existing_case` (Win32 `FindFirstFileW` without following links), `resolve_root_path`, `is_reparse_point` (`S_ISLNK` or `FILE_ATTRIBUTE_REPARSE_POINT`), `inspect_chain` (checks every segment from anchor down), `is_excluded_relative`, `is_excluded_path`, `is_supported_file` (**rejects `~$` Office temp lock files**), `validate_folder_selection`, `classify_root_health` (maps Win32 disconnected errors `{2,3,20,21,55,67,1167,1231}` and access errors to `temporarily_unavailable`; missing/non-dir/reparse/volume mismatch to `recovery_required`), `is_path_monitored`.

### 8.3 `events.py`
- **`EventType(str, Enum)`:** `FILE_CREATED`, `FILE_MODIFIED`, `FILE_DELETED`, `FILE_MOVED`, `DIR_CREATED`, `DIR_DELETED`, `DIR_MOVED`, `RECONCILE_DIR`, `RECONCILE_FULL`. Properties: `is_directory_event`, `is_file_event`.
- **`MonitorEvent` (frozen dataclass — all 13 fields):**
  | Field | Type | Default | Meaning |
  |---|---|---|---|
  | `event_type` | `EventType` | required | Normalized event category. |
  | `path` | `str` | required | Target path (for moves: source path). |
  | `dest_path` | `str \| None` | `None` | Destination path for `FILE_MOVED` / `DIR_MOVED`. |
  | `is_directory` | `bool` | `False` | True for directory/reconcile events. |
  | `timestamp` | `float` | `time.monotonic()` | Event creation timestamp. |
  | `source` | `str` | `"watchdog"` | `"watchdog"`, `"reconciler"`, or `"dir_expand"`. |
  | `reason` | `str \| None` | `None` | e.g., `"buffer_overflow"`, `"access_denied"`, `"recovery_same_volume"`, `"directory_moved_into_scope"`. |
  | `attempt` | `int` | `0` | Retry attempt counter. |
  | `root_generation` | `int \| None` | `None` | Isolation generation. |
  | `src_doc_id` | `int \| None` | `None` | Scanned source `doc_info.id` for reconcile moves/deletes. |
  | `src_volume_id` | `str \| None` | `None` | Source `volume_id` for cross-path reconcile move verification. |
  | `src_file_id` | `str \| None` | `None` | Source `file_id` for cross-path reconcile move verification. |
  | `baseline_seq` | `int \| None` | `None` | Ledger sequence baseline captured before reconciliation scan. |
- Protocols: `EventSink` (`enqueue(event)`), `EventProvider` (`start()`, `stop()`, `is_running()`).

### 8.4 `event_handler.py`
- **`BigOneEventHandler(event_sink, validator, selected_roots=None, known_dirs=None, root_generation=None, on_root_error=None)`:**
  - Tracks `_known_dirs: set[str]` (protected by `_dirs_lock`, pre-seeded at startup from existing indexed doc parents to catch Windows `FileDeletedEvent`s for dotted directories like `v1.0`).
  - `on_created`: emits `DIR_CREATED` or `FILE_CREATED` (`must_exist=True`).
  - `on_modified`: ignores directories; emits `FILE_MODIFIED` (`must_exist=True`).
  - `on_deleted`: handles Windows quirk where deleted directories emit `FileDeletedEvent` (`norm.suffix == ""` or `_is_known_dir`).
  - `on_moved` translation matrix:
    | Source → Destination | Files | Directories |
    |---|---|---|
    | Monitored → Monitored | `FILE_MOVED(src → dest)` | `DIR_MOVED(src → dest)` |
    | Monitored → Unmonitored / unsupported / outside | `FILE_DELETED(src)` | `DIR_DELETED(src)` |
    | Unmonitored / outside → Monitored | `FILE_CREATED(dest)` | `RECONCILE_DIR(dest, reason="directory_moved_into_scope")` |
    | Unmonitored → Unmonitored | Ignored | Ignored |
  - `on_error(watch_path, reason)`: **always** calls `_on_root_error(watch_path, reason)` (including `"buffer_overflow"`, so startup reconciliation marks dirty) and enqueues `RECONCILE_DIR` (or `RECONCILE_FULL` if path invalid).

### 8.5 `event_queue.py` (Desired-State Ledger & Deduplicated Queue)

#### Enums
- **`DesiredState`:** `PRESENT`, `DELETED`, `UNKNOWN`.
- **`EntryStatus`:** `PENDING`, `PROCESSING`, `CLEAN`.

#### `LedgerEntry` (all 28 fields)
| Field | Type | Default | Meaning |
|---|---|---|---|
| `key` | `tuple[int, str]` | required | `(root_generation, normalized_path_key)`. |
| `path` | `str` | required | Canonical absolute lexical path. |
| `desired_state` | `DesiredState` | required | Latest desired index outcome. |
| `latest_seq` | `int` | required | Monotonic sequence of latest accepted logical change. |
| `content_seq` | `int` | `0` | Latest sequence touching content/deletion. |
| `path_seq` | `int` | `0` | Latest sequence touching path/move. |
| `live_seq` | `int` | `0` | Latest sequence from a live Watchdog event (`source != "reconciler"` and `origin_dir_seq is None`). |
| `status` | `EntryStatus` | `PENDING` | Lifecycle state. |
| `processing_seq` | `int \| None` | `None` | Sequence claimed by active worker attempt. |
| `queued` | `bool` | `False` | `True` iff present in `_ready_queue` / `_ready_set` (never `True` while `PROCESSING` or `CLEAN`). |
| `committing` | `bool` | `False` | Two-phase fence flag set during `begin_commit()` through `complete_attempt()`/`abort_commit()`. |
| `exhausted` | `bool` | `False` | `True` after terminal failure (stays `status=PENDING, queued=False`, never falsely `CLEAN`). |
| `retry_after` | `float \| None` | `None` | Monotonic timestamp for retry backoff ONLY (never ordinary debounce). |
| `attempt` | `int` | `0` | Retry count. |
| `last_error` | `str \| None` | `None` | Last error message. |
| `last_error_at` | `float \| None` | `None` | Monotonic timestamp of last error. |
| `failed_seq` | `int \| None` | `None` | Sequence that failed terminally. |
| `reason` | `str \| None` | `None` | Event reason. |
| `source` | `str` | `"watchdog"` | Event origin. |
| `last_event_type` | `EventType` | `FILE_MODIFIED` | Most recent normalized file event type. |
| `source_path` | `str \| None` | `None` | Original source path for pending `FILE_MOVED`. |
| `event_root_generation` | `int \| None` | `None` | Preserves `None` for unscoped queues vs explicit integer generation. |
| `move_id` | `int \| None` | `None` | Shared ID linking source and destination entries. |
| `move_role` | `str \| None` | `None` | `"src"`, `"dest"`, or `None`. |
| `peer_key` | `tuple[int, str] \| None` | `None` | Partner key of a linked move pair. |
| `origin_dir_key` | `tuple[int, str] \| None` | `None` | Originating directory ledger key if created by directory expansion. |
| `origin_dir_seq` | `int \| None` | `None` | Originating `dir_seq`; mismatch invalidates obsolete expanded child (cleared by direct live file edit). |
| `timestamp` | `float` | `0.0` | Latest event timestamp. |

#### `DirLedgerEntry` (all 16 fields)
`key`, `path`, `event_type`, `latest_seq`, `live_seq`, `dest_path`, `orig_src_dir` (preserves original root across chained `Reports → Archives → Docs` and `Reports → Archives → DELETE`), `status`, `processing_seq`, `queued`, `exhausted`, `retry_after`, `attempt`, `reason`, `source`, `timestamp`.

#### `_ControlEntry` (4 fields)
`key: tuple[str, str]`, `event: MonitorEvent`, `seq: int`, `retry_after: float | None`. Deduplicates `RECONCILE_DIR` (collapsing children into parents) and `RECONCILE_FULL` (subsumes all dir reconciliations).

#### `ClaimedWork` (frozen, 11 fields)
`kind` (`"file" | "dir" | "control"`), `key`, `claimed_seq`, `event`, `desired_state`, `peer_key`, `peer_claimed_seq`, `move_id`, `origin_dir_key`, `origin_dir_seq`, `orig_src_dir`.

#### `LedgerPublicationGuard`
Implements `PublicationGuard` bound to one `ClaimedWork`. Delegates `begin_commit()` / `abort_commit()` to `CoalescingEventQueue` under leaf lock `_cond`.

#### `CoalescingEventQueue` Key Behaviors & Rules
- **Single-entry invariant:** `_ready_queue` + `_ready_set` guarantee at most 1 waiting entry and 1 active `PROCESSING` entry per `(root_generation, path_key)`.
- **Zero ordinary debounce:** `debounce_seconds` parameter accepted for compatibility and ignored (`self.debounce_seconds = 0.0`).
- **Event transitions:**
  - `MODIFY → MODIFY → MODIFY` → `PRESENT`, 1 queued entry.
  - `CREATE → MODIFY` → `PRESENT` (preserves `FILE_CREATED` while `PENDING`).
  - `CREATE → DELETE` → **`DELETED` preserved** (never silently dropped).
  - `MODIFY → DELETE` → `DELETED`.
  - `DELETE → CREATE` → `PRESENT` (`FILE_MODIFIED`, supersedes deletion).
  - `MOVE(A → B)` → links `A` (`DELETED`, unqueued `src`) and `B` (`PRESENT`, queued `dest`) via `move_id`.
  - `MOVE(A → B) + MOVE(B → C)` → `B` unlinked as `DELETED`; `C` drives `A → C`.
  - `MOVE(A → B) + DELETE(B)` → unlinks `A`; both `A` and `B` queued as `DELETED`.
  - `MOVE(A → B) + CREATE(A)` → unlinks move pair so `A` indexes new file independently and `B` never deletes new `A`.
  - Case-only rename (`notes.txt → Notes.txt`) → `key == dest_key`, keeps `FILE_MOVED(source_path, dest_path)`.
- **Directory invalidation:** `DIR_DELETED` advances `dir_ledger` seq on the directory and nested dirs, eagerly retargets pending expanded children to `DELETED` (unlinking move sources back to `DELETED`), and invalidates in-flight expanded children lazily at `begin_commit()`. Unlinked peers stuck in `PROCESSING` are guaranteed to reset back to `PENDING` in `complete_attempt()`.
- **Dispatch gate:** `capture_baseline_seq()`, `set_hold_live_dispatch(held)`, `is_live_dispatch_held()`, `has_newer_live_event(path, baseline_seq)`, `get_live_state_snapshot(path, baseline_seq)`.
- **Recoverable terminal failures:** `exhausted_entries()` and `retry_failed(path=None, root_generation=None)`. Exhausted entries also recover automatically on any new live Watchdog event or reconciliation.

### 8.6 `reconcile_queue.py`
- **`_ReconcileEntry`:** `event`, `ready_at`, `seq`, `cycle_id`.
- **`ReconciliationQueue`:** Enforces **one active reconciliation cycle at a time**.
  - Key fields: `_pending`, `_in_flight`, `_in_flight_cycles`, `_cycle_id`, `_reconcile_waiters`, `_watchdog_active`, `_enqueueing`, `_cycle_pending_completion`, `_cycle_scan_succeeded`, `_cycle_cancelled`, `_cancelled_cycles`, `_cycle_is_full`, `_cycle_selection_version`, `_cycle_clean_recovery`, `_last_completed_clean_recovery`, `_cycle_protected_prefixes`, `_cycle_protected_paths`, `_last_protected_prefixes`, `_last_protected_paths`, `_completing`, `_follow_up_full`, `_follow_up_dirs`, `_root_generation`, `_cycle_generation`, `_cycle_gen_enforced`, `_cycle_baseline_seq`, `_startup_dirty`, `_startup_mode`, `_recovery_epoch`, `_on_notify`.
  - `try_acquire_watchdog_claimed(watchdog_queue)` atomically admits one ledger item only when `_cycle_busy_locked()` is `False`, setting `_watchdog_active = True`. `begin_cycle()` waits for active Watchdog item to finish cleanly without interrupting it.
  - `mark_startup_dirty(dir_path=None)` marks startup cycle dirty and records a full follow-up so the dispatch gate stays `HELD`.

### 8.7 `reconciler.py`
- **`ReconcileReport` (frozen, 20 fields):** `scope`, `scanned_files`, `unchanged`, `backfilled_file_ids`, `created`, `modified`, `renamed`, `deleted`, `skipped_errors`, `repaired_orphans`, `repaired_incomplete`, `selection_changed`, `cancelled`, `deferred`, `root_unavailable`, `recovery_required`, `clean_scan`, `protected_prefixes`, `protected_paths`, `duration_seconds`.
- **`_scan_root(...)`:** Iterative `os.scandir` skipping symlinks/junctions/reparse points, excluded dirs, unsupported files, and `~$` lock files; records inaccessible dirs into `inaccessible_prefixes` and access-denied files into `inaccessible_files` (never treated as deleted!).
- **`_match_offline_renames(...)`:** Pairs vanished `doc_info` rows with new files sharing unique `(volume_id, file_id)`, matching extension, confirmed missing source, and matching metadata. Unsafe `_match_subpath_fallback` has been **removed**.
- **Batched directory expansion:** `expand_directory_delete`, `expand_directory_create`, `expand_directory_move` (default `batch_size=200`). Checks `ledger.is_dir_seq_current(dir_key, dir_seq)` before every batch; preserves uncertain docs if destination traversal is incomplete/inaccessible; tags emitted file ops with `(origin_dir_key, origin_dir_seq)`.
- **Per-file parse errors vs. storage errors:** In `_dispatch()`, non-`OSError` parse failures log to `failed_files` + `protected_paths_out` and do **not** increment `fatal_errors_out` (only `sqlite3.Error` does), so individual corrupt/0-byte files cannot keep root recovery stuck forever.
- **Obsolete recovery cleanup:** `finalize_recovery_cleanup()` persists obsolete IDs via `folder_store.begin_obsolete_cleanup()` (preserving protected inaccessible subtrees/files) and calls `drain_pending_cleanup(batch_size=200)`, which deletes in batches, runs `repair_consistency()`, clears old-root `failed_files`, and calls `complete_root_recovery()`.

### 8.8 `watcher.py`
- `_make_safe_emitter_class(on_error)`: Windows `WindowsApiEmitter` subclass catching `ReadDirectoryChangesW` exceptions (calls `on_error` + sleeps `0.5s`) and empty reads while running (calls `on_error(..., "buffer_overflow")`).
- **`WatchdogWatcher`:** Fields `folder_store`, `event_sink`, `validator`, `_observer_factory`, `_on_root_error`, `_lock` (`threading.RLock`), `_observer`, `_watched_paths`, `_selected_root`, `_current_generation`, `handler`. `refresh_watches()` restarts observer only when root/generation/liveness changes.

### 8.9 `worker.py`
- **`IndexingWorker`:** Single daemon thread named `BigOneIndexingWorker`.
  - Priority: `ReconciliationQueue` (Priority 1) → `CoalescingEventQueue` (Priority 2, gated by `hold_live_dispatch`).
  - `_check_reconcile_completion()`: handles `finalize_recovery_cleanup`, follow-up full/dir scans (keeping dispatch gate `HELD` with fresh `capture_baseline_seq()`), and releases `startup_mode(False)` + `set_hold_live_dispatch(False)` **only** when `is_full`, `scan_succeeded`, `not was_cancelled`, `not selection_changed`, `not has_follow_up()`, `not is_active()`, and `rec_state == RECOVERY_ACTIVE`.
  - **Cross-path reconciliation move matrix** (evaluated on reconcile `FILE_MOVED(A → B)` with `baseline_seq`):
    | `A.live_seq > baseline` | `B.live_seq > baseline` | Worker Action |
    |---|---|---|
    | No | No | Coordinated `rename_or_move(A → B)`. |
    | Yes | No | Leaves `A` untouched for live `A`. Calls `rename_doc_by_id(src_doc_id, B, require_metadata_match=False)` to keep `B`'s moved doc (or indexes `B` fresh on identity mismatch). |
    | No | Yes | If live `B` is `PRESENT`, attempts `rename_doc_by_id(..., require_metadata_match=True)` for zero-cost reuse; otherwise deletes `src_doc_id` if `A` is definitely missing so live `B` handles `B` cleanly. |
    | Yes | Yes | Skips both endpoints; live events win when gate opens. |
  - **Live `FILE_DELETED` safety:** Re-stats target; if `inaccessible`, returns `unknown_inaccessible` (preserves doc as `UNKNOWN`).
  - **Error handling:** `unknown_inaccessible`/`stale_modified` retry up to `retry_attempts` then set `exhausted=True, desired_state=UNKNOWN` + `failed_files`. Unexpected exceptions in reconcile mode mark `add_protected_path` (only `sqlite3.Error` calls `mark_cycle_error`).

### 8.10 `folder_store.py`
- **`RecoveryTransitionResult` (frozen):** `ok`, `validation`, `recovery_state`, `same_volume`, `root_generation`, `previous_root`, `previous_volume_id`, `reason`.
- **`AmbiguousRootMigrationError`:** Raised when legacy `monitored_folders` has multiple non-nested enabled roots (data preserved for user choice).
- **4 legacy migration rules:** (1) 0 enabled → `UNCONFIGURED`; (2) 1 enabled → migrated; (3) multiple nested → single common ancestor; (4) non-nested multiple → preserved untouched, raises `AmbiguousRootMigrationError`.
- **`match_failed_paths(paths, query, limit=5, exclude_paths=None)`:** Exact normalized alphanumeric token match on basename.
- **`get_recovery_info()` dict keys:** `recovery_state`, `recovery_required`, `setup_required`, `temporarily_unavailable`, `selected_root`, `root_volume_id`, `root_generation`, `searchable_generation`, `previous_root`, `previous_volume_id`, `last_health_reason`, `pending_cleanup_count`, `recovery_prompt`, `search_enabled`, `search_unavailable_reason`, `search_message`.

### 8.11 `monitor_manager.py`
- **`MonitorManager`:** Acquires `ProcessOwnershipLock`, constructs `PathValidator`, `Bm25Search`, `SemanticSearch`, `IndexManager`, `FolderStore`, `ReconciliationQueue`, `CoalescingEventQueue`, `Reconciler`, `WatchdogWatcher`, `IndexingWorker`.
- **Startup order:** see [Section 3.2](#32-mandatory-startup-sequence--dispatch-gate).
- **`_periodic_loop()`:** Polls every `periodic_poll_seconds` (`60.0s` default) or immediately on `_health_wake`. Syncs external CLI state changes, drains `CLEANING_OBSOLETE`, checks root health, retries incomplete recoveries (`recovery_retry_interval=300.0s`). **Automatic periodic full reconciliation is disabled.**
- **`wait_until_idle(timeout=5.0)`:** Waits until `not reconcile_queue.is_active()`, `not has_pending_completion()`, `not watchdog_queue.is_live_dispatch_held()`, `pending_count() == 0`, and `in_flight_count() == 0`.
- **`status()` extra keys** (merged with `get_recovery_info()`): `running`, `watcher_running`, `worker_running`, `watched_paths`, `selected_root`, `pending_migration_roots`, `selection_version`, `indexed_documents`, `vector_chunks`, `reconcile_active`, `reconcile_pending`, `watchdog_pending`, `watchdog_in_flight`, `failed_files`, `last_reconciled_at`, `worker_processed_count`, `daemon_running`.

### 8.12 `background.py`
- **`StartupTaskResult` (frozen):** `ok`, `task_name` (default `"BigOneUserMonitor"`), `command`, `returncode`, `stdout`, `stderr`.
- Task Scheduler helpers: `resolve_background_python`, `build_startup_task_command` (`/SC ONLOGON /RL LIMITED /F`), `install_startup_task`, `uninstall_startup_task`, `query_startup_task`.

---

## 9. Concurrency, Lock Ordering & Consistency Guarantees

### 9.1 Strict 5-Level Lock Hierarchy (No Inversions)

```text
1. MonitorManager._lifecycle_lock     (lifecycle/recovery transitions; never held by Watchdog)
2. IndexManager._document_locks       (sorted normalized paths; storage layer only; never held by Watchdog)
3. IndexManager._write_lock           (same RLock as FolderStore._lock via get_connection_lock(conn))
4. ReconciliationQueue._cond          (cycle state, follow-up dirty flags, Watchdog slot handoff)
5. CoalescingEventQueue._cond         (STRICT LEAF LOCK: ledger, dir_ledger, committing flag, dispatch gate)
```

- `_on_notify` calls only `self._wake.set()` (`threading.Event`).
- Watchdog callbacks acquire **only level 5** (microseconds, zero disk/DB I/O).
- `MonitorManager.search()` uses an isolated `mode=ro` WAL SQLite connection (never blocks on level 3).

### 9.2 Crash Recovery Matrix (`operation_journal`)

| Phase Found on Restart | Storage State | Idempotent Recovery Action |
|---|---|---|
| `PREPARED` | `staged_doc_id` not in `doc_info`; LanceDB may have 0 or partial rows; `superseded_doc_ids` intact. | Delete `staged_doc_id` from LanceDB (if present) → mark `ROLLED_BACK`. |
| `VECTORS_STAGED` | `staged_doc_id` in LanceDB, not in SQLite; `superseded_doc_ids` intact. | Delete `staged_doc_id` from LanceDB (if present) → mark `ROLLED_BACK`. |
| `SQLITE_COMMITTED` | SQLite committed new doc (or deleted old); old vectors may still exist in LanceDB. | Delete `superseded_doc_ids` from LanceDB (if present) → mark `DONE`. |
| `DONE` / `ROLLED_BACK` | Complete. | Prune terminal rows beyond `OPERATION_JOURNAL_HISTORY_LIMIT` (`500`). |

### 9.3 TOCTOU Linearizability
- **Case A (Event 102 arrives before `begin_commit()`):** Worker(101) sees `latest_seq (102) != 101` → aborts, deletes `staged_doc_id`, marks `ROLLED_BACK`, immediately processes 102.
- **Case B (Event 102 arrives while SQLite commit runs after `committing = True`):** Watchdog writes `latest_seq = 102` without blocking. Worker finishes committing 101, then `complete_attempt(101)` sees `102 != 101` → **does not mark `CLEAN`**, re-queues once, immediately runs 102. Linearized as `[101, 102]`.
- **External filesystem caveat:** No user-mode lock spans NTFS + SQLite + LanceDB; an external write occurring *after* `final_meta = os.lstat()` and *before* Watchdog delivers its notification converges when the in-transit Watchdog event arrives (or via overflow reconciliation).

### 9.4 Vector Eligibility Proof
Uncommitted `staged_doc_id` vectors **cannot** be returned by `SearchEngine.search()` for two independent reasons:
1. In enforced mode, `resolve_eligible_document_ids()` selects only IDs committed in `doc_info WHERE search_generation = ?`, and `SemanticSearch.semantic_search()` applies `.where("document_id IN (...)", prefilter=True)`.
2. `retrive_docs()` executes an `INNER JOIN` on `bm25_chunk_stats` and `doc_info`, dropping any chunk absent from SQLite even if `allowed_doc_ids=None` (legacy/unenforced mode).

Because `RENAME_FIRST_CHUNK` also stages under a brand-new `staged_doc_id`, `old_doc.id` is never mutated in LanceDB and staged rename vectors never consume candidate slots.

---

## 10. Real-World Edge Cases & Failure Handling

- **Office temp files (`~$*.docx`, etc.):** Ignored in `PathValidator.is_supported_file()`.
- **Empty/corrupt PDF or malformed DOCX:** Recorded in `failed_files` and `protected_paths`; does **not** set `fatal_errors_out` or block root recovery completion (only `sqlite3.Error` does).
- **Locked files (`WinError 32/33`, `PermissionError`):** Retried up to `MONITOR_FILE_RETRY_ATTEMPTS` (`5`) with `MONITOR_FILE_RETRY_DELAY_SECONDS` (`0.5s`) backoff; on exhaustion marked `exhausted=True, desired_state=UNKNOWN`, persisted in `failed_files`, existing indexed doc preserved, startup dispatch gate still unblocks.
- **Recovery out of `UNKNOWN` / `exhausted`:** (1) new live Watchdog event on path, (2) startup/manual reconciliation, (3) root recovery returning to `ACTIVE`, or (4) `watchdog_queue.retry_failed(path=...)`.
- **Inaccessible child directory:** Recorded in `inaccessible_prefixes` and `failed_files`; existing indexed docs underneath are **preserved** (never treated as deleted).
- **Hardlinks:** Secondary live copy sharing `(volume_id, file_id)` gets `file_id = NULL` in `doc_info` via `_resolve_insert_identity()`.
- **Case-only Windows rename (`notes.txt → Notes.txt`):** Handled as `key == dest_key`, preserving `FILE_MOVED` so metadata casing updates without re-embedding.
- **Deleted dotted directories (e.g., `v1.0`):** Pre-seeding `_known_dirs` from indexed doc parents allows `on_deleted` to emit `DIR_DELETED` even though Windows sends `FileDeletedEvent`.
- **Watchdog `buffer_overflow`:** During startup, marks cycle dirty and re-runs full reconciliation with a fresh `baseline_seq` while keeping dispatch gate `HELD`. During live mode, triggers `RECONCILE_DIR`/`RECONCILE_FULL`.

---

## 11. CLI Commands, Exit Codes & Python API

**IMPORTANT:** Global flags go **before** the subcommand.

### Global Flags
- `--db <path>` (default: `search.db`)
- `--lancedb <dir>` (default: `cache/lancedb`)
- `--root <dir>` (default: `Path.home()`)
- `--verbose` (enables `DEBUG` logging)

### Subcommands

| Command | Lock? | Flags / Behavior |
|---|---|---|
| `setup <path>` | Exclusive | Configures the single fixed parent folder once. |
| `run` | Exclusive | Starts full monitor pipeline (`--once` runs startup recovery + reconciliation, waits until idle, exits; `--interval <sec>`; `--debounce <sec>` is a deprecated no-op that logs a warning). |
| `recover [path]` | Exclusive | No path: prints recovery JSON. With path: relocates root (`--initiate` starts recovery from an active root; `--apply` runs full recovery reconciliation & cleanup immediately). |
| `reconcile` | Exclusive | Direct one-shot reconciliation (note: after a crash, prefer `run --once` so `operation_journal` recovery runs first). |
| `root show` | Read-only | Prints configured root, `selection_version`, `daemon_running`, recovery metadata. |
| `status` | Read-only | Prints recovery info, `indexed_documents`, `vector_chunks`, `failed_files`, `last_reconciled_at`. |
| `failed` | Read-only | Prints JSON list of `failed_files`. |
| `search <query>` | Read-only | Hybrid search (`--limit <int>`, default `5`). Exits `3` with JSON error if search is disabled during recovery. |
| `startup {install,uninstall,status}` | None | Manages Windows Task Scheduler logon task (`--task-name`, default `BigOneUserMonitor`; `install` accepts `--interval`). |

### Exit Codes
- `0`: success
- `1`: Task Scheduler failure / non-Windows OS
- `2`: rejected root selection / recovery path / invalid CLI command
- `3`: `ProcessLockError` (another Big-one process owns the DB), `AmbiguousRootMigrationError`, or `SearchUnavailableError`

### Common Playbook
```powershell
# Initial setup
.\.venv\Scripts\python.exe -m app.monitoring setup "C:\Users\DHANUSH\Documents"

# Foreground monitor with debug logs
.\.venv\Scripts\python.exe -m app.monitoring --verbose run

# One-shot startup recovery + reconciliation
.\.venv\Scripts\python.exe -m app.monitoring --verbose run --once

# Read-only commands (safe while monitor runs)
.\.venv\Scripts\python.exe -m app.monitoring status
.\.venv\Scripts\python.exe -m app.monitoring search "budget forecast" --limit 5
.\.venv\Scripts\python.exe -m app.monitoring failed
.\.venv\Scripts\python.exe -m app.monitoring root show

# Root relocation (stop running monitor first)
.\.venv\Scripts\python.exe -m app.monitoring recover "C:\Users\DHANUSH\Downloads" --initiate --apply
# Re-apply after fixing/removing issues (do NOT pass --initiate again):
.\.venv\Scripts\python.exe -m app.monitoring recover "C:\Users\DHANUSH\Downloads" --apply
```

### Python API
```python
from app.monitoring.monitor_manager import MonitorManager

with MonitorManager() as mgr:
    mgr.wait_until_idle(timeout=30.0)
    results = mgr.search("quarterly report", limit=5)
    info = mgr.status()
    report = mgr.trigger_reconciliation()  # manual reconcile; search stays enabled
```

---

## 12. Test Suite Map & Verification Status

### Active V1 Test Modules (`unittest`)
- `tests/test_monitoring_step1.py` — `PathValidator`, `FolderStore`, single-root migration rules 1–4.
- `tests/test_index_manager_step2.py` — `IndexManager` lifecycle, locking, hardlinks, unique-`staged_doc_id` chunk-0 renames across TXT/DOCX, extension changes, failed-name search.
- `tests/test_event_queue_step3.py` — ledger protocol, zero-debounce dedup, `CREATE→DELETE`, chained moves, dir/reconcile dedup, in-flight isolation, retry scheduling.
- `tests/test_watcher_step4.py` — `BigOneEventHandler`, `WatchdogWatcher`, boundary translations, error handling.
- `tests/test_reconciler_step5.py` — iterative scan, offline rename matching, inaccessible subtree preservation, periodic helper.
- `tests/test_monitor_manager_step6.py` — full lifecycle, live CRUD/rename/move/delete/search, root switches.
- `tests/test_worker_priority_review.py` — reconciliation priority over Watchdog, handoff wait, persistent failures, shutdown retry safety.
- `tests/test_reconciliation_cancellation_review.py` — selection-change cancellation, queue-mode dir moves, ACL/sharing violations, exception survival.
- `tests/test_root_recovery.py` — temp unavailability, missing root, volume mismatch, same/cross-volume recovery, cancel recovery, crash-interrupted cleanup retry.
- `tests/test_safety_isolation_fixes.py` — generation isolation, `InFlightSearchGate`, prepare-before-delete, startup cleanup retry.
- `tests/test_final_recovery_and_multiprocess.py` — `ProcessOwnershipLock`, CLI multiprocess coordination.
- `tests/test_lancedb_search.py` — LanceDB hybrid search regression.
- `tests/test_journal_and_repair_stage1.py` — durability PRAGMAs, orphan LanceDB high-water IDs, crash recovery at `PREPARED`/`VECTORS_STAGED`/`SQLITE_COMMITTED` (idempotency ×3), bounded batched tail copy, missing-identity reuse refusal, `repair_consistency()` chunk-ID sets & active staged ID skip, bounded journal pruning.
- `tests/test_ledger_and_publication_stage2.py` — zero debounce & single-entry invariant, `CREATE→DELETE`/`DELETE→CREATE`, TOCTOU Case A & Case B, `st_mtime_ns` mismatch rollback, `UNKNOWN`/`exhausted` recovery via `retry_failed()` and live event.
- `tests/test_moves_dirs_and_startup_gate_stage34.py` — rapid move chains & source recreate, mid-expansion `DIR_DELETED` invalidation (in-flight + pending + unlinked peer), chained `Reports → Archives → Docs`, incomplete dir traversal preservation, live edit clearing `origin_dir_seq`, cross-path reconciliation move matrix, startup baseline-before-Watchdog ordering, `buffer_overflow` dirty re-scan.
- `tests/test_control_pipe_and_hooks.py` — Named Pipe DACL/protocol/concurrency/clean stop, mini-batch `_encode_lock` interleaving, `reveal_in_explorer` quoting, end-to-end daemon RPC.
- `tests/test_gui_client.py` — PySide6 thin-client import isolation, viewmodels (`RECOVERING_SAME_VOLUME` included), stale-search rejection, two-process lifecycle rules.
- `tests/test_batch_a_monitoring_bugfixes.py` — `live_dispatch_held` release, `RECOVERING_*` preservation, move unlink/re-enqueue, `stale_dir` peer release, `DIR_DELETED` `dest_path` matching, stale `dir_expand` guard, `transient_error_files` protection, `from_reconcile` retry/protection, shutdown guard, `#` URI escaping.
- `tests/test_batch_b_storage_bugfixes.py` — empty-chunk publication fence, non-terminal failed staged cleanup, orphan BM25 repair, `SemanticSearch(read_only=True)` + `optimize()` on 0 rows, `IndexBuild` clear order & orphan HWM, legacy DB without `search_generation`.
- `tests/test_batch_d_retrieval_extraction_bugfixes.py` — space-splitting punctuation, apostrophe-safe stopwords, generation-scoped capped fuzzy BM25, `HybridSearch` dedup/limit/zero-weight guards, `chunking()` bounds, UTF-16/UTF-8-BOM/CP1252 & DOCX table extraction.

### Run Command
```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_monitoring_step1 tests.test_index_manager_step2 tests.test_event_queue_step3 tests.test_watcher_step4 tests.test_reconciler_step5 tests.test_monitor_manager_step6 tests.test_worker_priority_review tests.test_reconciliation_cancellation_review tests.test_root_recovery tests.test_safety_isolation_fixes tests.test_final_recovery_and_multiprocess tests.test_lancedb_search tests.test_journal_and_repair_stage1 tests.test_ledger_and_publication_stage2 tests.test_moves_dirs_and_startup_gate_stage34 tests.test_control_pipe_and_hooks tests.test_gui_client tests.test_batch_a_monitoring_bugfixes tests.test_batch_b_storage_bugfixes tests.test_batch_d_retrieval_extraction_bugfixes
```

### Latest Verified Results
- Earlier full 132-test V1 suite (after Stages 1–5): **`132/132` OK** (`80.020s`).
- Auto-compaction + dev/toolchain exclusion batch: **`23/23` + `70/70` = `93/93` OK**.
- Post-audit bugfix batches (`2026-12-31`):
  - **Batch A:** `test_batch_a_monitoring_bugfixes` **11/11**, ledger/reconciler/worker group **49/49**, `test_root_recovery` standalone **10/10**, final/safety/manager/step1 group **36/37** *(pre-existing stale assertion `tests/test_monitor_manager_step6.py:276` expects disabled periodic full reconciliation)*.
  - **Batch B:** `test_batch_b_storage_bugfixes` **6/6**, journal/step2/lancedb/safety **44/44**.
  - **Batch C:** `npm run build` (`1.31s`), `npx tauri build --no-bundle` (`1m 00s`, 0 errors/warnings), `tests.test_gui_client` **5/5** (`12.340s`).
  - **Batch D:** `test_batch_d_retrieval_extraction_bugfixes` **5/5** (`0.171s`), storage/journal/search regression **50/50** (after updating `tests/test_index_manager_step2.py:532` for binary open inside `extract_text()`; standalone `test_index_manager_step2` **12/12**).
- *(Note: Python 3.14.0 on Windows can occasionally hit `Fatal Python error: _PySemaphore_Wakeup: parking_lot: ReleaseSemaphore failed` inside `watchdog.observers.api.stop()` when running many observer-creating suites inside a single process; splitting suites avoids it.)*
- *(The remaining 11 `tests/test_*.py` files belong to the archived V2 `service/` + `app/ipc/` design.)*

---

## 13. Known Limitations & Deferred Items

1. **No schema migration for `st_mtime_ns`:** In-memory pre-publication checks compare exact `(st_size, st_mtime_ns)`, while persisted `doc_info.modified_time` remains `REAL` (`st_mtime`, `_MTIME_EPSILON = 1e-6`).
2. **SQLite ASCII `LOWER(path)`:** `IndexManager.get_document_by_path()` falls back to `LOWER(path) = ?`, which only case-folds ASCII (Windows `os.path.normcase` handles full Unicode).
3. **Deprecated `--debounce` flag:** Kept as a logged no-op for backward compatibility; can be removed later.
4. **OneDrive cloud placeholders & corrupt files:** OneDrive online-only placeholders (`[Errno 22] Invalid argument`), 0-byte PDFs, and malformed `.docx` files are safely skipped and recorded in `failed_files` rather than crashing; cloud hydration/download is intentionally out of scope.
5. **Pre-existing stale test:** `tests/test_monitor_manager_step6.py:276` still expects automatic periodic full reconciliation (intentionally disabled).
6. **Hard-kill & overflow stress testing:** Crash recovery is verified via simulated journal phase states and fresh `IndexManager` instances; real OS `SIGKILL`/power-cut and multi-thousand-file NTFS `ReadDirectoryChangesW` buffer-overflow stress tests are not yet automated.
7. **Literal `"target"` exclusion trade-off:** `MONITOR_EXTRA_EXCLUDED_DIR_NAMES` excludes any folder literally named `target` (e.g., Rust build output), which would also skip a personal folder named `target` inside the monitored root.
8. **Deferred low-severity audit items** *(tracked in [CHANGELOG_BUGFIXES.md](CHANGELOG_BUGFIXES.md))*: `on_moved()` temporary dest inaccessibility, dotted intermediate `known_parents` seeding, restarting dead Watchdog without reconciling, `ControlPipeClient` response cap/buffer reset, shutdown waiting on active RPC handlers, `recover_root` validating path before `initiate_recovery`, `is_process_lock_held()` shared lock, `control_pipe_name` SID + `FILE_FLAG_FIRST_PIPE_INSTANCE`, `NotADirectoryError` classification, `DaemonProcessMonitor` event wakeup, double-`lstat` in `IndexManager`, `SemanticSearch` `np.isfinite`/duplicate-copy guards, Tauri per-DB single-instance lock, and PySide6 fallback parity items (including `open_files.py` allowlist).
9. **Out of scope / not implemented yet:** ONNX INT8 embedding quantization, multi-worker indexing, full-file SHA-256 hashing, archived V2 USN service.

---

## 14. Two-Process Desktop GUI & Named Pipe IPC

Big-one runs strictly as **two local processes** sharing **one copy of `all-MiniLM-L6-v2` in RAM**:

1. **Headless Python Daemon** (`pythonw.exe -m app.monitoring run`) — owns SQLite, LanceDB, Watchdog, the single `IndexingWorker`, the embedding model, and `ControlPipeServer`.
2. **Thin Desktop Client** — primary **Tauri v2 + React** (`ui/src-tauri/target/release/big-one-ui.exe`, ~9.44 MB), plus the optional **PySide6-Essentials** fallback (`app/gui/`). Never touches `search.db`, LanceDB, or PyTorch directly.

**Process lifecycle rules:**
- Closing the GUI window **detaches pipes asynchronously** (never blocking the UI thread) and leaves the daemon running.
- Killing the daemon in Task Manager causes the GUI's OS-level PID watcher (`OpenProcess`/`WaitForSingleObject`, 0% CPU) to notify the UI and exit cleanly.
- Choosing **Stop Engine & Quit** (Settings or tray) sends `"shutdown"` over the fast **`status_pipe`** lane (never blocked by slow searches or model loading) and closes both processes.

### 14.1 Named Pipe Protocol (`app/monitoring/control_pipe.py`)
- **Pipe path:** `\\.\pipe\BigOneControl-<first 16 hex of SHA-256(canonical_db_key)>` (matched identically between Python `control_pipe_name()` and Rust `daemon::pipe_name_for_db()`, including UNC and relative/non-existent paths).
- **Security:** Current-user-SID DACL + `PIPE_REJECT_REMOTE_CLIENTS` + 1 MB request cap + `CancelIoEx` on `stop()`.
- **Dual client lanes:**
  - `status_pipe`: `hello`, `ping`, `status`, `warmup` (non-blocking GUI-open model preload; daemon stays cold at login when nothing changed offline, and **never unloads** once loaded), `root_show`, `failed_list`, `journal_history`.
  - `action_pipe`: `search`, `setup`, `reconcile`, `check_health`, `retry_failed`, `initiate_recovery`, `recover_root`, `cancel_recovery`, `retry_cleanup`, `shutdown` *(note: `"shutdown"` is sent on `status_pipe` for instant exit)*.
- **Lock-free startup readiness:** `ControlPipeServer.start()` runs *before* `MonitorManager.__init__()` (after `ProcessOwnershipLock.acquire()`), answering `hello`/`ping`/`status` immediately from a startup snapshot (`starting_up: true`) so clients never fail with `os error 2` during DB repair or initial scan.
- **Standalone CLI `reconcile`:** Now calls `recover_operation_journal()` before running `Reconciler.reconcile_all(apply_directly=True)`.

### 14.2 Tauri v2 + React Architecture (`ui/`)
- **Rust backend (`ui/src-tauri/src/`):**
  - `main.rs` — minimal Tauri launcher calling `big_one_ui_lib::run()`.
  - `pipe.rs` — zero-`unsafe` JSON-lines Windows Named Pipe client (`OpenOptions`).
  - `daemon.rs` — `find_project_root()`, `resolve_db_path()`, `canonical_db_key()` (`resolve(strict=False)` + `\\?\UNC\` handling), `spawn_detached_daemon()` (forwards `BIGONE_LANCEDB_DIR`/`BIGONE_ROOT_DIR` and returns `Child` to detect startup crashes immediately), `watch_daemon_exit()` (single annotated `unsafe` block).
  - `actions.rs` — canonicalized allowlist for `open_file` (`.pdf/.docx/.txt/.md` inside `selected_root`/`failed_files`) and `reveal_file` (`raw_arg` `/select,"<path>"` handling spaces/commas and drive roots like `C:\`), plus non-blocking per-user Windows logon startup via `reg.exe` under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` (zero admin rights; legacy Task Scheduler entries still detected/cleaned on disable, `CREATE_NO_WINDOW`, `stderr` → `stdout` error fallback).
  - `lib.rs` — dual lanes, `connect_lock`, `1200 ms` probe + `90 s` startup wait, `hello.ok` check, `watched_pid` tracking, `async fn` + `spawn_blocking` commands, async pipe detach on close, direct Rust tray handlers for `stop_all` and `reconcile`, single-instance plugin.
- **React frontend (`ui/src/`):**
  - `types.ts` — TypeScript interfaces + `SEARCH_DISABLED_STATES` (including `RECOVERING_SAME_VOLUME`).
  - `api.ts` — typed `invoke()` wrappers and Tauri event listeners.
  - `App.tsx` — `visibilitychange`-safe adaptive polling (`500 ms` busy / `2000 ms` idle), `200 ms` typing debounce (cancelled on `Enter`/`Search` click), `StrictMode`-safe event registration, `isSearching` / `searchError` / `actionError` states, automatic query retry after `starting_up`, stale-response sequence fencing across clears and disabled states, `Ctrl+K`/`Ctrl+F`/`Ctrl+R`/`Esc` shortcuts.
  - `components/` — `StatusBar.tsx` (shows live `current_chunk_done / current_chunk_total`), `ResultCard.tsx`, `SetupView.tsx`, `RecoveryModal.tsx`, `DiagnosticsModal.tsx` (Failed Files synced live, Engine Metrics, Operation Journal with integer `op_id`), `SettingsModal.tsx` (theme, limit, auto-start, logon task guarded until loaded, Stop Engine & Quit).
- **Space-safe Reveal:** Both `ui/src-tauri/src/actions.rs` and `open_files.py` pass `/select,"<path>"` without wrapping the whole token in quotes and without `shell=True`.

---

## 15. Golden Retrieval Evaluation, Benchmarks & Storage Compaction

Detailed numbers live in [BENCHMARKS.md](BENCHMARKS.md) and [CHANGELOG_RETRIEVAL.md](CHANGELOG_RETRIEVAL.md).

### 15.1 Retrieval Quality (`evals/eval_retrieval.py`)
- **Synthetic Golden Corpus (`20` docs, `38` positive + `4` negative queries):**
  - `hybrid_old` → `hybrid` v3: `Hit@1 = 1.000`, `Rec@5 = 0.991 → 0.987`, `MRR@5 = 1.000`, `NDCG@5 = 0.987 → 0.985`, **negative mean RRF `0.0240 → 0.0041` (`-82.9%`)**.
- **Real `D:\` Corpus (`2,050` docs, `40,888` compacted chunks, `22` positive + `4` negative queries):**
  - `hybrid_old` *(before)*: `Hit@1 = 0.500`, `MRR@5 = 0.642`, `NDCG@5 = 0.690`, `med = 1,115.8 ms`, `p95 = 1,259.1 ms`.
  - `hybrid` v2 *(Round 1: fast unfiltered path, `rrf_search_docs`, `SEMANTIC_MIN_COSINE=0.36`, `FILENAME_MATCH_BOOST=0.004`)*: `Hit@1 = 0.682`, `MRR@5 = 0.765`, `NDCG@5 = 0.766`, `med = 384.3 ms`.
  - **`hybrid` v3 *(Round 2: bounded fuzzy BM25 + multi-term gate, equal `1.0/1.0` RRF)*:** **`Hit@1 = 0.727`**, **`MRR@5 = 0.788`**, **`NDCG@5 = 0.783`**, **`med = 375.0 ms` (`3.0×` faster)**, `p95 = 488.1 ms`.
- **Re-run evals anytime:**
  ```powershell
  .\.venv\Scripts\python.exe -m evals.eval_retrieval
  .\.venv\Scripts\python.exe -m evals.eval_retrieval --db search.db --lancedb cache/lancedb --dataset evals/user_golden_dataset.json
  ```

### 15.2 Live Memory & Compaction Highlights (`BENCHMARKS.md`)
- **GUI Memory (`USS` / `Private`):** Tauri host `2.6 MB / 7.6 MB`; WebView2 (`6` procs) `63.1 MB / 203.1 MB`; **Total GUI `65.8 MB / 210.8 MB`**.
- **Earlier `D:\` offline LanceDB compaction (`40,888` chunks):** `258.72 MB` (`6,538` files) → `60.31 MB` (`4` files, `198.41 MB` freed); vector search `222.24 ms → 85.91 ms` (`2.6×` faster).
- **Automatic online compaction:** `IndexManager.maybe_optimize()` runs after reconciliation (`force=True`) and every `50` incremental `JOURNAL_DONE` writes (`force=False`) with a `120 s` retention window.

### 15.3 Clean Rebuild & Disk Reclaim (`2026-12-31`, `C:\Users\DHANUSH`)
After moving `selected_root` from `D:\` to `C:\Users\DHANUSH` and shipping Batches A–D, SQLite held `115.54 MB` of empty freelist pages (`auto_vacuum = 0`) and LanceDB held `64.04 MB` (`510` files) of old versions. Running a clean rebuild + LanceDB `optimize(cleanup_older_than=0)` + SQLite `wal_checkpoint(TRUNCATE)` + `VACUUM` produced:
- **`search.db`:** `118.98 MB` → **`2.31 MB`** (`-98.1%`, `freelist_count = 0`, `integrity_check = ok`, `wal = 0.00 MB`).
- **`cache/lancedb/`:** `64.04 MB` (`510` files) → **`2.15 MB`** (`4` files, `1` version, `-96.6%`).
- **Total on disk:** `183.02 MB` → **`4.46 MB`** (`-97.6%`, **`178.56 MB` freed**; `216.42 MB` vs. the earlier `33.40 MB` WAL).
- **Index counts:** `126` docs (up from `120`), `1,446` BM25 chunks ↔ `1,446` LanceDB rows (1:1 parity), `70,781` postings, `10,492` distinct terms, `23` failed (`21` OneDrive placeholders, `1` empty PDF, `1` malformed DOCX). Total rebuild time: `107.90s`.
- **Tokenization verification:** previously swallowed terms `'id'` (`67` chunks) and `'well'` (`20` chunks) are now indexed and searchable.

---

## 16. Post-Audit Hardening & Bugfix Summary (Batches A–D)

Full per-item root causes, line references, and test counts are recorded in [CHANGELOG_BUGFIXES.md](CHANGELOG_BUGFIXES.md).

| Batch | Scope | Key Bugs Fixed | Verification |
|---|---|---|---|
| **Batch A** | Monitoring, Desired-State Ledger & Recovery (`monitor_manager.py`, `worker.py`, `folder_store.py`, `event_queue.py`, `reconciler.py`, `background.py`) | Permanent `live_dispatch_held` deadlock; `TEMPORARILY_UNAVAILABLE` overwriting `RECOVERING_*`; invalid target not aborting recovery; orphaned move sources on dest replacement; `preserve_move` link drop; linked peer stuck in `PROCESSING` on `stale_dir`; `DIR_DELETED` matching `DIR_MOVED` by `orig_src`; stale `dir_expand` overwriting newer live events; cross-dir `origin_dir_key` leak; inaccessible/transient error files dropped from protection; `from_reconcile` ignoring `unknown_inaccessible`/`stale_modified`; shutdown marking entries `CLEAN`; unescaped `#`/`?`/`%` SQLite URIs. | `11/11` + `49/49` + `10/10` + `36/37` *(1 pre-existing stale test)* |
| **Batch B** | Storage, Operation Journal & LanceDB (`index_builder.py`, `index_manager.py`, `semantic_search.py`, `main.py`, `search_policy.py`, `search_engine.py`, `retrieval.py`, `keyword_search.py`) | `IndexBuild` HWM/orphan chunk-ID collisions, clear ordering, and mid-file commits; `main.py` skipping recovery/repair & URI escaping; `index_file()` empty-chunk deletion bypassing publication fence; failed staged cleanup wrongly marking `ROLLED_BACK`; `RENAME_META` missing `rowcount == 1` & `_update_first_chunk_on_rename()` resurrection guard; orphan BM25 cleanup in `repair_consistency()`; `optimize()` counter reset; `SemanticSearch` `read_only` guard, `_pending_lock`, `optimize()` on 0 rows, `.limit(None)` scans; shared `resolve_doc_generation_column()` legacy DB fallback. | `6/6` + `44/44` = **`50/50` OK** |
| **Batch C** | Tauri Rust & React UI (`actions.rs`, `daemon.rs`, `lib.rs`, `types.ts`, `App.tsx`, modals, `viewmodels.py`) | `open_file`/`reveal_file` `..` & symlink allowlist bypass, empty `selected_root`, `C:\` quote escape; `schtasks` stdout errors; UNC & non-existent DB pipe-hash mismatch; `--lancedb`/`--root` forwarding & fast-fail startup crashes; close deadlock & slow shutdown (`status_pipe`); `hello.ok` check & `watched_pid` tracking; direct Rust tray actions; polling dying on minimize/hide; missing `RECOVERING_SAME_VOLUME` in `SEARCH_DISABLED_STATES`; stale search race; `isSearching`/`actionError`; `StrictMode` cleanup; `DiagnosticsModal` live sync & `res.ok` guards; `SettingsModal` checkbox race. | `npm run build` + `tauri build --no-bundle` (0 warnings) + `test_gui_client` **`5/5` OK** |
| **Batch D** | Retrieval, Chunking, Extraction & Model Loader (`keyword_search.py`, `hybrid_search.py`, `sentence_chunking.py`, `Extractor/*`, `index_manager.py`, `model_loader.py`) | Token gluing in `punctuation_removal()` & apostrophe stopword corruption (`shell`, `id`, `ill`, `well`, `hell`, `wed`, `shed`); fuzzy BM25 generation leak, score stacking, repeated tokens & `<= 0` guard; `HybridSearch` duplicate IDs, negative `limit`, zero-weight branches; `chunking()` bounds & empty chunks; UTF-16/UTF-8-BOM/CP1252 TXT/MD, PDF `decrypt("")`, DOCX tables + `ZipFile` close; `model_loader.py` stdout pollution breaking CLI JSON. | `5/5` + `50/50` = **`55/55` OK** |
