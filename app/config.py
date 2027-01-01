import os
from pathlib import Path


# ---------------------------------------------------------------------------
# Paths & Storage
# ---------------------------------------------------------------------------

# Root directory of the Big-one repository (or packaged `engine/` sidecar directory).
PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Packaged builds place an empty `.bigone_packaged` marker in `engine/` (and/or set
# BIGONE_PACKAGED=1) so writable user data moves out of the install directory into
# `%LOCALAPPDATA%\Big-one\`, even when launched directly from Windows logon startup.
IS_PACKAGED = (
    os.environ.get("BIGONE_PACKAGED") == "1"
    or (PROJECT_ROOT / ".bigone_packaged").is_file()
)


def _resolve_data_dir() -> Path:
    explicit = os.environ.get("BIGONE_DATA_DIR", "").strip()
    if explicit:
        return Path(explicit)
    if IS_PACKAGED:
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(local_app_data) / "Big-one"
        return Path.home() / "AppData" / "Local" / "Big-one"
    return PROJECT_ROOT


# Writable runtime data root (dev mode stays in PROJECT_ROOT; packaged uses %LOCALAPPDATA%\Big-one).
DATA_DIR = _resolve_data_dir()

# SQLite database holding document metadata (doc_info), BM25 tables, and sync checkpoint.
SEARCH_DB_PATH = DATA_DIR / "search.db"

# Embedded LanceDB directory holding chunk vector embeddings.
LANCEDB_DIR = DATA_DIR / "cache" / "lancedb"

# Rotating daemon log directory (used in packaged / windowless pythonw runs).
LOG_DIR = Path(os.environ.get("BIGONE_LOG_DIR", "").strip() or (DATA_DIR / "logs"))

# LanceDB table name for chunk vectors.
LANCEDB_TABLE_NAME = "file_vectors"

# Stop-word list used by BM25 tokenization/preprocessing.
STOP_WORDS_PATH = PROJECT_ROOT / "app" / "lib" / "stop_words.txt"

# Optional bundled offline assets for packaged builds (zero internet required on first run).
_explicit_nltk = os.environ.get("BIGONE_NLTK_DATA", "").strip()
BUNDLED_NLTK_DATA = Path(_explicit_nltk) if _explicit_nltk else (PROJECT_ROOT / "nltk_data")
if BUNDLED_NLTK_DATA.is_dir():
    os.environ.setdefault("NLTK_DATA", str(BUNDLED_NLTK_DATA))

_explicit_model = os.environ.get("BIGONE_MODEL_DIR", "").strip()
BUNDLED_MODEL_DIR = (
    Path(_explicit_model) if _explicit_model else (PROJECT_ROOT / "models" / "all-MiniLM-L6-v2")
)


# ---------------------------------------------------------------------------
# Filesystem Traversal & Extraction Scope
# ---------------------------------------------------------------------------

# Default root folder scanned on a full index build.
INDEX_ROOT_DIR = Path.home()

# Supported file extensions supported by app/Extractor/extraction.py.
SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".txt", ".md"}

# Normalize extracted text via Unicode NFKC (folds PDF ligatures like ﬁ/ﬂ/ﬀ -> fi/fl/ff).
TEXT_NFKC_NORMALIZE = True

# Zero-dependency Windows 11 built-in offline OCR fallback for low-text PDF pages
# that contain embedded images (e.g., scanned certificates/receipts).
PDF_OCR_ENABLED = True
PDF_OCR_MIN_CHARS = 200
PDF_OCR_MAX_PAGES = 10
PDF_OCR_RENDER_WIDTH = 1800
PDF_OCR_TIMEOUT_SECONDS = 30

# Directory names skipped during os.walk (matched case-insensitively).
EXCLUDED_DIR_NAMES = {
    "AppData",
    "venv",
    "__pycache__",
    "node_modules",
    "cache",
    "CacheStorage",
}
EXCLUDED_DIRS = {name.casefold() for name in EXCLUDED_DIR_NAMES}


# ---------------------------------------------------------------------------
# Chunking & Indexing Batch Sizes
# ---------------------------------------------------------------------------

# Number of sentences grouped into each indexed chunk.
CHUNK_SIZE = 4

# Number of trailing sentences repeated in the next chunk to preserve context across boundaries.
CHUNK_OVERLAP = 1

# Number of chunks embedded and flushed to LanceDB + SQLite together during full builds.
# Measured sweet spot on local hardware: 256-512 balances fast writes, tiny manifests,
# bounded RAM, and good crash-recovery granularity.
PIPELINE_BATCH = 512

# Maximum number of chunk IDs placed in a single SQLite "WHERE ... IN (...)" query
# (kept below SQLite's default 999 host-parameter limit).
SQLITE_IN_BATCH_SIZE = 900


# ---------------------------------------------------------------------------
# Embedding Model & Vector Search
# ---------------------------------------------------------------------------

# Sentence-transformer model name (must match the local Hugging Face cache).
EMBEDDING_MODEL_NAME = "all-MiniLM-L6-v2"

# Vector dimension produced by EMBEDDING_MODEL_NAME (used for LanceDB Arrow schema).
EMBEDDING_DIM = 384

# Mini-batch size passed to model.encode() per CPU forward pass (8-16 stays CPU-cache-friendly
# without changing total vector count: 1 chunk still produces 1 vector).
EMBEDDING_BATCH_SIZE = 8

