# Big-one Desktop UI Redesign Specification

Redesign the React + TypeScript frontend in `ui/src/` for **Big-one**, a Windows 11 offline, privacy-first desktop file-search app running inside a **Tauri v2** shell (`ui/src-tauri/`).

Do **NOT** modify the Python daemon, Named Pipe protocol, or Rust backend contracts unless explicitly requested. Reuse every existing wrapper in `ui/src/api.ts` and types in `ui/src/types.ts`. Keep the UI strictly a thin client (never read files, SQLite, LanceDB, or ML models directly from JS).

---

## 1. Architecture & Process Rules (Must Preserve)

- **Strictly two processes:** headless Python daemon + Tauri/React window (`big-one-ui.exe`).
- **Strictly one AI embedding model** (`all-MiniLM-L6-v2`) owned by the daemon. It stays cold at Windows login if no files changed offline, wakes up when the GUI opens via `warmupModel()`, and is **never unloaded**.
- Closing the window keeps the background daemon running.
- **Stop Engine & Quit** explicitly stops both processes.
- If the daemon exits unexpectedly, show a brief `"Big-one background engine stopped"` notice and close cleanly after ~1.5 s. On `reason === "explicit_shutdown"`, close immediately with no error flash.
- Offline & private: zero cloud calls, zero external fonts/CDNs required at runtime, no stored document snippets (results show file title, relative path, extension, size, modified time, and score — or filename-only match for failed files).
- Supported file types: `.pdf`, `.docx`, `.txt`, `.md`.

---

## 2. Exact Operations & Events (`ui/src/api.ts`)

Use ONLY these existing typed functions (do not invent backend endpoints):

