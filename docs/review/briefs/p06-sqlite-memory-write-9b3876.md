FORCE-Task: T-F10-sqlite-memory-write
FORCE-Domain: retained-memory

# Goal
Implement the host-owned durable SQLite memory write transaction only. Repository /Users/rishitsingh/Coding /Yantra. Check Git and relevant files first. Approved §§14.1–14.5, lines 2780–2877.

# Decisions already made
8c9938b adds SQLite migration 5. Reuse admit_memory_write, canonical record identity and the principal-bound SQLite writer. Host installs current policy and retention authorization at composition; the write caller cannot install its own or self-assert consent. Require exact admitted record and bounded payload binding, use capped keyword tokenization, persist metadata/content/index atomically, keep same input retry deterministic, and refuse reusing tombstoned IDs or committing when authority is denied or stale. Work is explicit opt-in and must not enable outward retrieval against restored evidence yet.

# Code map
src/yantra/storage/{sqlite.py,sqlite_memory_schema.py,sqlite_artifacts.py}, src/yantra/memory/{admission.py,contracts.py,local_store.py}. Reuse suitable shared pure tokenizer if possible without broad refactor. Do not edit frozen migration SQL.

# Scope
New private SQLite memory adapter, minimal writer composition seam, targeted tests and focused SQLite note. No read/hydration, runtime integration, migration rewrite, skills or PostgreSQL changes. No staging, credentials, pushes, commits or deployment.

# Red first
Test exact host authority, wrong owner/tenant, no writes on failure, expiry and consent, bytes/token limits, transactional failure, concurrent duplicate/retry behavior and tombstone rejection. Inspect index/payload only via test fixture.

# Checks
Run focused SQLite memory/migration tests and Ruff lint/format/Pyright. State exact results.

# Parity
Preserve default ephemeral agent loop and existing writer/backpressure. Do not advertise keyword search or new public surface.

# Reply
Changed files, checks, limitations and concise LANE NOTES. Do not stage.
