# Big-one — Windows Filesystem Change Detection Service

A Windows service that watches your filesystem for changes and tells your application exactly what happened — in plain, simple events.

```
File created?    → INDEX(file_id, path)
File modified?   → INDEX(file_id, path)
File renamed?    → INDEX(file_id, new_path)
File deleted?    → DELETE(file_id, path)
```

That's it. No parsing, no embeddings, no AI. Just clean, reliable filesystem events.

---

## Why Does This Exist?

Big-one is a local semantic file-search application. Before you can search your files, you need to **know when they change**. That's what this service does.

Windows doesn't give you a simple "this file changed" notification that survives reboots. So we use the **NTFS USN Journal** — a low-level change log built into the filesystem itself. The journal records every single file operation on the drive, and it persists even when your computer is off.

The problem? Reading the USN journal requires **administrator privileges**. Your search app shouldn't need admin rights just to find your documents.

**Solution:** Split it into two processes.

```
┌─────────────────────────────┐
│  BigOneService              │  ← Runs as Windows Service (admin)
│                             │
│  Reads USN Journal          │
│  Tracks file identities     │
│  Resolves full paths        │
│  Deduplicates noise         │
│                             │
│  Sends clean events ──────────────┐
└─────────────────────────────┘     │
                                    │  Named Pipe
┌─────────────────────────────┐     │
│  Big-one Application        │  ←──┘  Runs as normal user
│                             │
│  Receives: INDEX / DELETE   │
│  Does: extract, chunk,      │
│        embed, search        │
└─────────────────────────────┘
```

---

## How It Works

### The Big Picture

```
         NTFS Filesystem (C:\)
                 │
                 ▼
         ┌───────────────┐
         │  USN Journal   │  Every file operation is recorded here
         └───────┬───────┘
                 │
                 ▼
         ┌───────────────┐
         │  USN Reader    │  Opens C:\ volume, reads raw journal records
         └───────┬───────┘
                 │
                 ▼
         ┌───────────────┐
         │  USN Decoder   │  Translates reason bitmasks into flags
         └───────┬───────┘
                 │
                 ▼
     ┌───────────────────────┐
     │   Change Processor     │
     │                        │
     │  ┌──────────────────┐  │
     │  │ Path Resolver    │  │  Turns file IDs into full paths
     │  ├──────────────────┤  │
     │  │ Rename Tracker   │  │  Correlates rename old/new pairs
     │  ├──────────────────┤  │
     │  │ State Store      │  │  SQLite DB of every tracked file
     │  └──────────────────┘  │
     └───────────┬───────────┘
                 │
                 ▼
         ┌───────────────┐
         │  Normalizer    │  Maps USN reasons → INDEX or DELETE
         └───────┬───────┘
                 │
                 ▼
         ┌───────────────┐
         │  Deduplicator  │  10 USN records for 1 save → 1 event
         └───────┬───────┘
                 │
                 ▼
         ┌───────────────┐
         │  Checkpoint    │  Saves progress so we don't re-read
         └───────┬───────┘
                 │
                 ▼
         ┌───────────────┐
         │  Named Pipe    │  Sends JSON events to the application
         └───────────────┘
```

### Step by Step

#### 1. Initial Scan (First Run Only)

When the service starts for the first time, it walks `C:\Users` and records every file and directory:

```
C:\Users\Dhanush\Documents\report.pdf
    → file_id: 15481123719451170  (real NTFS identity)
    → parent_id: 13229323905765920
    → is_directory: false
```

This is stored in a SQLite database. After this, the service never needs to scan everything again.

#### 2. Live Change Detection

The service continuously reads new USN journal entries:

```
USN Record:
    file_id:   500
    parent_id: 300
    filename:  report.pdf
    reason:    FILE_CREATE (0x00000100)
```

#### 3. Path Resolution

The service looks up the parent in its database:

```
parent_id 300 → C:\Users\Dhanush\Documents
```

So the full path is:

```
C:\Users\Dhanush\Documents\report.pdf
```

#### 4. Normalization

Raw USN reasons are translated to simple actions:

```
FILE_CREATE        → INDEX
DATA_OVERWRITE     → INDEX
DATA_EXTEND        → INDEX
DATA_TRUNCATION    → INDEX
BASIC_INFO_CHANGE  → INDEX
RENAME_NEW_NAME    → INDEX
FILE_DELETE        → DELETE
CLOSE (alone)      → ignored
```

#### 5. Deduplication

Saving a file can generate 5-10 USN records. The service collapses them:

```
Input:                    Output:
  DATA_OVERWRITE            
  DATA_EXTEND        →     INDEX (once)
  BASIC_INFO_CHANGE        
  CLOSE                    
```

