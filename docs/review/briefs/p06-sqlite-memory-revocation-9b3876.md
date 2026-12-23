FORCE-Task: T-F10-sqlite-memory-revocation
FORCE-Domain: retained-memory

# Goal
Implement exact host-authorized SQLite retained-memory invalidation inside the existing writer and lineage scope. Repository /Users/rishitsingh/Coding /Yantra. Inspect current Git and SQLite memory paths. Approved §§14.3–14.5, lines 2838–2877.

# Decisions already made
40b0899 writes separately admitted bytes and 5273cb9 selects private candidate metadata. Reuse SQLite BEGIN IMMEDIATE and host clock, bound current independent deletion authority to principal/exact record/reason/evidence and sample only after lock. Atomically mark a tombstone and bump the current scope/source epoch supported by schema; remove target's derived keyword and embedding references or ensure immediately inaccessible with documented cleanup. Preserve minimal evidence only and refuse reuse of exact record ID. Expose no hydration, external deletion, migrations or capabilities. Leave full lineage traversal/backup restore for their targeted steps.

# Code map
src/yantra/storage/{sqlite_memory.py,sqlite.py,sqlite_memory_schema.py}, current writer tests, memory candidate test and docs/architecture/memory-engine.md. Reuse existing trusted patterns for exact payload binding and fail-closed opaque errors.

# Scope
SQLite memory mutation source/minimal SQLite writer composition, focused tests and memory architecture docs. No persistence schema rewrite, PostgreSQL, context, skills, unrelated cleanup, credentials, staging or remote state.

# Red first
Prove exact current consent and foreign owner/tenant denial; atomic epoch/tombstone and no candidate visibility after commit; retry idempotence, rollback and concurrent duplicate behavior; authorization absence and no resurrection. Fixtures disposable only.

# Checks
Run focused SQLite memory/query/schema and existing storage tests, Ruff lint/format, Pyright. Give exact results.

# Parity
No agent, base SQLite or published capability behavior changes.

# Reply
Changed paths, actual checks and concise LANE NOTES. Do not stage.
