# Big-one: Revised Implementation Plan (v2)

## Architecture (Final)

```
                    NTFS
                     │
                     ▼
                USN JOURNAL
                     │
                     ▼
          ┌──────────────────────┐
          │    BigOneService     │
          │                      │
          │  USN Reader          │
          │  Decoder             │
          │  Path Resolver       │
          │  Rename Tracker      │
          │  State Store         │
          │  Normalizer          │
          │  Deduplicator        │
          │  Change Log  ← NEW   │
          └──────────┬───────────┘
                     │
                     │ Named Pipe
                     │
             ┌───────┴────────┐
             │                │
             ▼                ▼
       SYNC / REPLAY       LIVE EVENTS
             │                │
             └───────┬────────┘
                     ▼
          ┌──────────────────────┐
          │      Big-one App     │
          │                      │
          │  Pipe Client         │
          │  Index Manager       │
          │  Extractor           │
          │  Chunker             │
          │  BM25 (SQLite)       │
          │  Embeddings (SQLite) │
          │  Search              │
          │  app_checkpoint      │
          └──────────────────────┘
```

---

## The Two Databases

### state.db (Service — never touched by App)
```
file_state table:
  file_id       → NTFS permanent unique ID
  parent_id     → parent folder file_id
  name          → filename
  path          → full path
  is_directory  → True/False
  last_usn      → USN when last changed

usn_checkpoint table:
  volume        → e.g. \\.\C:
  journal_id    → NTFS journal ID
  last_usn      → last USN the SERVICE processed from NTFS

change_log table: ← NEW
  id            → auto primary key
  usn           → the USN of this event
  action        → "INDEX" or "DELETE"
  file_id       → NTFS file ID
  path          → full path at time of event
  name          → filename at time of event
```

### search.db (App — never touched by Service)
```
doc_info table:
  id            → auto primary key
  file_id       → NTFS file ID (links app ↔ service)
  title         → filename
  path          → full path
  extension     → .pdf / .docx / .txt / .md
  size          → bytes
  modified_time → timestamp

doc_chunk_data table:
  id            → auto primary key
  document_id   → → doc_info.id
  chunk_id      → global sequential chunk number
  chunk         → text content

bm25_index table: ← Phase 2
  term          → stemmed word
  chunk_id      → chunk that contains this term
  frequency     → how many times term appears

chunk_embeddings table: ← Phase 3
  chunk_id      → matches doc_chunk_data.chunk_id
  embedding     → BLOB (serialized numpy vector)

app_checkpoint table:
  id=1          → single row always
  last_usn      → last USN the APP has successfully indexed
```

> `file_id` is the permanent bridge between the two databases.
> It never changes even if the file is renamed or moved.

---

## Two Independent Checkpoints

```
SERVICE checkpoint (usn_checkpoint table in state.db):
  "I have read and processed USN 28106418896 from NTFS."
  → Updated every USN poll cycle

APP checkpoint (app_checkpoint table in search.db):
  "I have successfully extracted/indexed USN 28106418896."
  → Updated only after the App finishes processing each event
```

These are separate. The service keeps running when the app is closed.
The app can be behind the service by minutes or hours — that's fine.

---

## Pipe Protocol (Final)

### App → Service (on connect)
```json
{
  "version": 1,
  "action": "SYNC_REQUEST",
  "last_usn": 28106418896
}
```
`last_usn = 0` means first launch (send everything).

### Service → App (during sync and live)
```json
{
  "version": 1,
  "action": "INDEX",
  "file_id": 844424930132630,
  "path": "C:\\Users\\DHANUSH\\Documents\\report.pdf",
  "name": "report.pdf",
  "usn": 28106419000
}
```
```json
{
  "version": 1,
  "action": "DELETE",
  "file_id": 844424930132630,
  "path": "C:\\Users\\DHANUSH\\Documents\\report.pdf",
  "name": "report.pdf",
  "usn": 28106419400
}
```

### Service → App (end of sync batch)
```json
{
  "version": 1,
  "action": "SYNC_DONE",
  "usn": 28106419500
}
```
After this message the app enters **LIVE mode**.
`usn` in SYNC_DONE = the boundary USN. Live events will have USN > this value.

---

## Why `change_log` Fixes the Deletion Problem

Without `change_log`:
```
USN 100 → create A.txt   → added to file_state
USN 110 → modify A.txt   → updated in file_state
USN 120 → delete A.txt   → REMOVED from file_state ← gone!

App reconnects with last_usn = 110
Service queries: SELECT * FROM file_state WHERE last_usn > 110
Result: empty (A.txt was deleted, no longer in file_state)
App never learns A.txt was deleted → stale index ❌
```

With `change_log`:
```
change_log:
  usn=100  action=INDEX  file_id=99  path=A.txt
  usn=110  action=INDEX  file_id=99  path=A.txt
  usn=120  action=DELETE file_id=99  path=A.txt  ← still here!

App reconnects with last_usn = 110
Service queries: SELECT * FROM change_log WHERE usn > 110
Result: one DELETE event → app correctly removes A.txt ✅
```

---

## Sync Barrier — Preventing the Gap

Without barrier:
```
10:00:00  App connects, asks for changes after USN 100
10:00:01  Service starts replay query
10:00:02  User creates file → USN 150 happens right now
10:00:03  Service's replay query finishes (only sees USN ≤ 149)
10:00:04  Service sends SYNC_DONE
10:00:05  Live events start from USN 149+
          → USN 150 may be processed twice or missed ❌
```

