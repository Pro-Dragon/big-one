from profiler import Profiler

profiler = Profiler()

print(
    "Loading the local sentence-transformer model on CPU...",
    flush=True,
)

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

print("Sentence-transformer model loaded.", flush=True)
profiler.checkpoint("After model")
