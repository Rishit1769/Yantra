FORCE-Task: T-F08-postgres-effect-transaction-a
FORCE-Domain: postgres-persistence
FORCE-Lane-Slot: 2
FORCE-Parallel-Reason: Transaction A implements the TypeScript persistence store and separate focused tests. The other lane owns only transition parity tests and its dedicated HTTPS fixture.

# Goal
Implement the trusted PostgreSQL transaction A for one pre-provisioned first effect attempt in /Users/rishitsingh/Coding /Yantra. Check current Git status, approved spec and named code before editing. Preserve the parity lane and unrelated files.

# Decisions already made
Spec 2489–2509, 2545–2547, 2705–2730. Reuse scoped Effect, EffectAttempt, Approval, ToolExecution, run events and WorkerLease. Atomically lock exact scoped run/task/lease/effect/execution/approval, revalidate authoritative live policy and freshness inside admission, exact proposal hash, expected version, active latest worker fence and unconsumed approval for this execution, then consume approval, record authorization event, first attempt and bounded short-lived claim hash in one transaction. Only the trusted runtime supplies or mints the single-use claim before binding it; no model input, external callback, HTTP request or provider call gets this authority. Explicit unavailable behavior if trusted current policy cannot be proven. Keep fail closed in absence of authority. Source role, exact run/task/principal and claim binding matter. No silent policy match to stale proposal field alone. Existing migrations frozen; additive SQL only as necessary. No redeem, dispatch, provider call, retry or settlement. Capabilities stay false for full effect journal and distributed execution. Use a small supported first-attempt unit rather than widening scope.

# Code map
Prisma Effect, EffectAttempt, ToolExecution, Approval, Task and WorkerLease; src/prisma-store.ts exact CAS lock/retry patterns; current SQLite effect SQL for the implemented authority invariant. Store/private host-owned provisioning seam is sufficient for this unit. HTTP remains out of scope until safe host composition.

# Scope
Only infra/persistence-service/src, prisma, invariant scripts, a new tests/effect-transaction-a.test.mjs and docs/database/postgres-effect-transaction-a.md. Do not touch tests/fixtures/live-transition-server.mjs, tests/unit or other worker files. No commits/push.

# Red first
Use opt-in disposable PostgreSQL fixture. Verifiable authorized attempt consumes exactly one approval and appends one event. Invalid/missing authority, wrong scope/proposal/version, stale/expired fence, expired/consumed approval and concurrent claims never cause duplicate consumption or event. Assert rollback on forced failure. Verify no claim at failed admission.

# Checks
npm run check and npm test. Host execution only. Existing fixture env optional if supplied, don't start Docker or call external services. Report actual tests and LANE NOTES.
