FORCE-Task: T-F08-postgres-effect-transaction-a
FORCE-Domain: postgres-persistence
FORCE-Lane-Slot: 2
FORCE-Parallel-Reason: The implementation and focused tests are disjoint from the other lane's test-only script and parity docs.

# Goal
Correct the existing transaction A draft in /Users/rishitsingh/Coding /Yantra. Check Git and current draft. Preserve reviewed scope, lock order, single transaction and atomicity.

# Decisions already made
Spec 2489–2509 and 2705–2730. This is pre-provisioned first attempt only. Refuse an absent exact scoped effect instead of constructing it from caller target/operation data while using an existing approval digest. Require the pre-provisioned effect tuple already checked on the existing branch. Include the exact claim UUID in its hashed binding, and cover the exact immutable idempotency reference. Claim expiry must be within the run deadline as well as the approval and lease. Use DB wall clock sampled after row locks as the same timing authority used by lease acquisition, and keep the synchronous host live-policy source after locks. Never call outside code/network from the store transaction. Full effect/lease capabilities stay false. This task has no HTTP, redemption, dispatch or settlement scope.

# Scope
Only existing transaction A draft paths. No commits/push. Do not touch other lanes or run Docker. Do not connect to production.

# Red first
New live fixture attempts with absent pre-provisioned effect, changed claim id against old hash, and expiry past the run deadline must leave approval and attempt untouched. Keep concurrent approval CAS and forced rollback. Use claim/approval/lease timestamps relative to actual fixture DB clock.

# Checks
npm run check and npm test. Report skips if no fixture was supplied; orchestrator will run PostgreSQL 16.16 independently. Provide concise LANE NOTES.