With barrier (correct implementation):
```
App connects
   ↓
Service: replay_until = CURRENT_USN  ← snapshot NOW before any query
   ↓
Service sends: change_log WHERE usn > app_last_usn AND usn <= replay_until
   ↓
Service sends: SYNC_DONE { usn: replay_until }
   ↓
Live events continue from: usn > replay_until ← guaranteed no gap ✅
```

---

## Step-by-Step Flow

### STEP 1 — Service starts (already built ✅)
```
Service starts
  → Check state.db for USN checkpoint
  → If first run: full scan of C:\Users → populate file_state
  → Open Named Pipe, wait for App
  → Start USN poll loop
    → For each USN event:
        - Resolve path, filter scope
        - Normalize to INDEX or DELETE
        - Write to file_state (upsert/delete)
        - Write to change_log ← NEW
        - Send over pipe to App (if connected)
```

### STEP 2 — App starts
```
App starts
  → Connect to Named Pipe (wait until Service ready)
  → Open search.db, create tables if needed
  → Read app_checkpoint.last_usn (0 if first launch)
  → Send: { action: "SYNC_REQUEST", last_usn: X }
  → Receive INDEX/DELETE events from Service
  → Process each event (extract → chunk → embed → store)
  → Update app_checkpoint.last_usn after each event
  → Receive SYNC_DONE → enter LIVE mode
  → Continue receiving live INDEX/DELETE events
```

### STEP 3 — Service handles SYNC_REQUEST
```
Service receives SYNC_REQUEST { last_usn: 100 }
  → snapshot: replay_until = service's current USN
  → Query: SELECT * FROM change_log WHERE usn > 100 AND usn <= replay_until ORDER BY usn
  → Send each row as INDEX or DELETE event (with usn field)
  → Send: { action: "SYNC_DONE", usn: replay_until }
  → Resume live USN polling from replay_until onward
```

### STEP 4 — App processes INDEX event
```
Receive: { action: INDEX, file_id: 123, path: "...\report.pdf", usn: 150 }
  → Look up file_id=123 in doc_info
  → If exists: delete old chunks + BM25 entries + embeddings
  → Extract text from path (PDF/DOCX/TXT/MD)
  → If unsupported format: skip
  → Chunk text (4 sentences, 1 overlap)
  → Embed chunks (sentence-transformers)
  → INSERT into doc_info (with file_id=123)
  → INSERT chunks into doc_chunk_data
  → INSERT BM25 terms into bm25_index
  → INSERT embeddings into chunk_embeddings
  → UPDATE app_checkpoint SET last_usn = 150
```

### STEP 5 — App processes DELETE event
```
Receive: { action: DELETE, file_id: 123, usn: 160 }
  → Look up file_id=123 in doc_info → get document_id
  → If not found: skip (already removed)
  → DELETE from chunk_embeddings WHERE chunk_id IN (chunks of this doc)
  → DELETE from bm25_index WHERE chunk_id IN (chunks of this doc)
  → DELETE from doc_chunk_data WHERE document_id = ?
  → DELETE from doc_info WHERE file_id = 123
  → UPDATE app_checkpoint SET last_usn = 160
```

### STEP 6 — Search (fix + extend existing)
```
User types query
  → BM25 search (query bm25_index table in SQLite)
  → Semantic search (query chunk_embeddings table in SQLite)
  → RRF hybrid fusion
  → Fetch doc_info by chunk_id
  → Return: [{ title, path, score, chunk_preview }]
```

---

## Implementation Phases (Updated)

### Phase 1 — Database schema ✅ DONE
- [x] Add `file_id` to `doc_info`
- [x] Add `app_checkpoint` table
- [x] Fix `metadata` column bug in `retrieval.py`

### Phase 2 — Move BM25 to SQLite
- Add `bm25_index` table to `search.db`
- Rewrite `keyword_search.py`: SQLite reads/writes instead of pickle
- Add `remove_document(file_id)` method

### Phase 3 — Move embeddings to SQLite
- Add `chunk_embeddings` table to `search.db`
- Rewrite `semantic_search.py`: SQLite reads/writes instead of `.npy`
- Add `remove_embedding(chunk_id)` method

### Phase 4 — Service: add `change_log` + `usn` to events
- Add `change_log` table to `state.db`
- Write to `change_log` every time a normalized event is emitted
- Add `usn` field to `FileChange` model and pipe JSON
- Add `version: 1` to all pipe messages

### Phase 5 — Service: handle SYNC_REQUEST + sync barrier
- Service reads SYNC_REQUEST from pipe on new client connect
- Snapshots `replay_until = current_usn` before any query
- Queries `change_log WHERE usn > app_last_usn AND usn <= replay_until`
- Sends SYNC_DONE with `replay_until`

### Phase 6 — App: pipe handshake + IndexManager
- `pipe_client.py` sends SYNC_REQUEST with `last_usn`
- New `IndexManager` class processes INDEX/DELETE events
- Calls existing Extractor + chunking + BM25 + embeddings code
- Updates `app_checkpoint` after each event

### Phase 7 — App: daemon event loop
- Replace one-shot `main.py` script with a proper loop
- Startup: connect → SYNC_REQUEST → process catch-up events → SYNC_DONE → LIVE mode
- Loop: receive live events → process → checkpoint

---

## What Stays Unchanged

| Component | Status |
|---|---|
| `app/Extractor/` | ✅ No changes |
| `app/chunking/` | ✅ No changes |
| `app/search_methods/hybrid_search.py` | ✅ No changes |
| `service/usn_reader.py` | ✅ No changes |
| `service/path_resolver.py` | ✅ No changes |
| `service/rename_tracker.py` | ✅ No changes |
| `service/deduplicator.py` | ✅ No changes |
| `service/bootstrap.py` | ✅ No changes |
