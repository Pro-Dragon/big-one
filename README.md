# Big-one (Beta)

**Offline, privacy-first Windows 11 desktop file search.** Find documents by exact codes, filenames, typos, or plain-English meaning — without uploading a single byte to the cloud.

> **Status:** `v0.1.0-beta.1` — per-user Windows 11 desktop release (no Administrator rights required).

---

## Features

- **100% Offline & Private:** Zero cloud APIs, zero telemetry, and no raw document text stored in the index. Your files stay on your PC.
- **Hybrid Search (Sparse + Dense + Field):**
  - **Okapi BM25** (SQLite `WITHOUT ROWID` inverted index) for exact IDs, serial numbers, and rare words.
  - **Semantic Vector Search** (`all-MiniLM-L6-v2`, 384-dim embeddings in LanceDB, exact cosine scan) for natural-language paraphrases.
  - **BM25F Filename & Parent-Folder Channel** (CamelCase-aware while preserving alphanumeric IDs).
  - **Typo Recovery:** Bounded Damerau-Levenshtein fuzzy vocabulary fallback propagated to *both* BM25 and semantic search.
  - **Reciprocal Rank Fusion (RRF)** with cosine thresholding (`0.36`) to filter off-topic noise.
- **Built-in Scanned PDF OCR:** Automatically falls back to Windows 11's offline WinRT OCR (`Windows.Data.Pdf` + `Windows.Media.Ocr`) on image-heavy PDF pages — zero extra downloads or idle RAM.
- **Unicode NFKC Cleanup:** Folds PDF ligatures (`ﬁ`, `ﬂ`, `ﬀ`, `ﬃ`, `ﬄ`) consistently for both keyword and vector search.
- **Supported Formats:** `.pdf`, `.docx` (paragraphs + tables), `.txt`, `.md`.
- **Two-Process Architecture:** One lightweight headless Python background daemon owns the single AI model and Watchdog monitor; the **Tauri v2 + React** window connects over a local Windows Named Pipe. Closing the window keeps monitoring alive.
- **Crash-Safe Persistence:** Durable SQLite operation journal, generation-isolated root recovery, startup reconciliation with a held live-event dispatch gate, and automatic LanceDB compaction.

---

## System Requirements

- **OS:** Windows 11 (x64) with built-in WebView2
- **Privileges:** Standard user account (no Admin required)
- **Disk:** ~`2 GB` free (installer bundles Python runtime, LanceDB, and the offline `all-MiniLM-L6-v2` model)
- **RAM:** ~`1.3 GB` while the embedding model is warm (model loads on GUI open, never duplicated)

---

## Download (Beta)

Download **[Big-one_0.1.0-beta.1_x64-setup.exe](https://github.com/Pro-Dragon/big-one/releases/download/v0.1.0-beta.1/Big-one_0.1.0-beta.1_x64-setup.exe)** directly (~319 MB) and verify against **[SHA256SUMS.txt](https://github.com/Pro-Dragon/big-one/releases/download/v0.1.0-beta.1/SHA256SUMS.txt)** ([release notes](https://github.com/Pro-Dragon/big-one/releases/tag/v0.1.0-beta.1)).

> **Windows SmartScreen note:** Early beta builds are unsigned, so Windows may display *"Windows protected your PC — Unknown publisher"*. Click **More info → Run anyway** only after verifying you downloaded it from this repository's official Releases page.

---

## Development Setup

### Prerequisites
- Windows 11 (x64)
- Python 3.14 + `uv`
- Node.js + npm (for React UI)
- Rust stable (`x86_64-pc-windows-msvc`, for Tauri shell)

### 1. Python Environment & One-Time Offline Assets
```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip uv
uv sync

# One-time offline downloads while online:
python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2', device='cpu')"
python -c "import nltk; nltk.download('punkt_tab')"
```

### 2. Run Tests & Retrieval Evals
```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_tier1_retrieval_upgrades tests.test_tier2_nfkc_and_ocr -v
.\.venv\Scripts\python.exe -m evals.eval_retrieval
```

### 3. Build the Tauri + React App (Dev / Local Binary)
```powershell
cd ui
npm install
npm run build
npx tauri build --no-bundle
```

### 4. Build the Standalone Release Installer (NSIS)
```powershell
.\scripts\build_release.ps1
```
Outputs the per-user NSIS installer and `SHA256SUMS.txt` under `dist_release/`.

---

## Documentation

- [BIG_ONE_COMPLETE_GUIDE.md](BIG_ONE_COMPLETE_GUIDE.md) — Complete system & architecture guide
- [CHANGELOG_RETRIEVAL.md](CHANGELOG_RETRIEVAL.md) — Retrieval experiments, ablations, and eval metrics
- [CHANGELOG_BUGFIXES.md](CHANGELOG_BUGFIXES.md) — Audit fixes and maintenance log
- [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) — Bundled open-source & model licenses

> *Note:* The earlier Windows USN Journal service architecture lives on branch `archive/v2-usn-service` and is not part of the V1 desktop release.

---

## Data & Privacy

- **Installed (packaged) builds** store user data only in `%LOCALAPPDATA%\Big-one\` (`search.db`, `cache\lancedb\`, `logs\daemon.log`).
- **Development runs** store data locally in the repository root.
- **No raw file text is stored** in SQLite or LanceDB — only metadata, BM25 term statistics, and 384-dimensional vectors.

---

## License

Released under the [MIT License](LICENSE).
