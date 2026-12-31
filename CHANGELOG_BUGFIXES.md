# Big-one Bugfix Changelog

Tracks bug fixes applied after the full codebase audit on `2026-12-31`, recording **what changed**, **what bug each change solves**, and **exact verification results**.

*(For retrieval/ranking evaluation changes, see [CHANGELOG_RETRIEVAL.md](CHANGELOG_RETRIEVAL.md).)*

---

## Batch A — Monitoring, Desired-State Ledger & Recovery Safety (`2026-12-31`)

### 1. Prevent permanent `live_dispatch_held` deadlock
- **Files:** `app/monitoring/monitor_manager.py`, `app/monitoring/worker.py`
- **Problem:**
  1. If startup held live Watchdog dispatch during recovery and `CLEANING_OBSOLETE` failed transiently, later recovery via `_periodic_loop` or `retry_pending_cleanup()` called `_activate_watchdog_for_active_state_locked()`, which restarted Watchdog **without clearing `startup_mode` / `live_dispatch_held`**. Live Watchdog events stayed stalled forever.
  2. If a startup follow-up `reconcile_all()` returned `scan_succeeded=False` or raised an exception while `RECOVERY_ACTIVE`, `worker._check_reconcile_completion()` logged/ignored it and left `live_dispatch_held=True` with no retry scheduled.
- **Change:**
  - `_activate_watchdog_for_active_state_locked()` clears `startup_mode` and `hold_live_dispatch` when `reconcile_queue` is idle with no follow-up or pending completion.
  - `_check_reconcile_completion()` calls `reconcile_queue.mark_startup_dirty()` if a full scan fails or raises while `live_dispatch_held=True`.
  - `_periodic_loop()` retries a dirty startup reconciliation when `RECOVERY_ACTIVE`, `is_live_dispatch_held()`, `has_follow_up()`, and queues are idle (honoring `recovery_retry_interval`).

### 2. Preserve `RECOVERING_*` state during temporary unavailability and invalid target
- **Files:** `app/monitoring/folder_store.py`, `app/monitoring/monitor_manager.py`, `app/monitoring/reconciler.py`
- **Problem:** If a newly selected recovery target briefly disconnected during `RECOVERING_SAME_VOLUME` / `RECOVERING_CROSS_VOLUME`, state was overwritten with `TEMPORARILY_UNAVAILABLE` — prematurely re-enabling search over a partial index and causing `restore_available()` to jump directly to `ACTIVE` without running `finalize_recovery_cleanup()`. On `recovery_required` during `RECOVERING_*`, `check_root_health()` called `enter_recovery_required()` instead of `abort_recovery_to_required()`, keeping the bad target as `selected_root`.
- **Change:**
  - `FolderStore.mark_temporarily_unavailable()`, `MonitorManager.check_root_health()`, and `Reconciler.reconcile_all()` refuse to overwrite `RECOVERING_SAME_VOLUME` / `RECOVERING_CROSS_VOLUME` with `TEMPORARILY_UNAVAILABLE`.
  - Added `via_abort: bool` to `_isolate_old_root_pipeline()`; `check_root_health()` passes `via_abort=True` when in `RECOVERING_*` so `previous_root` is restored cleanly.

### 3. Re-enqueue orphaned move sources & preserve `preserve_move` fencing
- **File:** `app/monitoring/event_queue.py`
- **Problem:** Replacing a pending move destination (`FILE_MOVED(A -> B)` then `FILE_CREATED(B)` / `FILE_MOVED(C -> B)`) called `_unlink_move_pair_locked(B)`, leaving `A` as `DELETED, status=PENDING, queued=False` forever (ghost doc). A subsequent `FILE_MODIFIED(B)` also unlinked `A` *before* computing `preserve_move`, losing the move-pair fence.
- **Change:**
  - `_unlink_move_pair_locked()` re-enqueues an unqueued, non-processing `DELETED` source peer when unlinking a `"dest"` entry.
  - `_enqueue_file_locked()` computes `preserve_move` before calling `_unlink_move_pair_locked()` and keeps the move link intact when `preserve_move=True`.

