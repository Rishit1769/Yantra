FORCE-Task: T-F10-sqlite-memory-write
FORCE-Domain: retained-memory

# Goal
Correct the remaining exact-payload and lock timing gaps in the six-file SQLite write draft. Repository /Users/rishitsingh/Coding /Yantra. Inspect Git and relevant draft files first. Approved §§14.1–14.5, lines 2780–2877.

# Decisions already made
Keep opaque PayloadRef size distinct from the retained snippet. Admission currently approves metadata via RetentionAuthority but the separately supplied raw text can be swapped before the first write with its own digest. Require an independent host authorization of exact record digest plus actual normalized snippet SHA-256 and byte length at the same trusted boundary. Do not use optional source lineage digest as an exact snippet digest. Require trusted clock and authority after obtaining BEGIN IMMEDIATE so waiting on another database writer cannot use stale authority/time. Host callback should be bounded local and never issue SQLite queries through the writer itself. Retain recent fixes and single-writer/backpressure semantics.

# Code map
Existing src/yantra/storage/sqlite_memory.py draft MemoryWriteAuthority/Source, writer and transaction methods, existing tests/writer fixture. No change to base pure retention contract needed if SQLite owns the additional payload authorization port.

# Scope
Current six draft files only. No other task, spec, migration rewrite, credentials, commits, pushes, deployment or staging.

# Red first
Show same authorized record plus substituted equal-size snippet fails on first insertion. Prove admission checks are actually run with transaction held (SQLite in_transaction test seam or concurrent writer fixture) and fail closed when payload authorization is missing or raises. Preserve safe retries and rollback.

# Checks
Run SQLite memory and focused storage tests, Ruff lint/format and Pyright with counts.

# Parity
Preserve no-host/default behavior and opaque source refs. No search surface.

# Reply
Changed files, exact verification and concise LANE NOTES. Do not stage.
