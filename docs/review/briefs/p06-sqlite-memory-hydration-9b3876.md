FORCE-Task: T-F10-sqlite-memory-hydration
FORCE-Domain: retained-memory

# Goal
Implement private SQLite exact-candidate protected hydration with current scope, purpose and lineage authority. Repository /Users/rishitsingh/Coding /Yantra. Check Git and relevant sources first. Approved §§14.2–14.5, lines 2815–2877 and §§7.1–7.4, lines 1678–1740.

# Decisions already made
5273cb9 selects private candidates and b091f52 invalidates exact records atomically. Use the existing reader pool and principal-bound adapter. Bind candidate to current exact record metadata digest, epoch and content digest. Require host-installed independent authorization for exact scope/context/purpose/destination and lineage before reading content, then recheck authority, tombstone, live clock and exact evidence before returning a bounded snippet. Reuse applicable memory record/decision types and content integrity helpers without bypassing checked reads. No content disclosure on missing, stale, foreign, corrupt or revoked evidence. Preserve restore quarantine, no public keyword capability yet.

# Code map
src/yantra/storage/{sqlite.py,sqlite_memory.py,sqlite_memory_schema.py}, src/yantra/memory/{contracts.py,admission.py,retrieval.py}, existing private memory candidate/writer/invalidation tests. Context indexed history worker only touches a new sqlite_history module and context docs.

# Scope
Private SQLite hydration module or scoped writer/reader additions and focused tests/docs/architecture/memory-engine.md. No migrations, unrelated sqlite history, context/skills/PG, credentials, staging, commit, push or deployment.

# Red first
Test same ID foreign or mutated digest, denied/absent/revoked purpose, invalidated record during hydration, byte/digest mismatch and truncation. Prove minimal context-only snippets and no raw authority logs.

# Checks
Run targeted SQLite memory suites, Ruff lint/format and Pyright. Report exact outcomes.

# Parity
No default memory enablement or restore release. Existing storage callers retain behavior without the explicit host hydration seam.

# Reply
Changed paths, actual checks, limitations and LANE NOTES. Do not stage.
