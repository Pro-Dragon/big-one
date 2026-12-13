# Big-one Architecture Documentation

Big-one is a local semantic file-search application designed for Windows. It provides fast, accurate semantic and keyword search capabilities over local files, keeping its index updated in near real-time without polling or relying on high-overhead filesystem watchers.

This document details the complete system architecture, explaining how the backend service and the search application interact.

---

## 1. High-Level Architecture

The system is split into two independent processes to resolve privilege boundaries:

1. **BigOneService (The Watcher)**: Runs with administrator privileges to read the low-level NTFS USN Journal. It detects changes, tracks file identities, and translates raw filesystem events into clean, actionable messages.
2. **Big-one App (The Search Engine)**: Runs with standard user privileges. It receives events from the service, processes the files (text extraction, chunking, embeddings), and serves search queries to the user.

They communicate exclusively via a local **Named Pipe**.

```mermaid
flowchart TD
    subgraph Filesystem
        NTFS[(NTFS Volume)] --> USN[USN Journal]
    end

    subgraph "BigOneService (Admin)"
        USN --> Reader[USN Reader]
        Reader --> Decoder[Decoder]
        Decoder --> Resolver[Path Resolver & Tracker]
        Resolver <--> StateDB[(state.db)]
        Resolver --> Normalizer[Normalizer]
        Normalizer --> Deduplicator[Deduplicator]
        Deduplicator --> ChangeLog[Change Log (state.db)]
    end

    subgraph "IPC"
        ChangeLog --> Pipe((Named Pipe\n\\\\.\\pipe\\BigOneChanges))
    end

    subgraph "Big-one App (User)"
        Pipe --> PipeClient[Pipe Client]
        PipeClient --> IndexMgr[Index Manager]
        
        IndexMgr --> Extractor[Text Extractor]
        Extractor --> Chunker[Chunker]
        Chunker --> Embedder[Embeddings Engine]
        
        Embedder --> SearchDB[(search.db)]
        IndexMgr --> SearchDB
        
        SearchEngine[Search Engine\n(BM25 + Semantic)] --> SearchDB
    end
```

---

## 2. The Two Databases

To keep concerns separated, the service and the app maintain entirely separate SQLite databases. **The permanent link between the two databases is the `file_id` (the NTFS unique file reference number).**

### 2.1. `state.db` (Service)
Maintains the state of the filesystem and the history of recent changes. The app never accesses this database.

* **`file_state`**: Maps `file_id` to its full path and parent. Contains `parent_id`, `name`, `path`, `is_directory`, and `last_usn`.
* **`usn_checkpoint`**: Tracks the last USN the service read from the NTFS journal (`volume`, `journal_id`, `last_usn`).
* **`change_log`**: A sequential log of normalized events (`INDEX`, `DELETE`) with their associated `usn`, `file_id`, and `path`. Crucial for allowing the app to catch up on missed events.

### 2.2. `search.db` (App)
Maintains the search index, chunks, embeddings, and application sync state. The service never accesses this database.

* **`doc_info`**: Metadata for indexed files (`file_id`, `title`, `path`, `extension`, `size`, `modified_time`).
* **`doc_chunk_data`**: The extracted text broken into manageable chunks.
* **`bm25_index`**: Inverted index for fast keyword search (term frequencies mapped to chunks).
* **`chunk_embeddings`**: Serialized vectors for semantic search via sentence-transformers.
* **`app_checkpoint`**: Tracks the `last_usn` that the app has successfully ingested into the index.

---

## 3. Data Flow & Inter-Process Communication (IPC)

Because the app might be closed while changes happen on the filesystem, the service handles a **Sync Barrier** to prevent missed events.

### 3.1. The Connection Handshake (Sync Mode)
When the app starts, it connects to the Named Pipe and asks for all changes since its last known checkpoint.

1. **App**: Reads `last_usn` from `app_checkpoint` (e.g., `1000`).
2. **App**: Sends `{ "action": "SYNC_REQUEST", "last_usn": 1000 }` to the service.
3. **Service**: Snapshots its current USN (e.g., `1500`).
4. **Service**: Queries `change_log` for events between `1000` and `1500`.
5. **Service**: Streams these historical events to the app.
6. **Service**: Sends `{ "action": "SYNC_DONE", "usn": 1500 }`.

