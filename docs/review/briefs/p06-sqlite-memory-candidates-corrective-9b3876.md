FORCE-Task: T-F10-sqlite-memory-candidates
FORCE-Domain: retained-memory

# Goal
Close stale policy and bounded search gaps in the current uncommitted SQLite candidate reader. Repository /Users/rishitsingh/Coding /Yantra. Check Git and exact draft files. Approved §§14.2–14.5, lines 2815–2877.

# Decisions already made
Preserve exact owner/tenant and private result. Current SQL samples live policy to admit queries but does not compare stored provider-policy and retention policy/version with the trusted principal/sample. Add row-level current match so stale retained data never appears even for unscoped keyword queries. Output LIMIT after global grouping can still rank an unbounded matching corpus; bound the indexed term candidate sampling before ranking with deterministic selection and document the cap/underfill semantics. Use the existing portable index and no new schema. Explicitly distinguish the candidate working bound from result cap. No hydration and no capability change.

# Code map
src/yantra/storage/sqlite_memory.py query builder/reader, tests/unit/test_v1_sqlite_memory_candidates.py, docs/architecture/memory-engine.md. Scope existing four draft files, avoid writer changes.

# Red first
Prove a stored vN record vanishes after query-authority version N+1 even without extra scope refs. Prove deterministic pre-ranking term sampling is bounded on oversized corpus and plan uses the scoped index. Keep untrusted inputs bound and prior snapshot/rollback tests intact.

# Checks
Run focused candidate+writer suites, Ruff lint/format and Pyright. Report exact outcomes.

# Parity
No changes to base runtime, schema, public capabilities or authorized content reads. No push, commit, credentials, staging or deployment.

# Reply
Changed files, exact checks and concise LANE NOTES. Do not stage.
