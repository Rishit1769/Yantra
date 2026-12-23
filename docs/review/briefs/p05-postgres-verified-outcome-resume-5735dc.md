FORCE-Task: T-F08-postgres-verified-outcome
FORCE-Domain: postgres-persistence

# Goal
Allow the existing PostgreSQL settlement route to report success only when it matches an immutable, independently validated trusted receipt established through host-owned code. Repository /Users/rishitsingh/Coding /Yantra. Check Git status and HEAD 427c114 or newer before editing.

# Decisions already made
Approved spec 1038–1039, 2378–2400, 2483–2509, 2542–2544, 2716–2740. Extend the established optional Prisma service and execution receipt CAS. Use a small typed, trusted recorder seam or exact durable evidence relation; no proof issuance over the outcome HTTP route. Succeeded requires evidence that binds owner/tenant, execution and TOOL invocation, exact bounded evidence ref or digest, and a confirmed result from the trusted recorder. Accepted or unknown does not establish confirmed success. Revalidate matching durable authority in settlement atomically with invocation/execution/version/replay. No callbacks to external services in database transactions, no arbitrary raw payloads or untrusted assertion of proof. Exact committed replay still works and never re-executes anything. Preserve all failed/unknown behavior. If an additive migration is needed preserve all prior checksums and publish updated OpenAPI/checker. No new dispatcher, provider or credentials in this task.

# Code map
Prisma ToolExecution, Invocation and ExecutionReceipt; src/prisma-store.ts recordExecutionOutcome; src/contracts.ts executionOutcomeDigest; existing live fixture. Use same role semantics and typed refs. Proof fixtures may directly use a host-owned recorder seam.

# Scope
Only infra/persistence-service/{src,prisma,contracts,scripts,tests} and docs/database/postgres-execution-outcome.md. Do not edit Python files. No commit/push.

# Red first
Prove missing, wrong-principal/execution/invocation/ref and insufficient evidence fail closed even with executions:write. A real PostgreSQL fixture confirms exact authorized success, CAS and exact replay with verified proof. Same-key tampering conflicts.

# Checks and parity
Run npm run check and npm test. Keep live tests opt-in via existing fixture env and report exact counts/skips. Orchestrator runs live disposable PostgreSQL.

# Reply
Actual checks and concise LANE NOTES; name remaining limitations.

# Recovery delta
Prior launch interrupted. Continue from the existing dirty files and preserve all other lane output. Finish only scoped checks and LANE NOTES; orchestrator will test the staged snapshot independently.

Current baseline b49ed3c. Supported lock recovery completed. Preserve existing PostgreSQL draft and unrelated files. Report focused checks and LANE NOTES.
