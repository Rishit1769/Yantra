FORCE-Task: T-F10-sqlite-protected-keyword-serving
FORCE-Domain: retained-memory

# Goal
In /Users/rishitsingh/Coding /Yantra, compose the existing private SQLite keyword candidate reader (`SQLiteMemoryCandidateReader.select`, src/yantra/storage/sqlite_memory.py:1343) and exact hydrator (`SQLiteMemoryHydrator.hydrate`, :1854) into the existing memory retrieval pipeline `retrieve_memory` (src/yantra/memory/retrieval.py:349) via its `MemoryCandidatePort`/`MemoryHydrationPort`/`HydrationAuthority` protocols, so local SQLite durable memory can serve authorized context. Spec: dream_build.md §14.2-14.5 (lines 2818-2900). Pattern to mirror: src/yantra/memory/local_store.py, which already implements those ports for the in-memory store. Run `git status --short` and `git log -3 --oneline` first; commit 1fd1a0a added migration 6 and bounded per-term work.

# Decisions already made
- New module src/yantra/storage/sqlite_memory_serving.py with a thin port adapter; no change to the SQL, migrations, or candidate/hydration semantics. Every candidate and hydration keeps current owner/tenant, policy ref/version, epoch, expiry, consent, tombstone checks as implemented today.
- Restore fencing: serving must refuse (return no memories, generic error) while the database is under an unreleased restore quarantine. Reuse the existing quarantine/release state check from src/yantra/storage/sqlite_restore_quarantine.py / sqlite_restore_release.py; do not invent a new marker. Check it at serve time, not just at construction.
- Opt-in only: expose through `SQLiteStorage` (e.g. `storage.memory_serving` or a factory) only when the host bound the same memory authorities it already binds for writes. `PersistenceCapabilities.keyword_search` may become True for SQLite ONLY when that serving surface is configured; otherwise stays False. Keep PostgreSQL unchanged.
- Hydrated text is lower-trust retrieved data with provenance; never instructions.

# Scope
May edit: new src/yantra/storage/sqlite_memory_serving.py, src/yantra/storage/sqlite.py (wiring/capability only), src/yantra/storage/__init__.py exports, new tests/unit/test_v1_sqlite_memory_serving.py, docs/database/memory-storage.md and docs/architecture/memory-engine.md. Off-limits: src/yantra/skills/*, src/yantra/context/* (another worker), migrations/schema files, infra/, dream_build.md. Do not stage or commit.

# Red first
End-to-end test: write two records via `storage.memory.write`, serve a keyword query through `retrieve_memory` with the SQLite adapter and get only the in-scope, unexpired, current-policy record; tombstoned/expired/foreign-tenant/stale-policy records never surface; an unreleased restore quarantine yields nothing; capability is False without serving configured.

# Checks
uv run pytest -q tests/unit -k "sqlite or memory" ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files changed with line anchors, test counts, then LANE NOTES:.
