FORCE-Task: T-F08-live-transition-parity
FORCE-Domain: postgres-persistence

# Goal
Exercise the shared transition/checkpoint contract across memory, SQLite, and Prisma through Python HTTPS. Repository /Users/rishitsingh/Coding /Yantra, HEAD b8def92 or newer. Check current Git status and relevant files before editing.

# Decisions already made
Approved spec 2528–2541, 2565–2571, 2619–2625. Existing Python PostgresTransitionPort is an optional persistence port. Build a shared contract test for the overlap (exact transition replay, changed canonical request conflict, stale version and foreign scope, exact checkpoint read) on all three actual adapters. Opt-in live PG through a disposable local fixture with explicit URL; skip only live arm when absent, required mode must fail rather than skip. Reuse package TLS and authorized workload identity setup, no third-party provider/Docker/network, do not alter existing service behavior. Do not imply full Storage parity.

# Code map
src/yantra/storage/{transitions,sqlite,memory,postgres_transitions,postgres_client}.py; infra/persistence-service/src/{index,https-server,prisma-store}.ts; infra/persistence-service/tests/prisma-live.test.mjs.

# Scope
Only new tests under tests/unit and test-only fixture placement under infra/persistence-service/tests if needed, and a new docs/database/postgres-transition-parity.md. Leave worker drafts outside scope untouched. No commits, push, or production deployment.

# Checks
Run local fixture arms, Ruff and strict Pyright. Run full PG on supplied disposable URL if available, otherwise report skip and exact reproducible setup so orchestrator can verify live. Add explicit fail-on-missing-fixture required mode. Report LANE NOTES.
