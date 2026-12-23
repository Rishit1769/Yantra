FORCE-Task: T-F10-sqlite-memory-query-work-bound
FORCE-Domain: retained-memory

# Goal
Correct the scoped SQLite keyword migration draft in /Users/rishitsingh/Coding /Yantra. Check Git and relevant files. Approved 2838–2844 and 2559–2569. Preserve existing worker tests, v1–v5 checksums and scoped backup version-map addition.

# Findings and required changes
1. Per-term index seeks and the final metadata join currently run on the same reader connection but separate autocommit snapshots. Wrap the bounded seek/merge and metadata read in one short deferred SQLite transaction, reusing the existing _read_transaction seam with a local import if needed. Keep any external/host callback before the read transaction, preserve early typed results and scope. Add a regression that observes a writer commit between term selection and final join, and proves one consistent snapshot using disposable SQLite.
2. A damaged or wrong pre-existing index under memory_keyword_term_lookup can defeat the promised seek bound. Check exact table/index columns and ordering for v6 using the established validation path before doing candidate work. Fail closed on wrong/missing index; do not modify a suspicious existing index. Migration 6 is not committed yet, so safe creation of its intended index and v6-only fixture checksum can change if needed. Keep frozen v1–v5 unchanged. Add regression with same-name wrong index. Use existing progress/EXPLAIN tests for bounded result and scan work.

# Scope and checks
Prior modified SQLite storage, backup, schema/query sources, migration/query tests and already scoped docs. No edits to unrelated compiler/definition/PG workers or release authority. Run focused tests on these protections and affected migrations, lint/format and scoped Pyright. Include LANE NOTES. No staging or commits.
