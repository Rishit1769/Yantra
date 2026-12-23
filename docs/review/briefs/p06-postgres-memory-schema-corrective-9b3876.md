FORCE-Task: T-F10-postgres-memory-schema
FORCE-Domain: postgres-persistence

# Goal
Close the remaining independent review findings on the uncommitted PostgreSQL memory migration. Repository /Users/rishitsingh/Coding /Yantra. Check current Git and existing seven draft files first. Approved 2527–2569 and 2815–2877, especially §14.3 PostgreSQL full-text retrieval.

# Decisions already made
Keep the additive schema and protected HTTP seam unchanged. Use an actual PostgreSQL bounded full-text indexed access path, with an explicit text search configuration and documented future query shape. The draft has a GIN array index but no full-text access path and no database CHECK enforcing claimed bounds or nonnegative epochs. Protect bounded derivations at insertion, including byte/token count and consistency. Prevent index/retention evidence from binding a foreign memory record at the database layer using a scoped exact tuple constraint where compatible. Keep revocation evidence independent of the deleted payload and preserve legacy records and unchanged prior migrations. Explicitly distinguish normalized lexemes as sensitive derived data in docs.

# Code map
Existing draft migration 20261202060000_memory_protected_index, Prisma schema, migration reproducibility checks, live schema tests and docs/database notes. Preserve Prisma conventions for custom SQL invariants and document any introspection behavior.

# Scope
Only previous seven PostgreSQL draft files. No HTTP changes, runtime changes, staging, commits, credentials, deployment or network calls other than fixture dependency setup.

# Red first
Show malformed corpus bounds, negative epochs, and exact cross-tenant evidence binding are rejected. Show live full-text predicate and index shape. Run migration drift/replay checks. Keep fixture database disposable.

# Checks
npm run check; bash scripts/verify-postgres-fixture.sh from repository root. Report exact pass/fail counts.

# Parity
Absent protected host search keeps route fail closed and capability disabled. Preserve restore/revocation invariants for later composition.

# Reply
Report exact changed files, checks and LANE NOTES. Return after independent worker checks.
