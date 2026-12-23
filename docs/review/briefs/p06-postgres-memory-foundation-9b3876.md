FORCE-Task: T-F10-postgres-memory-schema
FORCE-Domain: postgres-persistence

# Goal
Add durable PostgreSQL schema foundations for protected keyword memory without exposing new HTTP behavior. Repository: /Users/rishitsingh/Coding /Yantra. Check current Git and migrations first. Approved §§12.6–12.7 and 14.2–14.5, lines 2527–2569 and 2815–2877.

# Decisions already made
The existing protected MemorySearchStore port intentionally fails closed if no host owns current content. MemoryRecord stores only protected locator and minimal metadata. Preserve this architecture. Add schema foundations for scoped protected lexical index and authoritative expiry, revocation and epoch evidence, with no external embedding, new public privilege or plaintext in the existing metadata. Existing records with absent evidence must remain unavailable. If an existing protected corpus architecture constrains implementation, preserve it and document the boundary. No route or capability changes in this slice.

# Code map
infra/persistence-service/prisma/schema.prisma, migrations and schema/migration check scripts. Existing deployment privilege and backup conventions in docs/database. Future query composition is the separate existing plan task T-F10-postgres-protected-memory-retrieval.

# Scope
Prisma schema/migration, relevant schema/migration tests and an exact docs/database note. Leave Python storage, skills and context alone. No pushes, deployment, credentials or commits.

# Red first
Cover fresh and existing schema migration, owner/tenant constraints and safe defaults for legacy memory and restore evidence. The index must support scoped bounded keyword access in the later adapter. Test index and constraints using repository disposable PostgreSQL where available.

# Checks
Run documented TypeScript schema/check/lint/build gates relevant to this slice and scripts/verify-postgres-fixture.sh if available. State exact pass/skip counts.

# Parity
Preserve SQLite and base PostgreSQL availability, plus existing memory endpoint failure behavior.

# Reply
Exact changed files, tests and concise LANE NOTES. Do not stage.