### 4. Release linked move source from `PROCESSING` on `stale_dir=True`
- **File:** `app/monitoring/event_queue.py`
- **Problem:** In `complete_attempt()`, when `peer_entry.move_id == claimed.move_id`, `not peer_newer`, `succeeded=True`, and `stale_dir=True`, no branch reset `peer_entry.status`, leaving the linked source stuck in `PROCESSING` permanently so future events for that path were silently ignored.
- **Change:** Added explicit `elif stale_dir and not peer_newer:` resetting `peer_entry.status = EntryStatus.CLEAN`, clearing move linkage, and setting `queued = False`.

### 5. Match pending `DIR_MOVED` by `dest_path` on `DIR_DELETED`
- **File:** `app/monitoring/event_queue.py`
- **Problem:** Pending `DIR_MOVED` entries store `orig_src` in `path` and the destination in `dest_path`. `DIR_DELETED(P)` checked `is_within_directory(existing_dir.path, P)`, wrongly cancelling live `DIR_MOVED(P\sub -> Q\sub)` moves and missing `DIR_MOVED(Q\sub -> P\sub)` moves (leaving `Q\sub` orphaned as ghosts).
- **Change:** Match nested directory entries against `existing_dir.dest_path or existing_dir.path`. When cancelling a `DIR_MOVED` whose `orig_src_dir` lies outside `P`, clear `orig_src_dir` on the cancelled entry and enqueue `DIR_DELETED` for each orphaned external `orig_src_dir`.

### 6. Block stale `dir_expand` child events from overwriting newer live file events
- **File:** `app/monitoring/event_queue.py`
- **Problem:** `enqueue()` checked only `d_entry.latest_seq != origin_dir_seq`, so delayed `dir_expand` child events could overwrite newer live file events (`live_seq > origin_dir_seq`) and delete or corrupt live files.
- **Change:** In `_enqueue_file_locked()`, reject `dir_expand` updates to any file entry with `live_seq > origin_dir_seq`. For `FILE_MOVED` from `dir_expand`, ignore if `dest` has newer `live_seq`; if only `src` has newer `live_seq`, downgrade to `FILE_CREATED` on `dest` so the live source event is preserved while the destination still gets indexed.

### 7. Clear cross-dir `origin_dir_key` when retargeting move source on `DIR_DELETED`
- **File:** `app/monitoring/event_queue.py`
- **Problem:** `_retarget_expanded_children_on_dir_delete_locked()` tagged a cross-directory move source `D\a` with deleted destination `E`'s `origin_dir_key` / `origin_dir_seq`. A subsequent `DIR_CREATED(E)` could wrongly mark `D\a`'s deletion stale.
- **Change:** Assign `origin_dir_key` / `origin_dir_seq` to `src_entry` only when `src_entry.path` lies within `dir_path`; otherwise clear both to `None`.

### 8. Protect inaccessible and transient-error files during reconciliation & directory moves
- **File:** `app/monitoring/reconciler.py`
- **Problem:**
  - `reconcile_directory_move()` skipped `inspect_chain()` for `"inaccessible"` before `is_path_monitored(..., must_exist=True)`, omitting inaccessible dirs from both `scan_dirs` and `inaccessible_prefixes`.
  - `_scan_root()` called `os.lstat()` and then `index_manager.stat_identity()` (which swallows `OSError` and returns `None`), risking false deletion on transient errors between the two calls.
  - `transient_error_files` was a `set[str]` looked up inside `scanned` (where errored files are never inserted), dropping them from `scan_protected_paths`, and non-`PermissionError` `OSError`s skipped `add_failed_file()`.
- **Change:**
  - Check `inspect_chain(..., check_leaf=True)` for `"inaccessible"` before filtering `dest_norm`/`src_norm` out of `scan_dirs`.
  - Build `FileIdentity` directly from the single `os.lstat()` snapshot in `_scan_root()`.
  - Changed `transient_error_files` from `set[str]` to `dict[str, Path]`, included all values in `scan_protected_paths`, and called `add_failed_file()` for all `OSError`s.

### 9. Retry and protect `unknown_inaccessible` / `stale_modified` for reconciliation events
- **File:** `app/monitoring/worker.py`
- **Problem:** `_handle_queue_event()` only handled `unknown_inaccessible` / `stale_modified` when `not from_reconcile`, silently marking failed reconciliation events done without retry, `failed_files`, or recovery protection.
- **Change:** Added `from_reconcile` retry via `queue.requeue_retry()` and, upon exhaustion, calls `reconcile_queue.add_protected_path()` and `folder_store.add_failed_file()`.

