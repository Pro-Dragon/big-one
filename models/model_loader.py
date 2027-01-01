import logging
import os

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("TQDM_DISABLE", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

logger = logging.getLogger(__name__)

# Log progress via logging (never stdout) so CLI JSON commands stay parseable.
logger.info("Loading the local sentence-transformer model on CPU (importing AI runtime)...")

from sentence_transformers import SentenceTransformer

from app.config import (
    BUNDLED_MODEL_DIR,
    EMBEDDING_DEVICE,
    EMBEDDING_LOCAL_FILES_ONLY,
    EMBEDDING_MODEL_NAME,
)

logger.info("AI runtime imported; loading model weights...")

# Prefer the bundled offline model directory inside packaged builds; otherwise
# fall back to the local Hugging Face cache for development runs.
_model_source = str(BUNDLED_MODEL_DIR) if BUNDLED_MODEL_DIR.is_dir() else EMBEDDING_MODEL_NAME

try:
    model = SentenceTransformer(
        _model_source,
        local_files_only=EMBEDDING_LOCAL_FILES_ONLY,
        device=EMBEDDING_DEVICE,
    )
except OSError as exc:
    raise RuntimeError(
        f"The {EMBEDDING_MODEL_NAME} model is not cached locally (checked {_model_source}). "
        "Run the one-time model download described in README.md, "
        "then start the app again."
    ) from exc

logger.info("Sentence-transformer model loaded.")