### Connection, Warmup & Lifecycle
- `connectDaemon(autoStart: boolean)` → returns `hello` (`daemon_pid`, `ready`, `model_loaded`, `model_loading`, `recovery_state`, `ambiguous_migration`).
- `warmupModel()` → non-blocking RPC `{ ok, started?, model_loaded?, model_loading? }` on fast `status_pipe`. Trigger automatically on GUI open once per `daemon_pid` **only latching as warmed after** the daemon replies `ok && (started || model_loaded || model_loading)` (never before the reply arrives, and guard with an `inFlight` flag so overlapping polls don't spam).
- `getStatus()` → returns `DaemonStatus` snapshot (fast `status_pipe`).
- `closeGuiOnly()` → detach pipes, close window, keep daemon alive.
- `stopEngineAndQuit()` → stop daemon + exit GUI immediately.
- `onDaemonExited(cb: (reason: string) => void)` → Tauri event when daemon stops/disconnects.
- `onTrayReconcile(cb: () => void)` → Tauri event emitted *after* Rust triggers `reconcile` from the tray menu (UI only needs to call `refreshStatus()`).

### Search
- `searchFiles(query: string, limit: number)` → `{ ok, results?: SearchHit[], error?, recovery_state?, message? }`.
  - Indexed hit: `{ document_id, chunk_id, score, title, path, extension, size, modified_time }`.
  - Failed-file hit: `{ path, title, extension, is_failed: true, source: "failed_files", score: 0.0 }`.
  - Note: a valid query can legitimately return `results: []` (for example standalone stopwords like `"about"`). That means **"No matching files found"**, NOT `"Searching…"`.

### Local File Actions & Pickers
- `openFile(path: string)` → Rust-allowlisted open (`.pdf/.docx/.txt/.md` inside `selected_root` or `failed_files`).
- `revealFile(path: string)` → space-safe Windows Explorer `/select,"<path>"` reveal.
- `navigator.clipboard.writeText(path)` → copy full path.
- `pickFolder(title?: string)` → native directory picker (`string | null`).

### Setup, Health & Recovery
- `setupRoot(path: string)` → first-time parent folder selection `{ ok, valid?, reason?, resolved_path?, message? }`.
- `checkHealth()` → re-check configured folder availability.
- `recoverRoot(path: string, initiateIfActive: boolean)` → relocate/replace monitored root `{ ok, same_volume?, reason?, message? }`.
- `cancelRecovery(reason?: string)` → abort incomplete recovery and preserve previous index.
- `retryCleanup()` → retry draining `CLEANING_OBSOLETE` records.

### Sync, Failures & Journal
- `triggerReconcile()` → start non-blocking manual reconciliation (does **not** disable search).
- `getFailedList()` → `{ ok, failed_files?: string[] }`.
- `retryFailed(path?: string)` → retry one file or all exhausted/failed paths `{ ok, retried?, message? }`.
- `getJournalHistory(limit = 50)` → `{ ok, entries?: JournalEntry[] }` (note: `op_id` may be a **number**, not a string — never call `.slice()` on it directly).

### Windows Logon Startup
- `getLogonTaskEnabled()` → `boolean` (checks `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` / legacy task).
- `setLogonTaskEnabled(enabled: boolean)` → enable/disable per-user autostart (no Admin required).

---

## 3. Opening / Startup Animation Flow (Real-State Driven)

Add an opening splash / transition overlay when launching the UI to gracefully cover daemon wake-up, startup reconciliation, and AI model loading — **driven strictly by real daemon state (no fake percentage bars and no unnecessary delay when everything is already warm)**.

### States to show in order (skip any step already done)
1. **Connecting to engine…** (`!status && !connectError`)
   - Running `connectDaemon(settings.autoStartDaemon)`.
2. **Waking up & scanning offline changes…** (`status?.starting_up === true`)
   - Display `status.message` (e.g. `"Starting up — opening local database & vector store…"` or `"Starting up — scanning <folder> for offline changes…"`).
3. **Catching up on startup queue…** (`!status?.starting_up && status?.live_dispatch_held === true`)
   - Optional slim transition state or let user enter main UI with a top banner showing live `current_file` and `current_chunk_done / current_chunk_total`.
4. **Warming up local search model…** (`status?.model_loading === true && !status?.model_loaded`)
   - Keep this subtle/fast — either hold the splash briefly (e.g., max short grace window or until `model_loaded === true` with an option/automatic pass-through if user wants to start typing right away).
5. **Transition smoothly into the main search screen** once `ready && !starting_up && !model_loading` (or if `needsSetup` / `searchDisabled`, immediately reveal Setup/Recovery so the user is never trapped on the splash screen!).

### Mandatory animation edge cases
- **Already warm launch** (daemon started at Windows login and model already loaded): play only a crisp, short entrance (~300–600 ms max) — never trap the user waiting when everything is already ready.
- **Connection failed** (`connectError != null`): immediately leave the animation and show the **Engine Not Running** card with error details + **Start Engine & Retry** button.
- **First-time setup / ambiguous migration** (`needsSetup`): exit the splash straight into `SetupView`.
- **Recovery required / cross-volume / cleanup**: exit the splash straight into the disabled-search state / Recovery option.
- **Allow `prefers-reduced-motion`:** disable heavy motion and fall back to a clean fade.
- **Never block `warmupModel()` behind the animation:** fire connection + warmup immediately on mount so the animation genuinely buys real background work time.

---

## 4. Exact Recovery States & Search Availability

| `recovery_state` | Search Allowed? | Required UI Behavior |
|---|---|---|
| `UNCONFIGURED` | No (needs setup) | Show First-Run Setup (`SetupView`). |
| `ACTIVE` | Yes | Normal search UI. |
| `TEMPORARILY_UNAVAILABLE` | Yes | Warning banner showing `last_health_reason` + **Re-check** button; index preserved. |
| `RECOVERY_REQUIRED` | **No** | Prominent "Search Temporarily Disabled" state with `search_message`/`recovery_prompt` + **Go to Recovery**. |
| `RECOVERING_SAME_VOLUME` | **No** | Must be in `SEARCH_DISABLED_STATES` (matches `search_policy.py`). Show disabled state + **Go to Recovery**. |
| `RECOVERING_CROSS_VOLUME` | **No** | Show disabled state + **Go to Recovery**. |
| `CLEANING_OBSOLETE` | **No** | Show disabled state + **Go to Recovery** (with **Retry Cleanup** action). |

---

## 5. Required Views, Features & Modals

### A. Main Search Workspace
- Search input (`type="search"`, `Ctrl+K` / `Ctrl+F` focus & select), Limit selector (`Top 5 / 10 / 20 / 50`), **Search** button, **Diagnostics** button, **Settings** button.
- Filter pills: `All`, `PDF`, `DOCX`, `TXT`, `MD`, `Failed Only` (client-side filtering on returned `SearchHit[]`).
- Compact status strip showing: `Searching…` (when `isSearching`), or `actionError` (when Open/Reveal/Retry/Reconcile fails), or `N indexed · M failed` (when `results.length > 0`), or `summary` (e.g., `"Waiting for startup scan…"`).
- Distinct center states (never mix these up!):
  1. **Engine Not Running** (`connectError`) + **Start Engine & Retry**.
  2. **Search Temporarily Disabled** (`searchDisabled && state !== "UNCONFIGURED"`) + **Go to Recovery**.
  3. **Empty query prompt** (`!query.trim()`).
  4. **Starting up — scanning for offline changes…** (`status?.starting_up`).
  5. **Search unavailable** (`searchError`) with exact daemon error message.
  6. **Searching…** (only if `isSearching && results.length === 0`, otherwise keep existing hits visible while strip shows `Searching…`).
  7. **No matching files found** (only when search succeeded with 0 visible matches).
- Two grouped result sections when present:
  - **INDEXED MATCHES (N)**
  - **FAILED / UNINDEXED FILENAME MATCHES (N)**
- Banners (top of workspace, non-blocking):
  - Engine stopped (`engineStopped`)
  - Starting up scan (`status.starting_up`)
  - Startup catch-up (`!starting_up && live_dispatch_held`)
  - Model warming up (`!live_dispatch_held && model_loading`)
  - `TEMPORARILY_UNAVAILABLE` warning with **Re-check**

### B. Result Card
- Badge (`PDF` / `DOCX` / `TXT` / `MD` / `FAILED`), title (tooltip = full path), relative path under `selected_root`, score (`4` decimals for indexed hits), size + modified timestamp (or `"Filename-only match — this file could not be fully indexed yet."` for failed hits).
- Actions: **Open**, **Reveal**, **Copy**, plus **Retry** for failed hits.

### C. Bottom Status Bar
- Current health/sync badge, clickable monitored folder path (opens Recovery), clickable failed count (opens Diagnostics), live indexing file + chunk progress (`current_chunk_done / current_chunk_total chunks` when indexing a file), `indexed_documents · vector_chunks`, daemon PID (when helpful), subtle model state (`Loading` / `Ready` / `Cold`).

### D. First-Run Setup / Legacy Migration (`SetupView`)
- Triggered when `migration_required === true` or `(state === "UNCONFIGURED" && ready)`.
- Shows supported formats, ignored patterns (`~$`, dot-folders, `.git`, `node_modules`, `target`, `cargo`, `rustup`, `site-packages`, `*.dist-info`, `*.egg-info`, symlinks/junctions), offline privacy summary.
- Folder input + **Browse** (`pickFolder`) + submit (`setupRoot`) with clear validation errors.
- If `pendingMigrationRoots.length > 0`, displays those legacy paths clearly.

### E. Folder Health & Recovery Modal (`RecoveryModal`)
- Shows current `recovery_state`, `selected_root`, `previous_root` (if any), `last_health_reason`, `pending_cleanup_count`, `recovery_prompt`.
- Actions: **Re-check Now** (`checkHealth` — check `res.ok`), **Retry Cleanup** (in `CLEANING_OBSOLETE`), **Cancel Recovery** (during `RECOVERING_SAME_VOLUME` / `RECOVERING_CROSS_VOLUME`), and **Relocate / Recover to Folder** (`pickFolder` + `recoverRoot`, with confirmation dialog when `ACTIVE` or `CLEANING_OBSOLETE`).

### F. Diagnostics & Sync Modal (`DiagnosticsModal`)
- Header actions: **Reconcile Now** (`triggerReconcile`, check `res.ok` + `try/catch`) and **Refresh**.
- **Tab 1 — Failed Files (N):** live-synced from `status.failed_files` + `getFailedList()`, text filter, **Retry All Failed**, per-row **Retry**, **Reveal**, **Copy** (all wrapped in `try/catch` showing real errors in a notice).
- **Tab 2 — Engine Metrics:** Daemon PID, Embedding Model (`Loading…` / `Loaded (single daemon instance)` / `Idle`), Recovery State, Generations (`root` / `searchable`), Threads (`Watcher` / `Worker`), Queues (`reconcile_active`, `reconcile_pending`, `watchdog_pending`, `watchdog_in_flight`), Startup Dispatch Gate (`HELD` / `OPEN`), Exhausted Entries, Active Journal Ops, Processed Count, Current File (`done/total chunks`), Last Reconciled timestamp, Last Reconcile Report (`scope`, `scanned`, `created`, `modified`, `deleted`, `renamed`, `skipped_errors`, `protected`).
- **Tab 3 — Operation Journal:** table of `getJournalHistory(50)` showing `op_id` (number-safe!), `op_type`, `phase`, `target_path`, `source_path`, `staged_doc_id`, `superseded_doc_ids`, `root_generation`, `last_error`, `updated_at`.

### G. Settings Modal (`SettingsModal`)
- Persisted in `localStorage`: **Theme** (`system` / `light` / `dark`), **Default Result Limit** (`5 / 10 / 20 / 50`), **Auto-start background engine when GUI opens** (`boolean`).
- **Windows Startup** checkbox (`BigOneUserMonitor`) — **disabled until `getLogonTaskEnabled()` resolves** so the checkbox never overwrites an early toggle. Save applies via `setLogonTaskEnabled()`.
- Explicit **Stop Engine & Quit** button (`stopEngineAndQuit`).
- Short Offline & Privacy architecture note.

---

## 6. Non-Negotiable Behavioral Invariants (Do Not Regress)

1. **Sequence fencing:** increment `latestSearchSeq` whenever starting a search, clearing the query, or short-circuiting for `starting_up` / `SEARCH_DISABLED_STATES`; drop out-of-order replies.
2. **200 ms typing debounce:** cancel pending timer on `Enter`, **Search** button click, or clearing the query.
3. **Auto-rerun after startup:** when `status.starting_up` flips `true → false` and a query is already typed, run the search automatically.
4. **Separate `isSearching`, `searchError`, and `actionError`** so errors and loading state stay visible even when `results.length > 0`.
5. **Polling never dies on minimize/hide:** keep rescheduling when `document.hidden` is true, and immediately refresh on `visibilitychange` when restored (`500 ms` busy / `2000 ms` idle).
6. **React `StrictMode`-safe event listeners:** use a `cancelled` flag so async `listen()` unlisteners clean up properly and clear any exit timer on unmount.
7. **Keyboard shortcuts:** `Ctrl/Cmd+K` and `Ctrl/Cmd+F` focus search, `Ctrl/Cmd+R` triggers reconcile (with `.catch()`), `Esc` closes active modal or clears query.
8. **Error honesty:** check `res.ok` and wrap RPC/file calls in `try/catch`; never show a fake success message.
9. **Verify cleanly:** must pass `npm run build` (`tsc --noEmit && vite build`) with zero TS errors before rebuilding `big-one-ui.exe` with `npx tauri build --no-bundle`.

---

## 7. Visual Style, Colors & Startup Animation Direction

- **Locked Visual Direction — Graphite Studio (`SpaceCanvas3D.tsx` + `spaceThemes.ts`):**
  - Restraint-first, human-crafted dark theme inspired by Linear & Raycast — zero rainbow aurora blobs, zero neon glow.
  - Matte zinc-black base (`#09090b`), single soft top studio key-light wash, precision `56px` hairline grid fading softly toward the edges, and ultra-subtle tactile grain. Pure CSS (zero Canvas animation loop overhead).
  - Crisp hairline elevation (`rgba(255, 255, 255, 0.085)` borders, `rgba(255, 255, 255, 0.16)` hover, `inset 0 1px 0 rgba(255, 255, 255, 0.068)` specular rim), high-contrast off-white ink (`#f4f4f5` / `#a1a1aa` / `#71717a`), pure white primary button with dark ink (`#09090b`), and restrained semantic status dots only where meaningful (`#4ade80` active, `#fbbf24` unindexed/warning).
  - Optional crisp Daylight Zinc light surface (`data-theme="light"`) preserved in `SettingsModal`.
- **Unified Clean Typography:** Native Windows variable sans (`"Segoe UI Variable Text", "Segoe UI", system-ui, sans-serif`) + `"Cascadia Code"` monospace for paths, scores, telemetry, and counts. Zero external fonts or CDNs.
- **Centered Frosted Launcher Layout & File Access:**
  - **Dead-Center Idle Search Dock:** Keeps the matte `.command-dock` centered with an indexed/chunk count kicker pill (`"Search your files."`), transitioning smoothly upward when typing/searching.
  - **Integrated `Scope ▾` Lens Popover:** Sleek popover inside the search dock (`All Files`, `PDF`, `Word`, `Text`, `Markdown`, `Unindexed`).
  - **Clean Result Cards + Slide-In `FileActionDrawer`:** Single-click slides open the right-hand inspector (`Open File ↵`, `Reveal`, `Copy Path`, `Retry Indexing`); double-click opens immediately.
  - **Top Hover-Slide Preview Navigation (`HoverPreviewNav.tsx`):** Hovering horizontally across `Search` · `Folder` · `Diagnostics` · `Settings` glides a highlight pill and directionally slides a shared preview drawer without clicking (including quick `Piston Drop` / `Glass Fan` toggle inside Settings).
- **Locked 5-Column File-Block Morph Startup Animation (`StartupSplash.tsx`) & Bottom-Right Activity Pop-ups (`StartupActivityToast.tsx`):**
  - **No loading box:** Five equal widely spaced columns (`30px` desktop gap) filled with matte Graphite Studio v2 document tiles (`PDF`, `DOCX`, `MD`, `TXT`, folded-corner doc SVG, subtle preview lines, filename/path footer, crisp muted extension dot).
  - **Dual production entry animations (`entryMode`: `"piston"` | `"fan"`, persisted in `localStorage` `bigone.splashEntry.v1` and switchable in `SettingsModal` & `HoverPreviewNav`):**
    - **Piston Drop (`"piston"`, default):** Columns launch alternately from off-screen (`±106vh`) with soft overshoot straight into cruise.
    - **Glass Fan (`"fan"`):** Left-to-right spatial domino entrance tilting gently flat via `perspective(1250px)` + `rotateX` with subtle edge flash.
  - **Glitch-free opposite vertical travel & smooth capsule morph (`~5.65 s` total):** Exact integer loop wrapping with zero animated `filter: blur()` on scrolling tracks; columns close gaps, condense vertically, fade inner details, and fuse pixel-for-pixel (with a subtle matte sheen) into the real centered `.command-dock` search bar via `targetRef.getBoundingClientRect()`. Immediately bypasses on error, setup, recovery, or `prefers-reduced-motion`.
  - **Post-animation bottom-right pop-ups:** Once the morph completes, `StartupActivityToast` slides in from the bottom-right corner strictly when real startup reconciliation / queued catch-up / manual reconcile (`starting_up`, `live_dispatch_held`, `reconcile_active`) or local model warmup (`model_loading && !model_loaded`) is active — showing live filenames & real chunk counts when available, transitioning briefly to a `Done` checkmark, and auto-dismissing (with manual `✕` close).
