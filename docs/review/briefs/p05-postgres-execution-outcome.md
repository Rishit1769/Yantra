FORCE-Task: T-F08-postgres-execution-outcome
FORCE-Domain: postgres-persistence

# Goal
Implement the single execution-outcome persistence route in /Users/rishitsingh/Coding /Yantra. Check status, HEAD 4d3f247 or newer, ToolExecution/Invocation schema and existing exact replay path. Reuse service protections and keep other worker files untouched.

# Decisions already made
Approved spec 1038–1039, 2378–2400, 2483–2494, 2542–2544, 2556–2571. POST /v1/executions/{id}/outcome records normalized evidence on a pre-admitted, already dispatched tool invocation. Dedicated verified workload scope; owner/tenant scoped throughout with absent/foreign same refusal. Require expected version and canonical digest-bound idempotency. Exact replay returns original; changed key/digest or stale version conflicts. Atomically update execution and the linked matching invocation plus durable replay evidence; no changes on failure. Unknown remains distinguishable from failed or success, terminal state cannot reopen, no provider calling or raw payload storage. Success requires a validated bounded reference to evidence from a trusted scoped outcome recorder. An arbitrary model-supplied success flag or path is insufficient. Keep optional distributed/effect journal capabilities false. Use an additive migration if needed, freeze existing SQL and checksums.

# Code map
Prisma ToolExecution and Invocation, TransitionReceipt CAS pattern, HTTP scope/validation/error methods, OpenAPI contract checker and live fixture near the lease tests.

# Scope
Only infra/persistence-service/{src,prisma,contracts,scripts,tests} and docs/database/postgres-execution-outcome.md. No commit/push. If existing evidence contract cannot prove success, fail closed for success and document the exact limitation instead of inventing authority.

# Red first
Add route and live store tests for valid scoped outcome, missing authority, wrong scope, unrecorded/foreign execution, success without evidence, stale version, exact and changed replay, concurrent settlement and unknown preservation.

# Checks
npm run check and npm test. If a fixture URL is unavailable, leave live tests runnable with YANTRA_FIXTURE_POSTGRES_URL and report skips. Orchestrator reruns with a fresh local disposable database.

# Reply
Actual results and concise LANE NOTES.