### 10. Avoid marking shutdown-interrupted ledger entries `CLEAN`
- **File:** `app/monitoring/worker.py`
- **Problem:** Early returns on `self._stop_event.is_set() or queue.is_closed()` left `finished = False`, causing the `finally` block to call `complete_attempt(claimed, succeeded=True)`.
- **Change:** Set `finished = True` before returning on shutdown in `_handle_queue_event()`.

### 11. Escape SQLite read-only `file:` URIs in monitoring layer
- **Files:** `app/monitoring/folder_store.py`, `app/monitoring/monitor_manager.py`, `app/monitoring/background.py`
- **Problem:** Raw `f"file:{path}?mode=ro"` breaks on `#`, `?`, or `%` in `db_path` (`#` truncates the filename and silently drops `?mode=ro`).
- **Change:** Replaced with `f"{resolved.as_uri()}?mode=ro"`.

---

### Verification Results (Batch A)
- Added [tests/test_batch_a_monitoring_bugfixes.py](tests/test_batch_a_monitoring_bugfixes.py): **11/11 OK** (`0.754s`).
- `test_event_queue_step3`, `test_ledger_and_publication_stage2`, `test_moves_dirs_and_startup_gate_stage34`, `test_reconciler_step5`, `test_reconciliation_cancellation_review`, `test_worker_priority_review`: **49/49 OK** (`12.982s`).
- `test_root_recovery` (standalone): **10/10 OK** (`3.118s`). *(Note: running all 11 suites inside a single Python 3.14.0 process hit the known Windows `Fatal Python error: _PySemaphore_Wakeup: parking_lot: ReleaseSemaphore failed` inside `watchdog.observers.api.stop()`.)*
- `test_final_recovery_and_multiprocess`, `test_safety_isolation_fixes`, `test_monitor_manager_step6`, `test_monitoring_step1`: **36/37 OK** — the single failure is pre-existing stale test assertion `tests/test_monitor_manager_step6.py:276`, which expects automatic periodic full reconciliation even though it is intentionally disabled in `monitor_manager.py`.

---

