from datetime import timedelta
from pathlib import Path
import threading
import lancedb
import numpy as np
import pyarrow as pa

from app.config import (
    EMBEDDING_BATCH_SIZE,
    EMBEDDING_DIM,
    LANCEDB_DIR,
    LANCEDB_METRIC,
    LANCEDB_TABLE_NAME,
    RENAME_VECTOR_COPY_BATCH_SIZE,
)

DEFAULT_LANCEDB_DIR = LANCEDB_DIR
TABLE_NAME = LANCEDB_TABLE_NAME
_LANCE_FILTER_BATCH = 400


class SemanticSearch:
    """Chunk-level dense vector indexing and search backed by LanceDB."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        table_name: str = TABLE_NAME,
        embedding_dim: int = EMBEDDING_DIM,
        encoder=None,
        *,
        read_only: bool = False,
    ):
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_LANCEDB_DIR
        self._read_only = bool(read_only)
        self.table_name = table_name
        self.embedding_dim = embedding_dim
        self._encoder = encoder
        self._encode_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._model_loading = False
        self._model_loaded = encoder is not None
        self._pending: list[tuple[int, int, str]] = []

        if self._read_only:
            if not self.db_path.exists():
                self.db = None
                self.table = None
                return
            self.db = lancedb.connect(str(self.db_path))
            if self.table_name in list(self.db.list_tables()):
                self.table = self.db.open_table(self.table_name)
            else:
                self.table = None
            return

        self.db_path.mkdir(parents=True, exist_ok=True)
        self.db = lancedb.connect(str(self.db_path))
        self.table = self._open_or_create_table()

    def _schema(self) -> pa.Schema:
        return pa.schema([
            pa.field("vector", pa.list_(pa.float32(), self.embedding_dim)),
            pa.field("chunk_id", pa.int64()),
            pa.field("document_id", pa.int64()),
        ])

    def _open_or_create_table(self):
        return self.db.create_table(
            self.table_name,
            schema=self._schema(),
            exist_ok=True,
        )

    @property
    def is_model_loaded(self) -> bool:
        return bool(self._encoder is not None or self._model_loaded)

    @property
    def is_model_loading(self) -> bool:
        return self._model_loading

    def _get_encoder(self):
        if self._encoder is not None:
            return self._encoder
        with self._encode_lock:
            if self._encoder is not None:
                return self._encoder
            self._model_loading = True
            try:
                from models.model_loader import model
                self._encoder = model
                self._model_loaded = True
                return self._encoder
            finally:
                self._model_loading = False

    def preload(self) -> bool:
        """Eagerly load the single embedding model into RAM (never unloaded)."""
        self._get_encoder()
        return self.is_model_loaded

    def count(self) -> int:
        """Return total number of stored chunk vectors."""
        if self.table is None:
            return 0
        return int(self.table.count_rows())

    def _require_writable(self) -> None:
        if self._read_only:
            raise RuntimeError("SemanticSearch instance was opened read_only=True.")

    def clear(self):
        """Drop and recreate the vector table (used on full index rebuild)."""
        self._require_writable()
        self.db.drop_table(self.table_name, ignore_missing=True)
        with self._pending_lock:
            self._pending.clear()
        self.table = self._open_or_create_table()

    def optimize(self, cleanup_older_than: timedelta | None = None):
        """Compact small .lance fragments and prune old table versions."""
        self._require_writable()
        if self.table is None:
            return None
        return self.table.optimize(cleanup_older_than=cleanup_older_than)

    # ---------------------------------------------------
    # Generating embeddings
    # ---------------------------------------------------

    def _encode_batch_locked(self, encoder, batch):
        with self._encode_lock:
            try:
                vectors = encoder.encode(
                    batch,
                    batch_size=EMBEDDING_BATCH_SIZE,
                    show_progress_bar=False,
                )
            except TypeError:
                try:
                    vectors = encoder.encode(batch, show_progress_bar=False)
                except TypeError:
                    vectors = encoder.encode(batch)
        return np.asarray(vectors, dtype=np.float32)

    def generate_embedding(
        self,
        text: str | list[str],
        *,
        on_progress=None,
    ) -> np.ndarray:
        """Encode one string or a list of strings into float32 embeddings.

        Acquires ``_encode_lock`` per mini-batch (``EMBEDDING_BATCH_SIZE``) so a
        concurrent search query can slip between indexing batches without waiting
        for an entire large document to finish encoding.
        """
        encoder = self._get_encoder()
        if isinstance(text, str) or not isinstance(text, list):
            return self._encode_batch_locked(encoder, text)
        total = len(text)
        if total == 0:
            return np.empty((0, self.embedding_dim), dtype=np.float32)
        if on_progress is not None:
            on_progress(0, total)
        if total <= EMBEDDING_BATCH_SIZE:
            out = self._encode_batch_locked(encoder, text)
            if on_progress is not None:
                on_progress(total, total)
            return out

        step = max(1, int(EMBEDDING_BATCH_SIZE))
        parts: list[np.ndarray] = []
        done = 0
        for start in range(0, total, step):
            sub = text[start : start + step]
            parts.append(np.atleast_2d(self._encode_batch_locked(encoder, sub)))
            done += len(sub)
            if on_progress is not None:
                on_progress(done, total)
        return np.vstack(parts) if parts else np.empty((0, self.embedding_dim), dtype=np.float32)

    # ---------------------------------------------------
    # Adding chunks
    # ---------------------------------------------------

    def add_batch(self, batch: list[tuple[int, int, str]]):
        """Buffer (chunk_id, document_id, text) triples for batched embedding."""
        self._require_writable()
        with self._pending_lock:
            self._pending.extend(batch)

    def flush_batch(self):
        """Embed all pending chunks and append them to LanceDB."""
        self._require_writable()
        with self._pending_lock:
            if not self._pending:
                return
            items = list(self._pending)
            self._pending.clear()

        chunk_ids = [int(item[0]) for item in items]
        document_ids = [int(item[1]) for item in items]
        texts = [item[2] for item in items]

        embeddings = np.atleast_2d(self.generate_embedding(texts))

        records = [
            {
                "vector": vector.tolist(),
                "chunk_id": chunk_id,
                "document_id": document_id,
            }
            for chunk_id, document_id, vector in zip(chunk_ids, document_ids, embeddings)
        ]

        self.table.add(records)

    def add_single(self, chunk_id: int, document_id: int, text: str):
        """Embed and store a single chunk immediately."""
        self._require_writable()
        vector = self.generate_embedding(text).reshape(-1)
        self.table.add([
            {
                "vector": vector.tolist(),
                "chunk_id": int(chunk_id),
                "document_id": int(document_id),
            }
        ])

    def add_embeddings(
        self,
        chunk_ids: list[int],
        document_id: int,
        embeddings: np.ndarray,
    ):
        """Store precomputed float32 chunk embeddings for a single document."""
        self._require_writable()
        if not chunk_ids:
            return
        vectors = np.atleast_2d(np.asarray(embeddings, dtype=np.float32))
        if len(vectors) != len(chunk_ids):
            raise ValueError(
                f"Embedding count ({len(vectors)}) does not match chunk count ({len(chunk_ids)})."
            )
        records = [
            {
                "vector": vector.tolist(),
                "chunk_id": int(chunk_id),
                "document_id": int(document_id),
            }
            for chunk_id, vector in zip(chunk_ids, vectors)
        ]
        self.table.add(records)

    # ---------------------------------------------------
    # Removing chunks / documents
    # ---------------------------------------------------

    def remove_chunk(self, chunk_id: int):
        """Delete the embedding for a single chunk."""
        self._require_writable()
        self.table.delete(f"chunk_id = {int(chunk_id)}")

    def remove_chunks(self, chunk_ids: list[int]):
        """Delete embeddings for multiple chunks safely in batches."""
        self._require_writable()
        clean_ids = sorted({int(chunk_id) for chunk_id in chunk_ids})
        if not clean_ids:
            return
        if len(clean_ids) == 1:
            self.remove_chunk(clean_ids[0])
            return
        for start in range(0, len(clean_ids), _LANCE_FILTER_BATCH):
            batch = clean_ids[start : start + _LANCE_FILTER_BATCH]
            id_list = ", ".join(str(chunk_id) for chunk_id in batch)
            self.table.delete(f"chunk_id IN ({id_list})")

    def remove_chunks_for_document(self, document_id: int, chunk_ids: list[int]):
        """Delete specific chunk IDs scoped to a single ``document_id``."""
        self._require_writable()
        clean_ids = sorted({int(chunk_id) for chunk_id in chunk_ids})
        if not clean_ids:
            return
        doc_id = int(document_id)
        for start in range(0, len(clean_ids), _LANCE_FILTER_BATCH):
            batch = clean_ids[start : start + _LANCE_FILTER_BATCH]
            id_list = ", ".join(str(chunk_id) for chunk_id in batch)
            self.table.delete(f"document_id = {doc_id} AND chunk_id IN ({id_list})")

    def remove_document(self, document_id: int):
        """Delete all chunk embeddings belonging to a document."""
        self._require_writable()
        self.table.delete(f"document_id = {int(document_id)}")

    def remove_documents(self, document_ids: list[int]):
        """Delete chunk embeddings for multiple documents safely in batches."""
        self._require_writable()
        clean_ids = sorted({int(doc_id) for doc_id in document_ids})
        if not clean_ids:
            return
        if len(clean_ids) == 1:
            self.remove_document(clean_ids[0])
            return
        for start in range(0, len(clean_ids), _LANCE_FILTER_BATCH):
            batch = clean_ids[start : start + _LANCE_FILTER_BATCH]
            id_list = ", ".join(str(doc_id) for doc_id in batch)
            self.table.delete(f"document_id IN ({id_list})")

    def max_chunk_id(self) -> int:
        """Return highest ``chunk_id`` present in LanceDB, or ``0`` if empty."""
        if self.table is None:
            return 0
        max_id = 0
        reader = (
            self.table.search()
            .select(["chunk_id"])
            .limit(None)
            .to_batches(batch_size=RENAME_VECTOR_COPY_BATCH_SIZE)
        )
        for batch in reader:
            for cid in batch.column("chunk_id").to_pylist():
                val = int(cid)
                if val > max_id:
                    max_id = val
        return max_id

    def max_document_id(self) -> int:
        """Return highest ``document_id`` present in LanceDB, or ``0`` if empty."""
        if self.table is None:
            return 0
        max_id = 0
        reader = (
            self.table.search()
            .select(["document_id"])
            .limit(None)
            .to_batches(batch_size=RENAME_VECTOR_COPY_BATCH_SIZE)
        )
        for batch in reader:
            for did in batch.column("document_id").to_pylist():
                val = int(did)
                if val > max_id:
                    max_id = val
        return max_id

    def document_chunk_counts(self) -> dict[int, int]:
        """Return ``{document_id: vector_count}`` currently stored in LanceDB."""
        if self.table is None:
            return {}
        counts: dict[int, int] = {}
        reader = (
            self.table.search()
            .select(["document_id"])
            .limit(None)
            .to_batches(batch_size=RENAME_VECTOR_COPY_BATCH_SIZE)
        )
        for batch in reader:
            for doc_id in batch.column("document_id").to_pylist():
                key = int(doc_id)
                counts[key] = counts.get(key, 0) + 1
        return counts

    def document_chunk_ids(self) -> dict[int, set[int]]:
        """Return ``{document_id: {chunk_id, ...}}`` currently stored in LanceDB."""
        if self.table is None:
            return {}
        by_doc: dict[int, set[int]] = {}
        reader = (
            self.table.search()
            .select(["document_id", "chunk_id"])
            .limit(None)
            .to_batches(batch_size=RENAME_VECTOR_COPY_BATCH_SIZE)
        )
        for batch in reader:
            doc_col = batch.column("document_id").to_pylist()
            chunk_col = batch.column("chunk_id").to_pylist()
            for doc_id, chunk_id in zip(doc_col, chunk_col):
                by_doc.setdefault(int(doc_id), set()).add(int(chunk_id))
        return by_doc

    def copy_document_vectors_batched(
        self,
        src_doc_id: int,
        dst_doc_id: int,
        chunk_id_map: dict[int, int],
        *,
        batch_size: int = RENAME_VECTOR_COPY_BATCH_SIZE,
    ) -> int:
        """Stream tail vectors from ``src_doc_id`` into ``dst_doc_id`` in bounded batches.

        Only chunks present in ``chunk_id_map`` are copied, remapped to their new
        unique ``chunk_id`` values. Never loads all tail vectors into RAM at once.
        Returns the number of vectors copied.
        """
        self._require_writable()
        if not chunk_id_map:
            return 0
        src_id = int(src_doc_id)
        dst_id = int(dst_doc_id)
        bsz = max(1, int(batch_size))
        copied = 0
        pending_records: list[dict] = []

        reader = (
            self.table.search()
            .where(f"document_id = {src_id}")
            .select(["vector", "chunk_id"])
            .limit(None)
            .to_batches(batch_size=bsz)
        )
        for batch in reader:
            vec_col = batch.column("vector").to_pylist()
            cid_col = batch.column("chunk_id").to_pylist()
            for vec, raw_cid in zip(vec_col, cid_col):
                new_cid = chunk_id_map.get(int(raw_cid))
                if new_cid is None:
                    continue
                pending_records.append(
                    {
                        "vector": vec,
                        "chunk_id": int(new_cid),
                        "document_id": dst_id,
                    }
                )
                if len(pending_records) >= bsz:
                    self.table.add(pending_records)
                    copied += len(pending_records)
                    pending_records.clear()

        if pending_records:
            self.table.add(pending_records)
            copied += len(pending_records)
            pending_records.clear()

        return copied

    # ---------------------------------------------------
    # Search
    # ---------------------------------------------------

    def semantic_search(
        self,
        query: str,
        limit: int,
        *,
        allowed_doc_ids: list[int] | set[int] | None = None,
    ) -> list[tuple[int, float]]:
        """Return top-limit (chunk_id, cosine_similarity) pairs for a query."""
        if self.table is None or limit <= 0 or self.count() == 0:
            return []

        if allowed_doc_ids is not None:
            unique_ids = sorted({int(doc_id) for doc_id in allowed_doc_ids})
            if not unique_ids:
                return []
        else:
            unique_ids = None

        query_vector = self.generate_embedding(query).reshape(-1).tolist()
        if unique_ids is None:
            rows = (
                self.table.search(query_vector)
                .metric(LANCEDB_METRIC)
                .select(["chunk_id", "_distance"])
                .limit(limit)
                .to_list()
            )
        else:
            candidates: list[dict] = []
            for start in range(0, len(unique_ids), _LANCE_FILTER_BATCH):
                batch = unique_ids[start : start + _LANCE_FILTER_BATCH]
                id_list = ", ".join(str(doc_id) for doc_id in batch)
                batch_rows = (
                    self.table.search(query_vector)
                    .where(f"document_id IN ({id_list})", prefilter=True)
                    .metric(LANCEDB_METRIC)
                    .select(["chunk_id", "_distance"])
                    .limit(limit)
                    .to_list()
                )
                candidates.extend(batch_rows)
            candidates.sort(key=lambda row: float(row["_distance"]))
            rows = candidates[:limit]

        # LanceDB cosine distance = 1 - cosine_similarity
        return [
            (int(row["chunk_id"]), 1.0 - float(row["_distance"]))
            for row in rows
        ]
