FORCE-Task: T-F08-postgres-effect-transaction-b
FORCE-Domain: postgres-persistence

# Goal
In /Users/rishitsingh/Coding /Yantra, implement PostgreSQL trusted store Transaction B only. Start with current Git status, log and exact file diffs. A is committed at b551cbe. Approved dream_build.md 2493–2503, 2706–2730. Preserve its bytes and Status.

# Decisions already made
Bind exact persisted A claim by its canonical digest, including claim UUID, scoped identities, effect/attempt, run/task, execution/invocation, approval, proposal, policy, destination, idempotency and live worker fence. A proves authorization, never execution. Review current A contracts and schema before extending. Re-read DB clock after locks, resample trusted policy, require latest live exact worker fence, approval consumption bound to A, and live run/claim deadline. Atomically redeem once using scoped exact CAS, advance outbound intent and append ordered event. Second call cannot dispatch. Leave full capabilities false. No HTTP route, external call, executor, C, fresh effect provision or retry changes.

# Code map
infra/persistence-service/src/{contracts,index,prisma-store}.ts, existing schema and transaction A tests. Use additive frozen migration if required. Existing production endpoint and lease contracts stay intact.

# Scope
Only infra/persistence-service src/{contracts,index,prisma-store}.ts, prisma/schema.prisma and a new additive migration, invariants scripts if necessary, new tests/effect-transaction-b.test.mjs and docs/database/postgres-effect-transaction-b.md. Do not touch other changes. No Git staging or commits. Never expose credentials, touch unrelated repos, push or deploy.

# Red first
Missing/wrong claim, concurrent duplicate, revoked/superseded/stale fence, expired-after-lock-wait, stale policy, distinct foreign owner/tenant, exact rollback on late write error, and one committed exact redemption with no executor call. Test expired, terminal and previously redeemed cases without consuming a second claim.

# Checks
Run npm run check and npm test. From repo run bash scripts/verify-postgres-fixture.sh if available, with private disposable local host PostgreSQL only. No deployment or shared database. Report exact skips.

# Parity
Keep failed/unknown distinct and authorization vs dispatch boundary consistent with approved §13.4 and current SQLite journal. Host-only store. No capability overstatement.

# Reply
Summarize files, checks and results, any skipped coverage and uncertainties, and concise reviewed LANE NOTES candidates.