### 3.2. Live Mode
Once `SYNC_DONE` is received, the app transitions to live mode. As the user saves, deletes, or renames files, the service processes the USN journal in real-time and pushes events down the pipe immediately.

**Pipe Message Format:**
```json
{
  "version": 1,
  "action": "INDEX",
  "file_id": "844424930132630",
  "path": "C:\\Users\\DHANUSH\\Documents\\report.pdf",
  "name": "report.pdf",
  "usn": 28106419000
}
```

---

## 4. Subsystem Details

### 4.1. BigOneService (Change Detection)
* **USN Journal**: A feature of NTFS that records every change on the volume. The service decodes bitmasks (like `DATA_OVERWRITE` or `FILE_CREATE`) into unified flags.
* **Deduplication**: A single file save operation can generate 5-10 USN records. The service collapses these rapid events into a single `INDEX` event.
* **Rename Tracking**: NTFS file IDs persist across renames. If a folder is renamed, the service bulk-updates the paths of all children in `state.db` and emits `INDEX` events for the new paths.

### 4.2. Big-one App (Indexing & Search)
* **Extraction**: When an `INDEX` event is received, `Extractor/` reads the file (supports `.pdf`, `.docx`, `.txt`, `.md`).
* **Chunking**: `chunking/` splits text into overlapping windows (e.g., 4 sentences with 1 sentence overlap) to preserve context for embeddings.
* **Indexing**: 
  * Calculates BM25 keyword frequencies and stores them in `bm25_index`.
  * Generates dense vector representations using a local `sentence-transformers` model and stores them in `chunk_embeddings`.
* **Search Engine**: 
  * Combines Keyword Search (BM25) and Semantic Search (Embeddings).
  * Uses **Reciprocal Rank Fusion (RRF)** to combine the results from both methods, returning a unified list of highly relevant chunks and their parent documents.

---

## 5. File Lifecycle Examples

### 5.1. File Creation / Modification
1. **NTFS**: User saves `notes.txt`.
2. **Service**: Reads `FILE_CREATE`, `DATA_EXTEND` from USN. Normalizes to a single `INDEX` event. Logs to `change_log`.
3. **App**: Receives `INDEX` over pipe.
4. **App (Index Manager)**: 
   - Checks if `file_id` exists. If modifying, deletes old chunks.
   - Extracts text, chunks it, generates embeddings.
   - Saves to `search.db`. Updates `app_checkpoint.last_usn`.

### 5.2. File Deletion
1. **NTFS**: User deletes `notes.txt`.
2. **Service**: Reads `FILE_DELETE`. Removes from `file_state`, logs `DELETE` to `change_log`.
3. **App**: Receives `DELETE` event.
4. **App (Index Manager)**: Finds document by `file_id`. Cascading deletes all related chunks, BM25 terms, and embeddings.

### 5.3. Renaming
1. **NTFS**: User renames `notes.txt` to `todo.txt`.
2. **Service**: Reads `RENAME_OLD_NAME` and `RENAME_NEW_NAME`. Recognizes it's the same `file_id`. Updates path in `file_state`. Normalizes to `INDEX`.
3. **App**: Receives `INDEX` with new path. Deletes old chunks and re-indexes the document under the new name, keeping search results perfectly in sync with the filesystem.

---

## 6. Project Directory Structure

```text
Big-one/
├── service/                    # The Windows Service (Change Watcher)
│   ├── config.py               # Settings (volume, pipe name)
│   ├── models.py               # Data models (FileChange, Action)
│   ├── usn_*.py                # Low-level NTFS Journal parsing
│   ├── state_store.py          # state.db SQLite interactions
│   ├── change_processor.py     # Main logic translating USN to events
│   └── pipe_server.py          # IPC named pipe server
│
├── app/                        # The Search Engine Application
│   ├── ipc/pipe_client.py      # Connects to service pipe, handles sync
│   ├── core/                   # Search engine, index manager
│   ├── Extractor/              # Parsers for PDF, DOCX, etc.
│   ├── chunking/               # Text segmentation logic
│   └── search_methods/         # BM25, Semantic, and Hybrid search
│
├── tests/                      # Pytest suite
└── ARCHITECTURE.md             # This document
```