#### 6. Final Event

The application receives a single, clean JSON message:

```json
{
    "version": 1,
    "action": "INDEX",
    "file_id": "15481123719451170",
    "path": "C:\\Users\\Dhanush\\Documents\\report.pdf"
}
```

---

## Key Design Decisions

### Why USN Journal Instead of Watchdog?

| Feature | Watchdog | USN Journal |
|---|---|---|
| Survives reboot | ❌ Misses changes while off | ✅ Journal persists on disk |
| Needs constant running | ✅ Must be running to detect | ✅ Can replay missed events |
| Rename tracking | ⚠️ Sees as delete + create | ✅ Same file_id, old→new name |
| Performance | ⚠️ Per-directory watchers | ✅ Single volume-level read |
| Identity tracking | ❌ Path-based only | ✅ Real NTFS file IDs |
| Admin required | ❌ No | ✅ Yes (hence the service) |

### Why Real NTFS File IDs?

If you rename `report.pdf` to `final_report.pdf`, the **file ID stays the same**. The service knows it's the same file. No duplicate indexing, no phantom deletions.

```
Before rename:  file_id=500 → C:\Users\Dhanush\report.pdf
After rename:   file_id=500 → C:\Users\Dhanush\final_report.pdf
                ^^^^^^^^                                
                Same identity. One INDEX event.
```

### Why a Windows Service?

Reading `\\.\C:` requires administrator privileges. A Windows service runs with system-level access automatically — your search application doesn't need to ask for admin rights.

---

## Project Structure

```
Big-one/
│
├── service/                    ← The Windows Service (this README)
│   ├── __init__.py
│   ├── config.py               ← Constants: volume, paths, pipe name
│   ├── models.py               ← FileChange, FileState, Action enum
│   ├── usn_reader.py           ← Opens C:\, reads raw USN records
│   ├── usn_decoder.py          ← USN reason bitmask → human flags
│   ├── bootstrap.py            ← Initial full scan of C:\Users
│   ├── state_store.py          ← SQLite: file_state + usn_checkpoint
│   ├── path_resolver.py        ← file_id/parent_id → full path
│   ├── rename_tracker.py       ← Correlates RENAME_OLD + RENAME_NEW
│   ├── change_processor.py     ← Main logic: USN record → FileChange
│   ├── normalizer.py           ← USN reasons → INDEX/DELETE
│   ├── deduplicator.py         ← Collapses duplicate events
│   ├── pipe_server.py          ← Named Pipe server with DACL security
│   └── main.py                 ← Service entry point (SvcDoRun)
│
├── app/                        ← The Search Application (separate)
│   ├── ipc/pipe_client.py      ← Connects to the named pipe
│   ├── core/                   ← Indexing, retrieval, search engine
│   ├── Extractor/              ← PDF, DOCX, TXT text extraction
│   ├── chunking/               ← Sentence chunking
│   └── search_methods/         ← Semantic, keyword, hybrid search
│
├── tests/                      ← Unit & integration tests
│   ├── test_normalizer.py
│   ├── test_deduplicator.py
│   ├── test_rename_tracker.py
│   ├── test_path_resolver.py
│   ├── test_change_processor.py
│   └── test_end_to_end.py
│
└── watcher/                    ← Old Watchdog prototype (not used)
```

---

## Data Flow Examples

### Creating a File

```
You save "notes.txt" in Documents
        │
        ▼
USN Journal records:
    FILE_CREATE   (file_id=500, parent_id=300, name="notes.txt")
    DATA_EXTEND   (file_id=500)
    CLOSE         (file_id=500)
        │
        ▼
Path Resolution:
    parent_id 300 → "C:\Users\Dhanush\Documents"
    full path     → "C:\Users\Dhanush\Documents\notes.txt"
        │
        ▼
Normalization:
    FILE_CREATE → INDEX
    DATA_EXTEND → INDEX
    CLOSE       → (ignored)
        │
        ▼
Deduplication:
    INDEX + INDEX → INDEX (once)
        │
        ▼
Named Pipe → Application:
    {"action": "INDEX", "file_id": "500", "path": "C:\\Users\\Dhanush\\Documents\\notes.txt"}
```

### Renaming a Directory

This is the hardest case. When you rename a directory, every file inside it has a new path.

