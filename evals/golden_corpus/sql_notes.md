# SQLite Performance and Internals Notes
Enable WAL mode (`PRAGMA journal_mode=WAL`) so concurrent readers do not block a single writer. Always configure `PRAGMA busy_timeout=5000` to survive transient write lock contention.
Use `PRIMARY KEY (term, chunk_id) WITHOUT ROWID` for narrow clustered lookup tables to cut storage size and avoid an extra hidden rowid B-tree. Add a secondary index on `chunk_id` when deleting rows by document to prevent full table scans.
Run `EXPLAIN QUERY PLAN` before adding indexes. Execute `VACUUM` offline after large deletions to reclaim unused database pages and compact free lists on disk.
