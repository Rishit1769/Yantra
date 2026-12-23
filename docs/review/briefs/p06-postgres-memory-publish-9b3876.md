FORCE-Task: T-F10-postgres-memory-publish
FORCE-Domain: postgres-persistence

# Goal
Implement a private PostgreSQL writer for publishing an already-protected admitted memory record and bounded derived full-text terms at its exact current epoch. Repository /Users/rishitsingh/Coding /Yantra. Inspect Git and relevant files first. Approved §§12.7 and 14.1–14.5, lines 2559–2569 and 2780–2877.

# Decisions already made
Verified 50963b1 schema, f432327 private candidates and 17a6ebb protected hydration. Use the Prisma service transaction conventions and exact owner/tenant/identity bound to an explicit host authorizer. Require independent retention and exact lexical projection evidence (protected payload reference remains opaque); caller input cannot install trust, announce consent alone or self-approve terms. Lock exact scope epoch and sample DB clock/current authority before applying the record and evidence together. Fail closed on stale epoch, expiry, revoked identifiers, scope and conflicting replay. Bound derivation and preserve sensitive terms in the protected index. No public route/capability, hydration storage or restore changes in this unit.

# Code map
src/memory-candidate-query.ts, src/memory-hydration.ts, prisma migration 20261202060000_memory_protected_index, src/prisma-store.ts serializable transaction conventions. Prefer small private source and no existing migration edits.

# Scope
Private TS writer and tests, new focused PostgreSQL doc. No Python/storage, default route, schema rewrite, external credentials, staging, commits, pushes or deployment.

# Red first
Prove cross-owner/tenant and forged evidence refusal, exact bound/expiry/tombstone, atomic rollback and bounded concurrent idempotency/replay. Verify candidates become available through the existing private query only after exact committed publication.

# Checks
Run npm run check plus bash scripts/verify-postgres-fixture.sh. Report exact counts.

# Parity
Retain default private posture and all existing database migrations.

# Reply
Changed files, exact checks and concise LANE NOTES. Do not stage.
