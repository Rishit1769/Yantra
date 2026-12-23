FORCE-Task: T-F10-postgres-derived-cleanup
FORCE-Domain: postgres-persistence

# Goal
In /Users/rishitsingh/Coding /Yantra add one private bounded PostgreSQL cleanup transaction for lexical/derived rows of one exact already-revoked memory record. Approved §§14.3–14.5 lines 2838–2877. Check current Git and scope before editing. The existing record revocation transaction marks tombstone and advances owner/tenant epoch but does not erase derived rows.

# Design
Reuse existing Prisma serializable transaction, lock order and workload scope. Require authenticated owner/tenant with memory write authority, exact current permanent record tombstone and host-authorized cleanup of the exact record and revocation evidence. Under lock and live authority delete only this record's derived lexical index row and any directly linked derivative row whose safe removal follows from schema (read current relations). Independently verify postcondition and return bounded idempotent deletion evidence without revealing content/ref, source text, or credentials. Preserve the tombstone, epoch, original source/audit, and protected payload policy. No broad workspace cleanup, default actor, scheduling, real data, physical disk erasure claim or external storage mutation. Closing stale/new publication for removed records must still rely on existing tombstone/epoch; include race test if existing fixture supports it.

# Scope
Private PG memory cleanup module, focused test and a new scoped docs/database/postgres-memory-cleanup.md (other lanes edit shared memory-storage docs). Existing helpers can be reused with small exports only where needed. No Prisma migration, broad API export/route, other lanes, stage, commit, or deployment. Verify deny-before-delete, exact replay and preservation of foreign/other records and tombstones. Run typecheck/build and component tests. Orchestrator will run disposable live suite. Include LANE NOTES.
