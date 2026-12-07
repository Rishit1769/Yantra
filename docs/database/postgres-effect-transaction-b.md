# PostgreSQL effect claim redemption (transaction B)

Status: implemented for the one **first** effect attempt authorized by the
optional TypeScript/Prisma service's transaction A. Not exposed over HTTP, not
wired to an executor and not a complete effect journal.
`durableEffectJournal` and `distributedLeases` remain `false` in
`PERSISTENCE_CAPABILITIES`.

## Purpose

Transaction A commits the authority for one consequential external action. It
proves that an attempt was authorized; it never proves that anything was
dispatched. Transaction B (dream_build.md 12.5, 13.4) is the durable boundary
immediately before the external call:

1. Reload the persisted A claim and bind it by its canonical digest.
2. Revalidate the live policy, latest worker fence, approval consumption and
   run/claim deadlines against the database clock read **after** every lock.
3. Redeem the single-use claim exactly once, advance the effect to
   `IN_PROGRESS`, persist outbound intent and append one ordered
   `effect.redeemed` event.

The external network call happens after this method returns. No executor,
receipt, settlement, retry or route lives in this unit.

## Seam

`PrismaPersistenceStore.redeemEffectClaim(identity, input)` is a host-owned
method, intentionally absent from the `PersistenceStore` interface, the HTTP
handler and the route table. It uses the same optional `TrustedEffectAuthority`
as transaction A and fails with `persistence_unavailable` (503) without it,
before any query runs. There is no caller-supplied clock, policy fallback or
capability that can mint a claim.

The trusted input carries the exact effect/run/task/execution/invocation/
approval identifiers, attempt number, proposal digest, policy version,
destination, operation, account, idempotency reference, lease ID and fencing
version, worker identity, the A-minted claim material (claim UUID, dispatch
claim hash, issued/expiry instants) and the event ID. It is validated before
any database access.

## Redemption rules (one SERIALIZABLE transaction)

Rows are locked in the same stable order as transaction A: run, task, tool
execution/linked TOOL invocation, effect, attempt, latest worker lease,
approval. Only after every lock is held does the store read the database
`clock_timestamp()` and synchronously resample the host live policy version.

Rejected fail-closed:

- run/task/execution/effect/attempt/approval absent or outside the
  authenticated owner/tenant (`404`, indistinguishable from absent);
- terminal run or task (`effect_denied`, 403);
- execution not `PROPOSED`, effect not `AUTHORIZED`, attempt already
  `dispatched_at`-marked, or a non-first attempt (`409`);
- any immutable binding mismatch — run, task, target, operation, account,
  proposal digest, policy version, idempotency reference, invocation, approval
  — (`effect_denied`, 403; some identity mismatches are `409`);
- the approval was not consumed by transaction A, or its principal/proposal no
  longer matches (`effect_denied`, 403);
- the presented claim UUID/lifetime does not recompute to the stored
  `dispatch_claim_hash` (`effect_denied`, 403), or the presented hash is not the
  persisted A hash (`409`);
- stored or asserted policy is not the live sampled policy (`effect_denied`,
  403);
- the lease is not the latest fencing generation, is the wrong worker, or has
  expired (`effect_denied`, 403);
- the claim was issued after the post-lock database clock, has expired, has an
  expiry not after issuance, exceeds `MAX_EFFECT_CLAIM_SECONDS` (30 s), or
  outlives the lease, approval or run deadline (`effect_denied`, 403);
- the run deadline passed (`effect_denied`, 403).

The canonical claim digest covers the claim UUID, owner/tenant, effect,
attempt, run/task, execution/invocation, approval, proposal digest, policy
version, target, operation, account, immutable idempotency reference, lease ID,
fencing version, worker and claim lifetime. Transaction B recomputes it from
the persisted rows plus the presented claim material and compares it to
`effect_attempt.dispatch_claim_hash`; a changed field cannot redeem.

## Committed by transaction B

- `effect_attempt.dispatched_at` set once under an exact
  `dispatched_at IS NULL` / claim-hash / scope CAS;
- effect `AUTHORIZED -> IN_PROGRESS` under an exact state/version/proposal/
  policy CAS;
- one `effect_outbound_intent` row (`claim_digest`, destination, operation,
  idempotency reference, canonical `intent_digest`, database `created_at`);
- one `effect.redeemed` run event at the next sequence, actor = verified
  subject.

The returned `StoredRedeemedEffectClaim` contains the exact redeemed claim and
the durable outbound intent. It is a dispatch permit, not a dispatch: the tool
execution stays `PROPOSED` and the invocation outcome stays `PENDING`.

## Failure semantics

Every rejection or forced failure rolls the transaction back: the attempt is
not marked dispatched, the effect stays `AUTHORIZED`, no outbound intent is
written and no redemption event is appended. A duplicate event ID or intent
key surfaces as a conflict after the bounded retry with the same rollback. A
repeated or concurrent call cannot return a second permit and cannot consume a
second approval. Serializable write conflicts retry a bounded number of times
(including Prisma 7's uncoded `TransactionWriteConflict` shape) and then
surface as `409`, never as a spurious `503`.

## Schema and migration

Additive migration `20261202040000_effect_outbound_intent` creates the
`effect_outbound_intent` table with composite owner/tenant scope, a foreign key
to `effect`, one row per `(effect_id, attempt_number)`, one intent per
`(owner_id, invocation_id)` and an owner/created index. The frozen initial
migration checksum is unchanged. The table stores no raw credential or
provider payload.

## Verification

Executed on macOS arm64 against a disposable PostgreSQL 16.16 instance (private
Unix socket, migrated with the committed Prisma migrations):

- `npm run check` — schema validation/generation, `tsc --noEmit`, schema and
  migration invariants, build and contract check passed.
- `tests/effect-transaction-b.test.mjs` with `YANTRA_FIXTURE_POSTGRES_URL`:
  **11 passed, 0 skipped** — exact redemption, outbound intent, no executor
  side effect, second-call refusal, missing/forged/foreign claims, superseded/
  removed/expired fences, expiry after a lock wait, terminal run/task, stale
  policy, concurrent duplicate and forced late-write rollback.
- `npm test` with the fixture: **92 passed, 0 failed, 0 skipped** (all previous
  suites plus B).
- `npm test` without the fixture: **70 passed, 22 skipped** (9 pre-existing
  live PostgreSQL tests, 7 transaction A and 6 transaction B live cases).

## Known limitations

- First attempt only; later attempts need separately verified pre-dispatch-
  failure retry authority. Redemption does not implement retry.
- No HTTP route, external call, executor, receipt/settlement (transaction C) or
  Python client wiring.
- The service still advertises `durableEffectJournal: false` and
  `distributedLeases: false`; this unit is not full journal parity.
- No Windows/Linux verification was performed; the live run used macOS arm64
  and PostgreSQL 16.16 only.
