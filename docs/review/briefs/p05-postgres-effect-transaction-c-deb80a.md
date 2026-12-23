FORCE-Task: T-F08-postgres-effect-transaction-c
FORCE-Domain: postgres-persistence

# Goal
In /Users/rishitsingh/Coding /Yantra implement private trusted PostgreSQL effect settlement C after b551cbe and c1d0b5a. Check current Git and exact scoped diffs first. Approved dream_build.md 2499–2503 and 2727–2734.

# Decisions already made
Use persisted exact B outbound intent and authorized host-owned evidence, never a caller trust flag. Follow existing SQLite C semantics for exact replay, distinct outcomes, minimal retained receipt, observation, event and continuation CAS in one atomic transaction. Ambiguous outcomes cannot blindly retry or advance continuation. No external call, HTTP route, executor, retry or capability promotion. If a safe full C cannot be completed, report the remaining boundary explicitly.

# Code map
Read prior primer, committed PostgreSQL B and SQLite settle_effect_attempt. Reuse exact scoped writes and canonical replay.

# Scope
Only infra/persistence-service/src/{contracts,index,prisma-store}.ts, Prisma schema and new additive migration, relevant invariant checks, new effect transaction C tests and docs/database/postgres-effect-transaction-c.md. Python restore lane is separately busy. No staging, commit, push, deploy, or credential exposure.

# Red first
Wrong scope, missing intent, forged authority and stale cursor fail atomically. Exact replay commits once, distinct dispositions remain distinct, races and late errors roll back safely. Unknown never advances. 

# Checks
Run npm run check and scripts/verify-postgres-fixture.sh from root using private disposable host PostgreSQL only. No shared database.

# Parity
Scope all reads and writes to authenticated owner and tenant and exact effect attempt. Preserve previous frozen migrations and approved spec.

# Reply
Report actual files, checks and LANE NOTES, plus remaining obligations.
