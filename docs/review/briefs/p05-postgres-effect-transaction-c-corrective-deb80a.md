FORCE-Task: T-F08-postgres-effect-transaction-c
FORCE-Domain: postgres-persistence

# Goal
In /Users/rishitsingh/Coding /Yantra correct the existing uncommitted C draft only. Check Git and exact scoped diffs first. Approved lines 2727–2729.

# Decisions already made
Independent live staged verification saw a concurrent-commit 409 in the normal B redemption fixture after C adds another concurrent suite. Reproduce and diagnose before fixing. Keep contention within scenario tests and preserve real concurrent CAS tests. Also C writes receipt/event but the observation is presently recorded prior to settlement and no distinct observation is persisted by C (SQLite writes effect_journal_observation in C). Persist a minimal scoped observation by C atomically, bind exact replay, and test late failure leaves no observation. Keep frozen earlier migrations unchanged. Do not change public routes or capabilities.

# Code map
Current C TS draft, additive 050000 draft migration, existing SQLite settle_effect_attempt writes and existing PG fixture script.

# Scope
Only infra/persistence-service src, Prisma draft migration/schema, invariant checks, relevant tests, and existing C docs. Never stage or commit. No push, deployment or credentials.

# Red first
Failed settlement cannot persist observation or advance cursor. Exact replay never duplicates observation. Maintain all B/C CAS assertions.

# Checks
Use npm run check and the private host fixture script. Report exact counts and remaining gaps.

# Parity
Stay private to trusted store. No external network action.

# Reply
Summarize precise files, checks and LANE NOTES.