```
Rename "Documents" → "Work"
        │
        ▼
USN Records:
    RENAME_OLD_NAME  (file_id=300, name="Documents")
    RENAME_NEW_NAME  (file_id=300, name="Work")
        │
        ▼
Service Logic:
    1. Correlate old + new using file_id=300
    2. Update directory: 300 → "C:\Users\Dhanush\Work"
    3. Find all children of 300 in database
    4. Bulk-update all descendant paths:
         "C:\Users\Dhanush\Documents\*"
           → "C:\Users\Dhanush\Work\*"
        │
        ▼
Events Emitted:
    INDEX(300, "C:\Users\Dhanush\Work")
    INDEX(500, "C:\Users\Dhanush\Work\notes.txt")
    INDEX(501, "C:\Users\Dhanush\Work\report.pdf")
    INDEX(502, "C:\Users\Dhanush\Work\sub\data.csv")
```

### Deleting a File

```
You delete "notes.txt"
        │
        ▼
USN Record:
    FILE_DELETE  (file_id=500)
        │
        ▼
Service Logic:
    1. Look up file_id=500 in database
    2. Found: "C:\Users\Dhanush\Documents\notes.txt"
    3. Remove from database
    4. Emit DELETE with the known path
        │
        ▼
Named Pipe → Application:
    {"action": "DELETE", "file_id": "500", "path": "C:\\Users\\Dhanush\\Documents\\notes.txt"}
```

---

## Database Schema

The service maintains its own SQLite database (separate from the search index).

**Location:** `C:\BigOneTest\state.db` (development) or `C:\ProgramData\BigOne\state.db` (production)

### file_state

Every file and directory under `C:\Users`:

```sql
CREATE TABLE file_state (
    file_id       TEXT PRIMARY KEY,   -- Real NTFS file reference number
    parent_id     TEXT,               -- Parent directory's file ID
    name          TEXT NOT NULL,      -- Filename only (e.g., "report.pdf")
    path          TEXT NOT NULL,      -- Full path (e.g., "C:\Users\Dhanush\Documents\report.pdf")
    is_directory  INTEGER NOT NULL,   -- 1 = directory, 0 = file
    last_usn      TEXT NOT NULL       -- Last USN that updated this entry
);

CREATE INDEX idx_file_state_parent ON file_state(parent_id);
```

### usn_checkpoint

Where the service left off reading:

```sql
CREATE TABLE usn_checkpoint (
    volume          TEXT PRIMARY KEY,  -- "\\.\C:"
    journal_id      TEXT NOT NULL,     -- Current NTFS journal ID
    last_usn        TEXT NOT NULL,     -- Last successfully processed USN
    last_sync_time  TEXT NOT NULL      -- ISO timestamp
);
```

---

## Restart & Recovery

The service is designed to **never miss a change**, even across reboots.

```
Service Starts
      │
      ▼
  Open C:\ volume
      │
      ▼
  Query USN Journal
      │
      ▼
  Load Checkpoint from SQLite
      │
      ├── No checkpoint?
      │       → Full scan of C:\Users
      │       → Start tracking from current USN
      │
      ├── Journal ID changed?
      │       → Journal was recreated
      │       → Full rescan required
      │
      ├── Checkpoint USN < Journal's First USN?
      │       → Old records rolled over
      │       → Full rescan required
      │
      └── Everything matches?
              → Resume from checkpoint USN
              → Process only new changes
```

A full rescan only happens when the journal history is genuinely lost. Normal restarts replay from exactly where they stopped.

---

## IPC Protocol

The service communicates via a Named Pipe at `\\.\pipe\BigOneChanges`.

### Message Format

One JSON object per line, newline-delimited:

```json
{"version": 1, "action": "INDEX", "file_id": "15481123719451170", "path": "C:\\Users\\Dhanush\\Documents\\report.pdf"}
{"version": 1, "action": "DELETE", "file_id": "15481123719451170", "path": "C:\\Users\\Dhanush\\Documents\\report.pdf"}
```

### Fields

| Field | Type | Description |
|---|---|---|
| `version` | `int` | Protocol version (always `1`) |
| `action` | `string` | `"INDEX"` or `"DELETE"` |
| `file_id` | `string` | NTFS file reference number (as string for 128-bit safety) |
| `path` | `string` | Full Windows path with escaped backslashes |

### Security

The pipe uses an explicit DACL that grants access to all authenticated users. This allows the non-elevated application to connect to the elevated service's pipe.

---

## Setup & Usage

### Prerequisites

- Windows 10/11
- Python 3.14+
- Admin privileges (for the service)

### Create the Windows Environment

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip uv
uv sync
```

The project pins its dependency versions in `uv.lock`. Run the app from the project root so the local database remains at `search.db`.

Download the sentence model once while internet access is available. The app then loads it from the local Hugging Face cache:

```powershell
python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2', device='cpu')"
python -c "import nltk; nltk.download('punkt_tab')"
```

```powershell
python -u -m app.core.main
```

The first indexing run scans the current Windows user's home folder. Model loading is configured for offline use after the one-time download above. The `-u` option displays startup and indexing progress immediately.

For service development, install the same project dependencies into this environment; `pywin32` is included automatically on Windows.

### Run Tests (No Admin Needed)

```powershell
python -m pytest tests/ -v
```

```
tests/test_normalizer.py          10 passed
tests/test_deduplicator.py         7 passed
tests/test_rename_tracker.py       7 passed
tests/test_path_resolver.py        6 passed
tests/test_change_processor.py    10 passed
tests/test_end_to_end.py          11 passed

