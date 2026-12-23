FORCE-Task: T-F10-sqlite-memory-correction
FORCE-Domain: retained-memory
FORCE-Lane-Slot: 2
FORCE-Parallel-Reason: Storage-only correction transaction; disjoint files from the memory turn-supplement adapter in src/yantra/memory.

# Goal
In /Users/rishitsingh/Coding /Yantra add `SQLiteMemoryStore.correct(...)` that atomically supersedes one existing retained record with a corrected new record: tombstones the old record (reason "corrected", epoch increment, snippet/keyword removal exactly as `invalidate` does) and writes the new record (exactly as `write` does) in ONE `BEGIN IMMEDIATE` writer transaction. Spec dream_build.md §14.1 semantic row, §14.4, §14.5 (lines 2790-2870). Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- File: src/yantra/storage/sqlite_memory.py. `write` is at :832 and `invalidate` at :918; refactor their transaction bodies into private helpers that run on an already-open connection, then `correct` calls both inside one transaction. Public behaviour of write/invalidate must remain identical (all existing tests unchanged and passing).
- Authority: both the invalidation authority and the write/retention + payload authority are sampled after BEGIN IMMEDIATE, exactly as today. Any denial, validation failure, tombstoned/foreign/missing old record, same memory_id for old and new, or different owner/tenant => full rollback, nothing changes.
- The new record's provenance must list the old memory_id in `source_refs` or lineage (reuse existing fields; no schema/migration change). Idempotent replay of the identical correction returns the same receipt without a second epoch bump.
- Hydration of the old record must be denied immediately after commit (existing epoch/tombstone checks).

# Scope
May edit: src/yantra/storage/sqlite_memory.py, new tests/unit/test_v1_sqlite_memory_correction.py, docs/database/memory-storage.md (one paragraph). Off-limits: migrations/schema, sqlite.py, sqlite_memory_serving.py, src/yantra/memory/* (another worker), dream_build.md. Do not stage or commit.

# Red first
Test: write A; correct(A -> B); A candidates/hydration return nothing, B is served; epoch +1; injected failure in the write half leaves A intact and epoch unchanged; replay is idempotent; denied authority changes nothing.

# Checks
uv run pytest -q tests/unit -k "sqlite_memory" ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files with anchors, test counts, then LANE NOTES:.
