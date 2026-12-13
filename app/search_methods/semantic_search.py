from datetime import timedelta
from pathlib import Path
import lancedb
import numpy as np
import pyarrow as pa

from app.config import (
    EMBEDDING_BATCH_SIZE,
    EMBEDDING_DIM,
    LANCEDB_DIR,
    LANCEDB_METRIC,
    LANCEDB_TABLE_NAME,
)

DEFAULT_LANCEDB_DIR = LANCEDB_DIR
TABLE_NAME = LANCEDB_TABLE_NAME


class SemanticSearch:
    """Chunk-level dense vector indexing and search backed by LanceDB."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        table_name: str = TABLE_NAME,
        embedding_dim: int = EMBEDDING_DIM,
        encoder=None,
    ):
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_LANCEDB_DIR
        self.db_path.mkdir(parents=True, exist_ok=True)
        self.table_name = table_name
        self.embedding_dim = embedding_dim
        self._encoder = encoder
        self._pending: list[tuple[int, int, str]] = []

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

    def _get_encoder(self):
        if self._encoder is None:
            from models.model_loader import model
            self._encoder = model
        return self._encoder

    def count(self) -> int:
        """Return total number of stored chunk vectors."""
        return int(self.table.count_rows())

    def clear(self):
        """Drop and recreate the vector table (used on full index rebuild)."""
        self.db.drop_table(self.table_name, ignore_missing=True)
        self._pending.clear()
        self.table = self._open_or_create_table()

    def optimize(self, cleanup_older_than: timedelta | None = None):
        """Compact small .lance fragments and prune old table versions."""
        if self.count() == 0:
            return None
        return self.table.optimize(cleanup_older_than=cleanup_older_than)

    # ---------------------------------------------------
    # Generating embeddings
    # ---------------------------------------------------

    def generate_embedding(self, text: str | list[str]) -> np.ndarray:
        """Encode one string or a list of strings into float32 embeddings."""
        encoder = self._get_encoder()
        try:
            vectors = encoder.encode(
                text,
                batch_size=EMBEDDING_BATCH_SIZE,
                show_progress_bar=False,
            )
        except TypeError:
            try:
                vectors = encoder.encode(text, show_progress_bar=False)
            except TypeError:
                vectors = encoder.encode(text)
        return np.asarray(vectors, dtype=np.float32)

    # ---------------------------------------------------
    # Adding chunks
    # ---------------------------------------------------

    def add_batch(self, batch: list[tuple[int, int, str]]):
        """Buffer (chunk_id, document_id, text) triples for batched embedding."""
        self._pending.extend(batch)

    def flush_batch(self):
        """Embed all pending chunks and append them to LanceDB."""
        if not self._pending:
            return

        chunk_ids = [int(item[0]) for item in self._pending]
        document_ids = [int(item[1]) for item in self._pending]
        texts = [item[2] for item in self._pending]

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
        self._pending.clear()

    def add_single(self, chunk_id: int, document_id: int, text: str):
        """Embed and store a single chunk immediately."""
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
        self.table.delete(f"chunk_id = {int(chunk_id)}")

    def remove_document(self, document_id: int):
        """Delete all chunk embeddings belonging to a document."""
        self.table.delete(f"document_id = {int(document_id)}")

    def remove_documents(self, document_ids: list[int]):
        """Delete chunk embeddings for multiple documents in one statement."""
        clean_ids = sorted({int(doc_id) for doc_id in document_ids})
        if not clean_ids:
            return
        if len(clean_ids) == 1:
            self.remove_document(clean_ids[0])
            return
        id_list = ", ".join(str(doc_id) for doc_id in clean_ids)
        self.table.delete(f"document_id IN ({id_list})")

    def document_chunk_counts(self) -> dict[int, int]:
        """Return ``{document_id: vector_count}`` currently stored in LanceDB."""
        total = self.count()
        if total == 0:
            return {}
        arrow_tbl = (
            self.table.search()
            .select(["document_id"])
            .limit(total)
            .to_arrow()
        )
        counts: dict[int, int] = {}
        for doc_id in arrow_tbl.column("document_id").to_pylist():
            key = int(doc_id)
            counts[key] = counts.get(key, 0) + 1
        return counts

    # ---------------------------------------------------
    # Search
    # ---------------------------------------------------

    def semantic_search(self, query: str, limit: int) -> list[tuple[int, float]]:
        """Return top-limit (chunk_id, cosine_similarity) pairs for a query."""
        if limit <= 0 or self.count() == 0:
            return []

        query_vector = self.generate_embedding(query).reshape(-1).tolist()
        rows = (
            self.table.search(query_vector)
            .metric(LANCEDB_METRIC)
            .select(["chunk_id", "_distance"])
            .limit(limit)
            .to_list()
        )

        # LanceDB cosine distance = 1 - cosine_similarity
        return [
            (int(row["chunk_id"]), 1.0 - float(row["_distance"]))
            for row in rows
        ]
