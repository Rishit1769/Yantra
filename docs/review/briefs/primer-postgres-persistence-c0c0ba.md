Domain: postgres-persistence
Approved spec: 7166dd3e059e538f6a0e59351564890f0d827d3500068fbce38cbe5db3431f99
dream_build.md:2236–2626 · Default SQLite, explicit in-memory state and optional Prisma/PostgreSQL through the shared persistence port
infra/persistence-service owns optional Prisma 7 and additive PostgreSQL migrations. Locked npm audit passed; schema/repro checks run offline. Keep Python auth/versioned.
Authenticated runs use exact owner-scoped CAS, ordered event/checkpoint and canonical replay receipts; transition edges match Python. Live tests cover races, exact replay and late rollback.
Versioned OpenAPI 3.1 artifact at infra/persistence-service/contracts/openapi.v1.json describes current HTTP handler operations. npm run check/test both run check:contract after build. Contract checker drives real route fixtures. Update artifact, route table and fixture contracts together.
PostgresServiceClient is optional HTTPX client for current wire v1. It has one bounded deadline covering token acquisition/I/O, fixed HTTPS origin/path IDs, response identity encoding and raw byte caps, strict envelopes and uncertain mutation failures. Live loopback TLS with a verified local cert and migrated PostgreSQL 16.16 passed. Ref-only messages/events are partial. Test tests/unit/test_v1_postgres_client.py.
POST execution outcome consumes a pre-dispatched owner/tenant TOOL invocation, atomically stores terminal failed/unknown plus immutable exact replay receipt; success requires separately verified scoped evidence. Migration 020000 execution_receipt is additive and frozen. Use fresh PostgreSQL for concurrent settle and replay coverage.
PostgreSQL succeeded settlement requires a matching confirmed execution_evidence row from the typed host-owned recorder, checked inside the settlement transaction. HTTP has no proof issuance. Migration 030000 is now frozen; live fixtures prove scoped denial, exact CAS/replay and additive upgrade.
Use bash scripts/verify-postgres-fixture.sh for required live Node and Python parity. It prepares locked dependencies and a private disposable Unix-socket cluster, with a pinned verified PostgreSQL 16.16 fallback on macOS arm64.
PostgreSQL transaction A authorizes only the exact pre-provisioned first effect and atomically consumes approval and appends evidence. The claim digest binds all scope, state and lease fields including claim UUID and idempotency reference. Use database time after locks. Raw SQL yields lowercase mapped run labels; Prisma returns enum keys. Capabilities remain off until durable redemption and settlement are verified.

C binds committed B intent and host recorder evidence, commits scoped observation/receipt/event and cursor CAS atomically and verifies observation on replay. Unknown freezes cursor. Migration 050000 is additive. Fixture serializes files, keeps scenario races. Executor and remote capability pending.

POST /v1/effects/authorize-attempt requires effects:write and injected A-capable store; it returns minimal authorization only. Body identity assertions are discarded after scope check. B/C stay private and journal capability stays false. Contract and live fixture cover 15 routes.



50963b1 adds protected PostgreSQL memory index, retention, epoch and revocation evidence. Composite record FK fences exact owner/tenant. Stored tsvector via pinned pg_catalog.simple has GIN; terms are bounded, sensitive and never hydrated as snippets. Live check covers generated path, bounds and stale/foreign evidence. Review future adapter for current source/purpose/expiry and post-hydration revocation checks. No feature advertisement until separately verified.


f432327 supplies private PostgresMemoryCandidateQuery. Require memory:read and verified scope. Parameterized full-text query pins current epoch, exact retention label, both expiry fences and revocation. Outputs minimal evidence and IDs only. Recheck live authorization and evidence before/after hydration; no public capability yet.


17a6ebb private PostgresMemorySearchStore rechecks candidate epoch/retention/expiry/tombstone before and after bounded resolver. Exact evidence, purpose/destination and scope echoed, host grant renewed after await, then last DB recheck. No public capability; deployment protected resolver and index source still required.


93141ef private writer locks exact epoch before finite retention and protected projection, rechecks DB expiry after host awaits and reauthorizes on retries. Permanent record tombstones block later epochs; scope revocations fence their epoch. Atomic metadata/index/evidence and exact replay.

B redeems exact A claim once under live policy, DB time and latest fence, recording outbound intent atomically (migration 040000).


Leases: leases:write scope, exact locked task, verified subject/latest fence and DB time; distributed flag remains off.
3b76042 private authorized exact record revocation locks epoch, appends permanent record tombstone, purges its derived rows, then bumps epoch. Reader and hydration check permanent record tombstones regardless of epoch. Scope-wide write, restore and enablement pending.


PostgresTransitionPort maps exact receipt after separately provisioned admission event, with no fallback.
85a008d whole-scope revocation uses distinct host authority, durable scope tombstone at the newly advanced epoch, and exact idempotency. Record operations may not advance an active whole-scope fence. No physical bulk deletion here.


ac68ed3 private PostgresMemoryRestoreReconciler applies complete bounded 4096-row attested scope ledger to exact restore identity; preserve stronger evidence and epoch, recheck clock after await, no partial release. Durable serving/quarantine gating still pending.


e767633: Protected search requires host-assigned backend incarnation and current scoped admission before query, after hydration and before HTTP release. Default off. Disposable fixture verified 192 Node and 18 Python tests.
