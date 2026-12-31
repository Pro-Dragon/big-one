# Incident Postmortem — Checkout Latency & Error ERR-5032
Impact: Between 18:10 and 18:42 UTC, checkout requests returned HTTP 503 with error code ERR-5032 for 14 percent of users.
Root cause: A deployment introduced an unindexed SQL query inside a retry loop, exhausting the database connection pool within 6 minutes. Connections waited indefinitely with no statement timeout.
Resolution: Executed immediate rollback of release v4.18, restarted exhausted workers, added a 3-second SQL statement timeout, and verified the fix with load testing against a staging database.
