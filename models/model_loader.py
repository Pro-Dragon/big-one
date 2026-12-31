import logging
import os

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

logger = logging.getLogger(__name__)

# Log progress via logging (never stdout) so CLI JSON commands stay parseable.
logger.info("Loading the local sentence-transformer model on CPU...")

from sentence_transformers import SentenceTransformer

from app.config import (
    EMBEDDING_DEVICE,
    EMBEDDING_LOCAL_FILES_ONLY,
    EMBEDDING_MODEL_NAME,
)

try:
    model = SentenceTransformer(
        EMBEDDING_MODEL_NAME,
        local_files_only=EMBEDDING_LOCAL_FILES_ONLY,
        device=EMBEDDING_DEVICE,
    )
except OSError as exc:
    raise RuntimeError(
        f"The {EMBEDDING_MODEL_NAME} model is not cached locally. "
        "Run the one-time model download described in README.md, "
        "then start the app again."
    ) from exc

logger.info("Sentence-transformer model loaded.")