============================= 51 passed ==============================
```

### Install as Windows Service (Admin Required)

```powershell
# Run PowerShell as Administrator
python service\main.py install
python service\main.py start
```

### Connect from the Application

```python
import json
import win32file

pipe = win32file.CreateFile(
    r"\\.\pipe\BigOneChanges",
    win32file.GENERIC_READ,
    0, None,
    win32file.OPEN_EXISTING,
    0, None,
)

while True:
    _, data = win32file.ReadFile(pipe, 65536)
    
    for line in data.decode("utf-8").strip().split("\n"):
        event = json.loads(line)
        
        if event["action"] == "INDEX":
            print(f"Re-index: {event['path']}")
        
        elif event["action"] == "DELETE":
            print(f"Remove: {event['path']}")
```

### Service Management

```powershell
python service\main.py start     # Start the service
python service\main.py stop      # Stop the service
python service\main.py restart   # Restart
python service\main.py remove    # Uninstall
```

---

## USN Record Format

For reference, the NTFS USN record layouts used by the parser:

### Version 2 (64-bit file references)

```
Offset  Size  Field
──────  ────  ─────
  0      4    RecordLength
  4      2    MajorVersion (2)
  6      2    MinorVersion
  8      8    FileReferenceNumber
 16      8    ParentFileReferenceNumber
 24      8    USN
 40      4    Reason
 52      4    FileAttributes
 56      2    FileNameLength
 58      2    FileNameOffset
 60      ?    FileName (UTF-16LE)
```

### Version 3 (128-bit file references)

```
Offset  Size  Field
──────  ────  ─────
  0      4    RecordLength
  4      2    MajorVersion (3)
  6      2    MinorVersion
  8     16    FileReferenceNumber
 24     16    ParentFileReferenceNumber
 40      8    USN
 56      4    Reason
 68      4    FileAttributes
 72      2    FileNameLength
 74      2    FileNameOffset
 76      ?    FileName (UTF-16LE)
```

---

## USN Reason Flags

| Flag | Value | Meaning | Service Action |
|---|---|---|---|
| `DATA_OVERWRITE` | `0x00000001` | File contents replaced | INDEX |
| `DATA_EXTEND` | `0x00000002` | File grew larger | INDEX |
| `DATA_TRUNCATION` | `0x00000004` | File shrunk | INDEX |
| `FILE_CREATE` | `0x00000100` | New file created | INDEX |
| `FILE_DELETE` | `0x00000200` | File deleted | DELETE |
| `RENAME_OLD_NAME` | `0x00001000` | Rename (before) | *(buffered)* |
| `RENAME_NEW_NAME` | `0x00002000` | Rename (after) | INDEX |
| `BASIC_INFO_CHANGE` | `0x00008000` | Timestamps/attributes changed | INDEX |
| `CLOSE` | `0x80000000` | Handle closed | *(ignored alone)* |

---

## Error Handling

The service handles these failure cases explicitly:

| Error | What Happens |
|---|---|
| Access denied to `\\.\C:` | Service fails to start, logs error |
| USN Journal not active | Service fails to start, logs error |
| Journal ID changed | Full state rebuild triggered |
| Checkpoint USN rolled over | Full state rebuild triggered |
| File can't be opened (during scan) | Skipped with warning, continues |
| Unknown parent directory | Event skipped (path unresolvable) |
| Pipe client disconnects | Service waits for reconnection |
| SQLite error | Logged, service continues |
| Unknown USN record version | Record skipped, continues |

---

## Architecture Principles

1. **The filesystem is the source of truth.** The database is derived state.
2. **The USN journal is a notification mechanism**, not a database. We use it to know *what* changed, then look up *where* it is.
3. **File IDs are identity.** Paths change (renames, moves). NTFS file IDs don't.
4. **The service is a translator.** It converts low-level NTFS events into high-level application events.
5. **Correctness over performance.** Records are processed in USN order. No parallel record processing that could corrupt state.
6. **The checkpoint must not lie.** It only advances after records are fully processed and events are sent.
7. **The application shouldn't need to understand USN.** It receives `INDEX` and `DELETE`. Nothing else.

---

## License

This project is part of Big-one, a local semantic file-search application.
