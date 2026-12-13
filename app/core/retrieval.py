import sqlite3

from app.config import SEARCH_DB_PATH, SQLITE_IN_BATCH_SIZE

DEFAULT_SEARCH_DB = SEARCH_DB_PATH
_SQLITE_BATCH = SQLITE_IN_BATCH_SIZE


def retrive_docs(
    chunk_scores: dict[int, float],
    LIMIT: int,
    conn: sqlite3.Connection | None = None,
) -> list[dict]:
    """Resolve top-ranked chunk_ids to deduplicated file metadata records."""
    if LIMIT <= 0 or not chunk_scores:
        return []

    owns_conn = conn is None
    if conn is None:
        conn = sqlite3.connect(DEFAULT_SEARCH_DB)

    try:
        chunk_ids = [int(cid) for cid in chunk_scores.keys()]
        rows_by_chunk: dict[int, tuple] = {}

        for start in range(0, len(chunk_ids), _SQLITE_BATCH):
            batch_ids = chunk_ids[start:start + _SQLITE_BATCH]
            placeholders = ",".join("?" for _ in batch_ids)
            rows = conn.execute(
                f"""
                SELECT
                    bcs.chunk_id,
                    bcs.document_id,
                    di.title,
                    di.path,
                    di.extension,
                    di.size,
                    di.modified_time
                FROM bm25_chunk_stats AS bcs
                JOIN doc_info AS di
                    ON bcs.document_id = di.id
                WHERE bcs.chunk_id IN ({placeholders})
                """,
                batch_ids,
            ).fetchall()

            for row in rows:
                rows_by_chunk[int(row[0])] = row

        results = []
        seen_docs = set()

        for chunk_id, score in chunk_scores.items():
            row = rows_by_chunk.get(int(chunk_id))
            if row is None:
                continue

            document_id = int(row[1])
            if document_id in seen_docs:
                continue
            seen_docs.add(document_id)

            results.append({
                "document_id": document_id,
                "chunk_id": int(chunk_id),
                "score": score,
                "title": row[2],
                "path": row[3],
                "extension": row[4],
                "size": row[5],
                "modified_time": row[6],
            })

            if len(results) >= LIMIT:
                break

        return results
    finally:
        if owns_conn:
            conn.close()


retrieve_docs = retrive_docs