## Earlier Fixes Recorded Before This Batch (`2026-12-31`)
- **UI stuck on `"Searching…"` for 0-result queries & startup scan UX (`ui/src/App.tsx`):** Added `setSummary("")` on success, `setResults([])` on errors, `searchError` state (so errors and `starting_up` don't show `"No matching files found"`), and auto-rerun when `status.starting_up` turns `false`. *(`npm run build` passed; `big-one-ui.exe` rebuild pending closing PID `12404`.)*
- **Auto-compaction, exclusions & `.gitignore`:** Added `IndexManager.maybe_optimize()` (`LANCE_OPTIMIZE_EVERY_N_WRITES = 50`, `LANCE_OPTIMIZE_RETENTION_SECONDS = 120`), wired into `worker.py`, added `target`/`cargo`/`rustup`/`site-packages` and suffix matching for `.dist-info`/`.egg-info` in `config.py`/`path_validator.py`, and updated `.gitignore`. *(93/93 tests passed.)*

---

## Batch B — Storage, Operation Journal & LanceDB Safety (`2026-12-31`)

### 1. Make `IndexBuild` resume/clear safer and commit per document
- **Files:** `app/core/index_builder.py`, `app/core/main.py`
- **Problem:** `build_files()` flushed LanceDB before `conn.commit()` every 512 chunks (potentially committing half-indexed documents that were skipped on resume). `_next_chunk_id()` read only `bm25_chunk_stats`, ignoring `index_id_highwater` and LanceDB max IDs. `clear_index()` wiped SQLite/HWMs before clearing LanceDB. `main.py:load_all()` skipped journal recovery and consistency repair, used an unescaped `file:` URI, and passed `is_failed=True` hits to `open_in_explorer()`.
- **Change:**
  - `IndexBuild._next_chunk_id()` now checks `bm25_chunk_stats`, `index_id_highwater` (`WHERE name = 'next_chunk_id_hwm'`), and `semantic_obj.max_chunk_id()`.
  - `IndexBuild.clear_index()` clears LanceDB *before* deleting SQLite tables/HWMs and committing.
  - `IndexBuild.build_files()` commits once per document (no mid-document commits).
  - `main.py:load_all()` runs `recover_operation_journal()` and `repair_consistency()` before validating/building; `main.py:user_func()` uses `as_uri()` + `?mode=ro` and skips `open_in_explorer()` for failed hits.

### 2. Fence `index_file()` empty-chunk deletions
- **File:** `app/core/index_manager.py`
- **Problem:** When `_extract_and_chunk()` returned `[]`, `index_file()` immediately deleted existing/superseded docs using an unlocked `existing` read without checking `publication_guard.begin_commit()` or re-statting against `start_meta`.
- **Change:** Acquire `_write_lock`, re-query `existing`, enforce `publication_guard.begin_commit()`, and re-check `stat_metadata_snapshot(path) == start_meta` before calling `delete_documents_by_ids()`.

### 3. Keep journal rows non-terminal when staged-vector cleanup fails
- **File:** `app/core/index_manager.py`
- **Problem:** `_cleanup_staged_vectors_safely()` swallowed exceptions and returned `None`, so callers unconditionally marked failed/aborted ops `JOURNAL_ROLLED_BACK`, preventing `recover_operation_journal()` from retrying cleanup and allowing unfiltered scans to hit orphan vectors.
- **Change:** `_cleanup_staged_vectors_safely()` now returns `bool`. All rollback transitions in `index_file()` and `_update_first_chunk_on_rename()` transition to `JOURNAL_ROLLED_BACK` only when cleanup returns `True` (leaving ops non-terminal for recovery retry otherwise).

### 4. Guard `RENAME_META` and `_update_first_chunk_on_rename()` against vanished source docs
- **File:** `app/core/index_manager.py`
- **Problem:** `RENAME_META` (`rename_or_move` and `rename_doc_by_id`) never checked `cur.rowcount == 1`, so a vanished source doc could still delete `dest_doc` and report `status="renamed"`. `_update_first_chunk_on_rename()` could resurrect a deleted 1-chunk doc if `old_doc.id` was removed during extraction.
- **Change:** Assert `cur.rowcount == 1` on `RENAME_META` `UPDATE doc_info` (rolling back the transaction otherwise) and re-check `old_doc.id` exists inside `_immediate_tx()` before inserting `staged_doc_id`.

### 5. Clean orphan BM25 rows in `repair_consistency()` & reset counter in `optimize()`
- **File:** `app/core/index_manager.py`
- **Problem:** `repair_consistency()` only iterated `doc_info` IDs, leaving orphan `bm25_chunk_stats` / `bm25_postings` rows (and inflated `bm25_stats`) behind; direct `optimize()` didn't reset `_writes_since_optimize`.
- **Change:** Remove orphan BM25 rows whose `document_id` is absent from `doc_info` inside `_immediate_tx()`, and reset `_writes_since_optimize = 0` inside `optimize()`.

### 6. `SemanticSearch`: read-only write guard, `optimize()` on 0 rows, `_pending_lock`, `.limit(None)`
- **File:** `app/search_methods/semantic_search.py`
- **Problem:**
  - `read_only=True` never blocked mutating methods.
  - `optimize()` returned `None` when `count() == 0`, leaving deleted fragments/versions unpruned.
  - `flush_batch()` cleared `self._pending` after encoding, risking silent loss of concurrent `add_batch()` items.
  - `max_chunk_id()`, `max_document_id()`, `document_chunk_counts()`, and `document_chunk_ids()` used `.limit(self.count())`, risking TOCTOU truncation on concurrent inserts.
- **Change:** Added `_require_writable()` on all mutating methods, changed `optimize()` guard to `self.table is None`, snapshotted & cleared `self._pending` under `_pending_lock` before encoding, and switched full-table scans to `.limit(None)`.

### 7. Shared `resolve_doc_generation_column()` for legacy DBs + `keyword_search.py` URI escaping
- **Files:** `app/core/search_policy.py`, `app/core/search_engine.py`, `app/core/retrieval.py`, `app/search_methods/keyword_search.py`
- **Problem:** Query paths hardcoded `di.search_generation`, crashing on pre-migration DBs that have `root_generation` only; `Bm25Search(read_only=True)` used raw `f"file:{DEFAULT_SEARCH_DB}?mode=ro"`.
- **Change:** Added `resolve_doc_generation_column(conn)` in `search_policy.py` and used it across `SearchEngine._lookup_chunk_docs()`, `retrive_docs()`, and `Bm25Search.bm25_search_with_coverage()`. Escaped `Bm25Search` read-only URI via `Path(...).resolve(strict=False).as_uri()`.

### Verification Results (Batch B)
- Added [tests/test_batch_b_storage_bugfixes.py](tests/test_batch_b_storage_bugfixes.py): **6/6 OK** (`0.990s`).
- `test_journal_and_repair_stage1`, `test_index_manager_step2`, `test_lancedb_search`, `test_safety_isolation_fixes`: **44/44 OK** (`8.868s`).

---

## Batch C — Tauri Rust Shell & React UI (`2026-12-31`)

### 1. Harden `open_file` / `reveal_file` allowlist against `..` traversal & symlinks + `schtasks` stdout errors
- **File:** `ui/src-tauri/src/actions.rs`
- **Problem:** `normalize_cmp()` never resolved `.`, `..`, symlinks, or junctions; empty `selected_root` produced `"\\"` prefix matching any backslash path; drive root `C:\` escaped the closing quote in `/select,"C:\"`; `set_logon_task()` dropped `stdout` when `stderr` was empty.
- **Change:**
  - Added `strip_verbatim()` (preserving `\\?\UNC\` → `\\`) and `canonicalize_for_check()` (`std::fs::canonicalize`, with parent-only fallback for revealing deleted/failed files while rejecting `.`/`..` leaves).
  - Rejected empty `selected_root`; passed canonicalized paths to `explorer.exe`; omitted `/select,` for drive roots like `C:\`.
  - Added `format_schtasks_error()` checking `stderr`, then `stdout`, then exit status.

### 2. Match Python Named Pipe SHA-256 hash on relative/non-existent & UNC paths + fast-fail daemon crashes
- **File:** `ui/src-tauri/src/daemon.rs`
- **Problem:** `canonical_db_key()` fell back to raw `db_path` when `canonicalize` failed and stripped `\\?\` incorrectly on `\\?\UNC\` paths. `spawn_detached_daemon()` dropped `--lancedb`/`--root` env overrides and discarded the `Child` handle.
- **Change:**
  - Preserved `\\?\UNC\` → `\\`, added `lexical_normalize_windows()` + deepest-existing-ancestor canonicalization to match Python's `resolve(strict=False)`.
  - Forwarded `BIGONE_LANCEDB_DIR` / `BIGONE_ROOT_DIR` when set and returned `Result<Child, String>` so `connect_daemon` polls `child.try_wait()` and fails immediately on startup crash.

### 3. Fix close deadlock, slow shutdown, `hello.ok`, watcher relatch, and WebView-dependent tray actions
- **File:** `ui/src-tauri/src/lib.rs`
- **Problem:**
  - `close_gui_only` / `CloseRequested` called blocking `detach_pipes()` on the UI thread, freezing if a pipe RPC was in flight.
  - `stop_engine_and_quit` sent `"shutdown"` on `action_pipe`, blocking behind slow searches/model loads.
  - `connect_daemon` accepted `hello.ok == false` (e.g. `server_busy`) and permanently latched `watcher_started: AtomicBool`.
  - Tray `"stop_all"` / `"reconcile"` depended on React listeners being mounted.
  - `detach_pipes()` left stale `last_status` cached.
- **Change:**
  - Added `detach_pipes_async()` and cleared `last_status` inside `detach_pipes()`.
  - Sent `"shutdown"` over `status_pipe` via `trigger_stop_engine_and_quit()` (also invoked directly by tray `"stop_all"`).
  - Tray `"reconcile"` triggers `reconcile` directly from Rust on a background thread and emits `"tray-reconcile"` to refresh status.
  - Checked `hello.ok == Some(true)` and replaced `watcher_started` with `watched_pid: Mutex<Option<u32>>`, ignoring stale PID exit notifications.

### 4. Fix React polling death, `SEARCH_DISABLED_STATES`, stale races, StrictMode cleanup & modal errors
- **Files:** `ui/src/types.ts`, `ui/src/App.tsx`, `ui/src/components/DiagnosticsModal.tsx`, `ui/src/components/SettingsModal.tsx`, `ui/src/components/RecoveryModal.tsx`, `app/gui/viewmodels.py`
- **Problem:**
  - Status polling stopped permanently after minimizing/hiding the window once (`if (!document.hidden)` didn't reschedule).
  - `SEARCH_DISABLED_STATES` (React) and `RECOVERY_SEARCH_DISABLED` (PySide6) omitted `RECOVERING_SAME_VOLUME` (unlike `app/core/search_policy.py`).
  - Clearing query or skipping during `starting_up`/disabled didn't bump `latestSearchSeq`, allowing stale responses to overwrite empty state.
  - `isSearching` and `Open`/`Reveal` errors were hidden whenever `results.length > 0`.
  - Async `listen()` cleanup raced under React `StrictMode`, and `onDaemonExited` flashed a stopped banner on `explicit_shutdown`.
  - `Search` button click didn't cancel the 200 ms debounce timer; `checkHealth`/`retryFailed`/`triggerReconcile` missed `.catch()` / `res.ok` checks.
  - `DiagnosticsModal` didn't sync live `status.failed_files`; `SettingsModal` logon checkbox could be overwritten when initial `schtasks` query resolved.
- **Change:** Fixed all items above cleanly (including `visibilitychange` refresh/reschedule in `App.tsx`, `isSearching` + `actionError` states, `StrictMode`-safe `register()` + timer cleanup, disabled logon checkbox until `logonLoaded`, `res.ok` + `try/catch` in `DiagnosticsModal`/`RecoveryModal`, and updated `tests/test_gui_client.py:128` to match `search_policy.py`).

### Verification Results (Batch C)
- `npm run build` (`tsc --noEmit && vite build`): **passed** (`1.31s`).
- `npx tauri build --no-bundle`: **passed** (`1m 00s`, 0 errors, 0 warnings) → `ui/src-tauri/target/release/big-one-ui.exe`.
- `tests.test_gui_client`: **5/5 OK** (`12.340s`).

---

## Batch D — Retrieval, Chunking, Extraction & Model Loader (`2026-12-31`)

### 1. Fix BM25 token gluing & apostrophe stopword corruption *(requires BM25 re-index)*
- **File:** `app/search_methods/keyword_search.py`
- **Problem:**
  - `_ASCII_PUNCT_TABLE` and the non-ASCII Unicode filter deleted punctuation/symbols/control chars instead of replacing them with spaces (`"foo-bar"` → `["foobar"]`, `"hello\u200bworld"` → `["helloworld"]`), mismatching `[A-Za-z0-9]+` filename-stem tokenization.
  - `stop_words = {punctuation_removal(word) for word in stop_words}` stripped apostrophes from contractions (`"she'll"` → `"shell"`, `"i'd"` → `"id"`, `"i'll"` → `"ill"`, `"we'll"` → `"well"`, `"he'll"` → `"hell"`, `"we'd"` → `"wed"`, `"she'd"` → `"shed"`), swallowing real content words.
- **Change:** Replaced ASCII punctuation and Unicode `P`/`S`/`C` characters with `" "`. Kept `stop_words` as lowercased stripped entries without collapsing apostrophes (all contraction parts like `she`, `ll`, `d`, `re`, `ve`, `s`, `t`, `m` are already in `app/lib/stop_words.txt`).

### 2. Fix fuzzy BM25 generation leak, score stacking, repeated query tokens & `<= 0` stats guard
- **File:** `app/search_methods/keyword_search.py`
- **Problem:** `_fuzzy_expand_term()` scanned `bm25_postings` without filtering to `target_search_gen` (allowing dead-generation terms to occupy all 3 slots) and stopped at lexicographic `LIMIT 1500`. Multiple fuzzy expansions summed linearly (`0.7×` each, up to `2.1×` > exact match `1.0`). Repeated query terms doubled scores and re-ran SQL scans. Line 363 checked `== 0` instead of `<= 0`.
- **Change:** Added `target_search_gen`/`gen_col` join + `LENGTH(p.term) BETWEEN ...` filter + `LIMIT 5000` in `_fuzzy_expand_term()`. Deduplicated query tokens via `dict.fromkeys(tokens)`. Capped fuzzy contribution per `(chunk_id, query_term)` to the single highest-scoring variant (`max`). Changed stats guard to `<= 0`.

### 3. Fix `HybridSearch` duplicate `chunk_id` corruption, negative `limit`, and zero-weight branches
- **File:** `app/search_methods/hybrid_search.py`
- **Problem:** `rrf_search()` overwrote duplicate BM25 IDs while adding duplicate semantic IDs. Both `rrf_search()` and `rrf_search_docs()` sliced `[:limit]` without guarding `limit <= 0`. Zero-weight branches in `rrf_search_docs()` still emitted `0.0`-scored docs and populated `doc_best_chunk`.
- **Change:** Added `if limit <= 0: return {}` in both methods, deduplicated ranked lists keeping first (best) occurrence per `chunk_id` in `rrf_search()`, and skipped zero-weight branches in `rrf_search_docs()`.

### 4. Validate and harden `chunking()`
- **File:** `app/chunking/sentence_chunking.py`
- **Problem:** `chunking([], overlap=0)` raised `IndexError`; `overlap == chunk_size` raised `ValueError` in `range()`; `overlap > len` dropped data; whitespace-only sentences emitted `""` chunks with `length = 0`.
- **Change:** Validated `chunk_size > 0` and `0 <= overlap < chunk_size`, handled empty lists and `len(sentences) <= chunk_size` cleanly, and skipped empty stripped chunks.

### 5. Harden TXT/MD, PDF, and DOCX extractors (and mirror in `IndexManager._extract_leading_text()`)
- **Files:** `app/Extractor/text_extraction.py`, `app/Extractor/pdf_extraction.py`, `app/Extractor/docx_extraction.py`, `app/core/index_manager.py`
- **Problem:**
  - `extract_text()` used strict `utf-8` (failing on UTF-16 BOM / CP1252 and retaining UTF-8 BOM `\ufeff`).
  - `extract_pdf()` returned `""` whenever `reader.is_encrypted` was `True`, skipping readable empty-user-password PDFs, and didn't guard `extract_text() or ""`.
  - `extract_docx()` dropped all tables and didn't close the `ZipFile` handle on corrupt OOXML XML.
- **Change:** Switched TXT/MD to binary read detecting UTF-16 BOM, `utf-8-sig`, and `cp1252` fallback (`errors="replace"`). PDF tries `reader.decrypt("")` before skipping and joins pages with `"\n".join`. DOCX opens via `with open(..., "rb")`, extracts both paragraphs and deduplicated table cells (`id(cell._tc)`), and joins with `"\n".join`. Mirrored all three in `IndexManager._extract_leading_text()`.

### 6. Stop `model_loader.py` from writing to `stdout` at import time
- **File:** `models/model_loader.py`
- **Problem:** `print(..., flush=True)` and `profiler.checkpoint(...)` polluted `stdout`, breaking JSON parsing for CLI `search` and `reconcile` commands.
- **Change:** Replaced `print` / `profiler.checkpoint` with `logging.getLogger(__name__).info(...)`.

### Verification Results (Batch D)
- Added [tests/test_batch_d_retrieval_extraction_bugfixes.py](tests/test_batch_d_retrieval_extraction_bugfixes.py): **5/5 OK** (`0.171s`).
- `tests.test_batch_b_storage_bugfixes`, `test_journal_and_repair_stage1`, `test_index_manager_step2`, `test_lancedb_search`, `test_safety_isolation_fixes`: **50/50 OK** after updating `tests/test_index_manager_step2.py:532` (`attempts["count"]` `3` → `4` because `extract_text()` now opens in `"rb"` mode for BOM/encoding detection; standalone `test_index_manager_step2`: **12/12 OK** in `2.450s`).

---

## Live Activation, Reclaim & Clean Rebuild (`2026-12-31`)
- Rebuilt `C:\Users\DHANUSH` cleanly (`state=ACTIVE`, `gen=10`) under `ProcessOwnershipLock` with both `big-one-ui.exe` and `pythonw.exe` stopped, then ran LanceDB `optimize(cleanup_older_than=0)` + SQLite `wal_checkpoint(TRUNCATE)` + `VACUUM`:
  - **`search.db`:** `118.98 MB` → **`2.31 MB`** (`-98.1%`, `wal=0.00 MB`)
  - **`cache/lancedb/`:** `64.04 MB` (`510` files) → **`2.15 MB`** (`4` files, `1` version, `-96.6%`)
  - **Total on disk:** `183.02 MB` → **`4.46 MB`** (`-97.6%`, `178.56 MB` freed; `216.42 MB` including the earlier `33.40 MB` WAL)
  - **Counts:** `126` docs (up from `120`), `1,446` BM25 chunks, `1,446` LanceDB rows (1:1 parity), `70,781` postings, `10,492` distinct terms, `23` failed (`21` OneDrive cloud placeholders `[Errno 22]`, `1` empty PDF, `1` malformed DOCX).
  - Rebuilding took `107.90s` total (`106.45s` reconcile).

---

## Windows Logon Startup Fix (`2026-12-31`)
- **File:** `ui/src-tauri/src/actions.rs`
- **Problem:** On Windows 11 with a standard (non-Administrator) token, `schtasks.exe /Create /SC ONLOGON /RL LIMITED` fails with `ERROR: Access is denied.`.
- **Change:** Switched GUI logon startup to `reg.exe` writing `"<pythonw.exe>" "<background.py>" run` under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` (`BigOneUserMonitor`) — requires zero admin privileges, runs cleanly from any CWD (`background.py` inserts `_REPO_ROOT` on `sys.path`), and appears in Task Manager → Startup apps. `query_logon_task()` and disable still detect/clean up any legacy `BigOneUserMonitor` Task Scheduler entry. Rebuilt `ui/src-tauri/target/release/big-one-ui.exe` cleanly (`59.12s`, 0 warnings).

---

## GUI-Triggered Model Warmup — Option C (`2026-12-31`)
- **Files:** `app/search_methods/semantic_search.py`, `app/monitoring/background.py`, `ui/src-tauri/src/lib.rs`, `ui/src/api.ts`, `ui/src/App.tsx`, `tests/test_control_pipe_and_hooks.py`
- **Goal:** Avoid cold-loading `all-MiniLM-L6-v2` on the user's very first search while keeping the daemon cold at Windows login (no wasted RAM if no files changed and the GUI is never opened). Strictly 2 processes, 1 model in RAM, **no unloading**.
- **Change:**
  - Added `SemanticSearch.preload()` reusing `_get_encoder()` / `_encode_lock`.
  - Added fast lock-free `"warmup"` RPC on `status_pipe` (works even before `startup_complete` finishes, guarded so duplicate calls never spawn extra threads, logs warnings cleanly on failure).
  - Wired `warmupModel()` in `App.tsx` on `connect()` (plus fallback `useEffect` keyed by `daemon_pid` for cold auto-starts).

---

## Remaining Follow-Ups (Operational / Optional Low-Priority)
- **Launch fresh app:** Open [big-one-ui.exe](ui/src-tauri/target/release/big-one-ui.exe) to auto-start the daemon with all Batch A, B, and D fixes live (Batch C is already compiled into `big-one-ui.exe`).
- **Pre-existing stale test:** `tests/test_monitor_manager_step6.py:276` still expects automatic periodic full reconciliation (intentionally disabled).
- **Deferred Low-severity audit items:** `on_moved()` temporary dest inaccessibility, dotted intermediate `known_parents` seeding, restarting dead Watchdog without reconciling, `ControlPipeClient` response cap/buffer reset, `shutdown` waiting on active RPC handlers, `recover_root` validating path before `initiate_recovery`, `is_process_lock_held()` shared lock, `control_pipe_name` SID + `FILE_FLAG_FIRST_PIPE_INSTANCE`, `NotADirectoryError` classification, `DaemonProcessMonitor` event wakeup, double-`lstat` in `IndexManager`, Unicode `casefold` lookup in `get_document_by_path()`, `SemanticSearch` `np.isfinite`/duplicate-copy guards, Tauri per-DB single-instance lock, and PySide6 fallback parity items.

