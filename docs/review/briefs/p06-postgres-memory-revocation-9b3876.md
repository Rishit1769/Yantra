FORCE-Task: T-F10-postgres-memory-revocation
FORCE-Domain: postgres-persistence

# Goal
Add private host-authorized PostgreSQL retained-memory revocation, atomically fencing retrieval and publication. Repository /Users/rishitsingh/Coding /Yantra. Check Git and exact source first. Approved §§12.7 and 14.3–14.5, lines 2559–2569 and 2838–2877.

# Decisions already made
93141ef writes exact authorized retained evidence under epoch lock; 17a6ebb rechecks protected hydration. Reuse same lock/clock transaction with current independent deletion authority, exact principal, target, expected epoch and idempotency/canonical evidence as supported by current schema. Atomically append permanent record tombstone and increment appropriate existing scope epoch; remove its derived lexical/evidence rows and preserve minimal evidence. Scope revocation must stay scope-bound. Stale writes and hydration fail closed. Do not remove protected external payload or mutate unrelated records; physical cleanup, restore and correction/reprojection remain separate. Document any temporary unavailability of older epoch content.

# Code map
memory-writer.ts, memory-candidate-query.ts, memory-hydration.ts and migration 20261202060000_memory_protected_index. Preserve current Prisma transaction conventions.

# Scope
Private TS revocation source and focused tests/docs plus only narrowly necessary exact record tombstone predicates in candidate/hydration. No route/capability/migration rewrite, Python, credentials, staging, commits, pushes or deploys.

# Red first
Test immediate invalidation, no record-ID resurrection even after epoch advance, cross-scope/scoped authorization, stale epoch, atomic rollback, concurrent replay and racing publication/hydration. Prove unrelated principal data remains available.

# Checks
Run npm run check and bash scripts/verify-postgres-fixture.sh. Give actual results.

# Parity
Default service feature flag remains false until restore and public composition are independently complete.

# Reply
Changed paths, actual checks and concise LANE NOTES. Do not stage.
