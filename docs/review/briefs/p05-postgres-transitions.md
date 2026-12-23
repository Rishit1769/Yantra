FORCE-Task: T-F08-postgres-transitions
FORCE-Domain: postgres-persistence

# Goal
Add authenticated PostgreSQL run creation/state read and atomic run transition endpoints. Repository: /Users/rishitsingh/Coding /Yantra. Inspect current Git and relevant files. Do not commit, push or deploy.

## Decisions already made
31c934b and a58bf14 provide scoped handlers, Prisma store and optional bounded TLS. Approved dream_build.md lines 2478–2489 and 2525–2570 define run creation, read, expected version + ordered event + optional checkpoint + exact idempotent replay. Keep existing route contracts. Use typed Prisma transaction, exact authenticated owner/tenant, state/version CAS and one ordered event; add the smallest additive migration for receipt storage if necessary and preserve original migration bytes/checksum. Match existing Python RunState edges and transition invariants. Bounds and schema negotiation remain enforced. A foreign target must look absent. Do not add a direct SQL/bypass or enable effects. Execution outcomes, memory, effect journal and lease operations follow separately.

## Scope and checks
Allowed infra/persistence-service/src, prisma/schema.prisma and new migration directory, narrowly related invariant scripts, Node tests, docs/database and docs/specifications/persistence-contract.md. Inspect how the existing migration invariant test handles multiple migrations. Extend opt-in live PostgreSQL test using disposable fixture for stale and competing CAS, idempotent replay, mismatched key, rollback of event/checkpoint/state, and owner denial. Run npm run check and npm test. The orchestrator will run the opt-in test on a private fixture. Report exact checks, assumptions, files, and LANE NOTES.
