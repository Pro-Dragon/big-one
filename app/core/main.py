import sqlite3

from profiler import Profiler

profiler = Profiler()

profiler.checkpoint("Program Start")

from app.config import (
    DEFAULT_QUERY,
    DEFAULT_SEARCH_LIMIT,
    SEARCH_DB_PATH,
)
from app.core.index_builder import IndexBuild
from app.core.index_manager import IndexManager
from app.core.search_engine import SearchEngine
from app.monitoring.process_lock import ProcessOwnershipLock
from app.search_methods.keyword_search import Bm25Search
from app.search_methods.semantic_search import SemanticSearch
from open_files import open_in_explorer

USER_QUERY = DEFAULT_QUERY
LIMIT = DEFAULT_SEARCH_LIMIT
profiler.checkpoint("After imports")


def validate_existence(index_build: IndexBuild, semantic: SemanticSearch) -> bool:
    connection = index_build.conn
    doc_count = connection.execute(
        "SELECT COUNT(*) FROM doc_info"
    ).fetchone()[0]
    bm25_count = connection.execute(
        "SELECT COUNT(*) FROM bm25_chunk_stats"
    ).fetchone()[0]
    posting_count = connection.execute(
        "SELECT COUNT(*) FROM bm25_postings"
    ).fetchone()[0]
    embedding_count = semantic.count()

    return (
        doc_count > 0
        and bm25_count > 0
        and posting_count > 0
        and embedding_count == bm25_count
    )


def load_all(index_build: IndexBuild, semantic: SemanticSearch):
    # Recover interrupted operation_journal entries and repair partial writes first.
    idx_mgr = IndexManager(index_build.bm25_obj, semantic, conn=index_build.conn)
    idx_mgr.recover_operation_journal()
    idx_mgr.repair_consistency()
    if not validate_existence(index_build, semantic):
        document_count = index_build.conn.execute(
            "SELECT COUNT(*) FROM doc_info"
        ).fetchone()[0]
        if document_count:
            raise RuntimeError(
                "The database contains documents but its search indexes "
                "(BM25 / LanceDB) are incomplete. Rebuild the index before searching."
            )
        print("building....", flush=True)
        index_build.build_files()
    else:
        print("loading....")


def display_results(results):
    for doc in results:
        print(doc["path"], doc["score"])


def user_func():
    with ProcessOwnershipLock(SEARCH_DB_PATH) as lock:
        conn = sqlite3.connect(SEARCH_DB_PATH)
        try:
            bm25 = Bm25Search(conn=conn)
            semantic = SemanticSearch()
            index_build = IndexBuild(bm25, semantic, conn=conn)

            load_all(index_build, semantic)
        finally:
            conn.close()
        lock.release()

    conn_ro = sqlite3.connect(
        f"{SEARCH_DB_PATH.resolve(strict=False).as_uri()}?mode=ro",
        uri=True,
        timeout=30,
    )
    try:
        conn_ro.execute("PRAGMA busy_timeout=5000")
        conn_ro.execute("PRAGMA query_only=ON")
        bm25_ro = Bm25Search(conn=conn_ro, read_only=True)
        semantic_ro = SemanticSearch(read_only=True)
        search_obj = SearchEngine(bm25_ro, semantic_ro, profiler)

        results = search_obj.search(USER_QUERY, LIMIT)
        profiler.checkpoint("After search")
        display_results(results)
        profiler.finish()
        if results:
            if not results[0].get("is_failed"):
                open_in_explorer(results[0]["path"])
        else:
            print("No matching files found.")
    finally:
        conn_ro.close()


if __name__ == "__main__":
    user_func()
