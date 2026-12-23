FORCE-Task: T-F10-postgres-memory-hydration
FORCE-Domain: postgres-persistence

# Goal
Compose exact candidate evidence with a private protected hydration adapter under current owner, tenant, purpose, retention and revocation authority. Repository /Users/rishitsingh/Coding /Yantra. Inspect current Git and relevant files first. Approved §§12.6–12.7 and 14.2–14.5, lines 2527–2569 and 2815–2877.

# Decisions already made
f432327 selects minimal live scoped SQL candidates; 50963b1 adds index and exact evidence. Add the adapter internals and exact recheck path. Bind an explicitly host-owned protected content resolver with current provenance/purpose/destination authorization; caller request can't grant itself read. Verify exact candidate identity and evidence before/after bounded hydration, deny stale/deleted and foreign outputs, and never return terms/locator/raw errors. Use the existing MemorySearchStore shape where appropriate. Leave HTTP/default store capability behavior as is until separately verified write, restore and enablement wiring.

# Code map
src/memory-candidate-query.ts, src/store.ts, src/http.ts and src/contracts.ts. Reuse typed scopes, query bounds and protected content references. Query and hydration are siblings with separate authority bounds.

# Scope
Private TS source and tests, and new focused PostgreSQL docs. No external network proxy, capabilities/OpenAPI/HTTP change, migrations, Python, shared memory-storage.md, credentials, commits or staging.

# Red first
Test forged evidence, foreign tenant, purpose/destination denial, unavailable resolver, changed digest/epoch or tombstone during hydration, complete no-leak behavior and snippet character/token bounds.

# Checks
npm run check and bash scripts/verify-postgres-fixture.sh with exact counts.

# Parity
Protected retrieval still fails closed in default service until explicit deployment composition.

# Reply
Changed files, checks, limitations and concise LANE NOTES. Do not stage.
