FORCE-Task: T-F08-postgres-lease-port
FORCE-Domain: postgres-persistence

# Goal
Implement one authenticated PostgreSQL lease claim/renewal port in /Users/rishitsingh/Coding /Yantra. Start with git status, HEAD ec0bd50 or newer and the relevant Prisma WorkerLease/Task rows, HTTPS handler, scope, schema and live tests. Keep the negotiated distributed-leases flag false until every protected write is verified fenced.

# Contract and boundaries
Approved spec 2293–2304, 2453–2467, 2551–2553, 2565–2571, 2623–2624. A dedicated workload scope may claim an owner/tenant-scoped existing eligible task or renew its active exact worker and fence; no ownership from the body. A stale, expired, or wrong worker/fence renewal conflicts. Fresh claim after expiry advances fencing monotonically on the sole task row. Use database time and checked CAS/transaction semantics even across independent connections. Bind worker identity to authenticated authority or existing trusted workload binding, not arbitrary identity supplied in JSON. Keep duration finite and measured inside storage authority. Read the existing schema first and use an additive migration only if needed. Existing run transitions and effect capability semantics remain unchanged. Never invoke a worker, run external effects, or use networking beyond local fixtures.

# Scope
Only infra/persistence-service/{src,tests,prisma,contracts,scripts} and a dedicated docs/database/postgres-worker-leases.md. Use published versioned wire schema, explicit owner/tenant and absent/foreign parity, validation, real PostgreSQL tests for concurrent claims, delayed/expired renewal, takeover/stale fence, wrong worker/cross-scope, plus handler tests. Do not commit, push, or touch other paths. Run npm run check and npm test. Report exact commands, fixture limitations and LANE NOTES. Orchestrator performs disposable PostgreSQL verification.
