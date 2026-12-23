FORCE-Task: T-F10-sqlite-memory-candidates
FORCE-Domain: retained-memory

# Goal
Implement private bounded indexed SQLite retained-memory candidate selection, separate from serving and hydration. Repository /Users/rishitsingh/Coding /Yantra. Check Git and relevant files first. Approved §§14.2–14.5, lines 2815–2877.

# Decisions already made
8c9938b supplies schema; 40b0899 supplies exact authorized writer. Use the process's existing SQLite reader engine and principal-bound view, never a second unguarded database connection. Reuse typed MemoryRecord/Query and shared tokenizer. Query candidate IDs and minimal metadata only from indexed terms, current owner/tenant, kind, time, allowed scope, expiry and tombstone state. Keep candidate count and term sampling bounded, rank deterministically and avoid reading snippet payloads here. Respect restore quarantine and leave any capability off until lineage and hydration integration. Require host-trusted time and existing scope authorization, no caller-self-grant.

# Code map
src/yantra/storage/{sqlite.py,sqlite_memory.py,sqlite_memory_schema.py}; src/yantra/memory/{admission.py,retrieval.py,tokenizer.py}, existing scoped reader methods and tests.

# Scope
Private SQLite candidate query, minimal scoped reader wiring if needed and focused tests/docs. No writes, hydration, restore release, runtime, PostgreSQL, migrations, credentials, commits, push, staging or deployment.

# Red first
Test owner+tenant scope, expired/invalidated/tombstoned evidence, token/count and filter caps, deterministic order, plain-index use and proof content table is not read. Test absent live authorization fails closed.

# Checks
Run targeted SQLite memory and existing storage tests, Ruff and Pyright. Report exact commands and counts.

# Parity
No existing local runtime or flag change, preserving task-scoped out-of-band use only.

# Reply
Changed files, checks, limitations and concise LANE NOTES. Do not stage.
