FORCE-Task: T-F10-sqlite-memory-schema
FORCE-Domain: retained-memory

# Goal
Add SQLite storage schema and migration for retained memory metadata/content, bounded keyword index and deletion evidence. Repository: /Users/rishitsingh/Coding /Yantra. Check current Git and relevant migration files first. Approved spec §§14.2–14.5, lines 2815–2877.

# Decisions already made
9513c09 is the ephemeral port; the approved durable default requires SQLite FTS5 or bounded indexed keyword search. Build only schema and migration in this slice. No public serving, runtime wiring or restore release until the separately verified authorization, rehydration, lineage and restore paths exist.

# Code map
Read the SQLite migration and writer conventions in src/yantra/storage/sqlite.py and storage tests, plus src/yantra/memory/contracts.py or the actual typed record module. Reuse existing migration machinery and quarantine assumptions.

# Scope
SQLite migration paths, schema tests, and a short docs/database note. Do not modify the approved spec, other adapters, shared memory exports, skills or context. No credentials, pushes, commits or deploys. Preserve unrelated diffs.

# Red first
Cover upgrade from the previous schema and creation from blank, owner/tenant scoped index membership and intended transactional tombstone/epoch storage. Verify migrations are reversible in the sense of failed migration atomicity. Exercise SQLite build portability for the chosen index baseline.

# Checks
Run repository-appropriate targeted SQLite storage and schema pytest files, Ruff lint and format, Pyright on touched sources. Give exact commands and results.

# Parity
Normal local execution and previously created SQLite databases remain usable. Search requires current authorization when later wired; source text is not emitted in logs. Do not advertise a persistence capability in this slice.

# Reply
List changed files, tests, exposed limitations and concise LANE NOTES. Do not stage or commit.
