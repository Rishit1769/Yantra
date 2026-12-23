FORCE-Task: T-F10-sqlite-memory-restore-ledger
FORCE-Domain: retained-memory

# Goal
Reapply current attested exact retained-memory tombstones and scope epoch to a quarantined SQLite restore, without releasing it. Repository /Users/rishitsingh/Coding /Yantra. Check Git and existing recovery paths. Approved §§14.3–14.5, lines 2838–2877 and §§12.7, lines 2559–2569.

# Decisions already made
4a4b697 added exact private hydration; current restore quarantine forbids opening through normal SQLiteStorage. Reuse existing SQLite restore marker/host attestation patterns and exact backup/marker/scope binding. Build a private transaction working only on an actual quarantined copy, taking complete bounded current memory evidence from host. Atomically reapply memory tombstones and epoch, remove revived derived content or mark permanently fenced, preserve stronger existing evidence, refuse incomplete/expired/foreign/contradictory evidence and record replay evidence. Preserve existing P05 effect/artifact proof digests and release requirements; later integration must require the new memory attestation before release. No real user restore here.

# Code map
src/yantra/storage/{sqlite_restore_quarantine.py,sqlite_restore_retained_evidence.py,sqlite_restore_release.py,sqlite_memory.py}; existing restore tests and approved memory schema. Use scoped private module where practical.

# Scope
Private SQLite memory restore reconciliation source and focused tests/docs. Do not edit sqlite_history module or context lane, prior migration SQL, deployment scripts, PG, credentials, staging, commits or push.

# Red first
Restored old matching memory cannot reappear after attested current tombstone. Missing/stale/foreign/overbound evidence leaves quarantined rows intact. Verify exact replay and rollback on failure, no other scope modifications, and actual quarantine marker remains active.

# Checks
Run focused SQLite restore and memory tests, Ruff lint/format and Pyright, report counts.

# Parity
No automatic restore release, read capability or default loop changes.

# Reply
Changed paths, tests, limitations and concise LANE NOTES. Do not stage.