# Inference device passed to SentenceTransformer ("cpu" or "cuda").
EMBEDDING_DEVICE = "cpu"

# Force offline loading from local cache so searches/builds never block on network calls.
EMBEDDING_LOCAL_FILES_ONLY = True

# Distance metric used by LanceDB vector similarity queries ("cosine", "l2", or "dot").
LANCEDB_METRIC = "cosine"


# ---------------------------------------------------------------------------
# Hybrid Search & Ranking (BM25 + RRF)
# ---------------------------------------------------------------------------

# Okapi BM25 term-frequency saturation parameter (higher = repeat matches matter more).
BM25_K1 = 1.5

# Okapi BM25 length-normalization strength (0 = none, 1 = full length normalization).
BM25_B = 0.75

# Reciprocal Rank Fusion smoothing constant: score = 1 / (RRF_K + rank).
RRF_K = 60

# Document-level RRF branch weights (1.0 / 1.0 = equal weighting).
RRF_BM25_WEIGHT = 1.0
RRF_SEMANTIC_WEIGHT = 1.0

# Separate BM25F-style RRF channel weight for CamelCase-split filename + parent folder.
# Replaces the post-hoc top-50 FILENAME_MATCH_BOOST so filename matches can enter
# the candidate pool directly with proper IDF weighting and stemming.
RRF_FIELD_WEIGHT = 1.0

# Minimum cosine similarity required for a semantic candidate to enter RRF fusion.
# Filters out pure off-topic noise (unanswerable eval queries scored <= 0.357).
SEMANTIC_MIN_COSINE = 0.36

# Legacy additive RRF bonus (kept at 0.0 when RRF_FIELD_WEIGHT > 0 to avoid double-counting).
FILENAME_MATCH_BOOST = 0.0

# Fuzzy vocabulary fallback for misspelled query terms (only runs when exact term df == 0).
BM25_FUZZY_ENABLED = True
BM25_FUZZY_TERM_WEIGHT = 0.7
BM25_FUZZY_MAX_EXPANSIONS = 3

# Propagate BM25's zero-df fuzzy typo corrections into semantic search too
# (runs an extra encode only when at least one misspelled token is corrected).
SEMANTIC_FUZZY_REWRITE = True

# For longer queries (>= 4 stemmed terms), require at least this many distinct terms
# in the same BM25 chunk unless the document also passes SEMANTIC_MIN_COSINE.
BM25_MIN_QUERY_TERMS_FOR_GATE = 4
BM25_MIN_CHUNK_TERMS_MULTI = 2

# Default number of deduplicated file results returned by a search query.
DEFAULT_SEARCH_LIMIT = 5

# Extra candidates retrieved from BM25 and LanceDB before fusing via RRF:
# each method fetches (limit + SEARCH_CANDIDATE_BUFFER) chunks.
SEARCH_CANDIDATE_BUFFER = 500

# Maximum fused chunks considered before deduplicating down to `limit` distinct documents:
# RRF evaluates up to (limit * RRF_CANDIDATE_MULTIPLIER) fused entries.
RRF_CANDIDATE_MULTIPLIER = 500

# Temporary query used when running app/core/main.py directly.
DEFAULT_QUERY = "health"


# ---------------------------------------------------------------------------
# V1 User-Mode Filesystem Monitoring & Reconciliation
# ---------------------------------------------------------------------------

# Additional Windows profile/system and dev-toolchain directories excluded during
# user-mode watching and reconciliation (matched case-insensitively alongside
# EXCLUDED_DIRS and dot-dirs).
MONITOR_EXTRA_EXCLUDED_DIR_NAMES = {
    "Application Data",
    "Local Settings",
    "Cookies",
    "NetHood",
    "PrintHood",
    "Recent",
    "SendTo",
    "Start Menu",
    "Templates",
    "My Documents",
    "OneDriveTemp",
    "$RECYCLE.BIN",
    "System Volume Information",
    "target",
    "cargo",
    "rustup",
    "site-packages",
}
MONITOR_EXCLUDED_DIR_SUFFIXES = (".dist-info", ".egg-info")
MONITOR_EXCLUDED_DIRS = EXCLUDED_DIRS | {
    name.casefold() for name in MONITOR_EXTRA_EXCLUDED_DIR_NAMES
}

# Legacy constant kept for CLI/API compatibility; ordinary intake uses zero debounce.
MONITOR_DEBOUNCE_SECONDS = 0.0

# Retry parameters when a file is still being written or temporarily locked.
MONITOR_FILE_STABILITY_WAIT_SECONDS = 0.0
MONITOR_FILE_RETRY_ATTEMPTS = 5
MONITOR_FILE_RETRY_DELAY_SECONDS = 0.5

# Default interval between background metadata reconciliations (24 hours).
RECONCILIATION_INTERVAL_SECONDS = 24 * 60 * 60

# Bounded diagnostic history of terminal operation_journal rows (DONE / ROLLED_BACK).
OPERATION_JOURNAL_HISTORY_LIMIT = 500

# Maximum number of tail vectors buffered per batch during RENAME_FIRST_CHUNK copy.
RENAME_VECTOR_COPY_BATCH_SIZE = 512

# Automatic online LanceDB compaction settings (prevents _versions/ manifest bloat).
LANCE_OPTIMIZE_EVERY_N_WRITES = 50
LANCE_OPTIMIZE_RETENTION_SECONDS = 120


