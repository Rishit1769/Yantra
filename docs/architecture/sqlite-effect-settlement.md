# SQLite effect settlement (transaction C)

Status: implemented and tested on local SQLite fixture databases. Provider
reconciliation, recovery runs, protected reconciliation evidence, restore
fencing and writer-pool integration are not implemented.

This document describes the transaction-C half of `yantra.storage.effect_sql`
from the approved specification (12.5, 13.4). Transaction A is documented in
[sqlite effect authorization](sqlite-effect-authorization.md), transaction B in
[sqlite effect redemption](sqlite-effect-redemption.md), and the immutable
request/receipt shapes live in
[effect journal contracts](effect-journal-contract.md).

## Purpose

Transaction C is the commit that follows the external call. It records one
receipt, settles the attempt and logical effect, appends one ordered audit
event, writes the normalized observation and — only for a fully accepted or
confirmed outcome — advances the versioned batch cursor, all in one atomic
commit. The network call is never performed inside it.

`settle_effect_attempt(connection, principal=..., request=...,
sample_authority=...)` performs the commit on a caller-supplied
`sqlite3.Connection` and returns the `SettleAttemptReceipt` only after `COMMIT`.

## Transaction contents

`settle_effect_attempt` is a trusted internal seam: there is no public or CLI
surface for it, and an attempt can only be settled after transaction B
committed a durable outbound intent for that exact invocation and claim.

All statements run inside one `BEGIN IMMEDIATE` transaction:

1. **Principal and time sanity.** The authenticated `Principal.owner_id` and
   `tenant_id` must equal the request binding's owner/tenant. `settled_at` may
   not precede the recorded `observed_at`, so a settlement cannot be written
   before its evidence existed.
2. **Persisted effect binding.** The effect row is loaded for
   `(owner_id, effect_id)` and the exact `EffectBinding` is rebuilt from the
   persisted owner/tenant/run/task/account/policy/epoch columns. The request
   binding must equal it; a caller cannot settle against a re-scoped binding.
3. **Persisted attempt identity.** The attempt row is loaded for
   `(owner_id, effect_id, attempt_sequence)`. The request invocation, claim
   digest, expected attempt state and effect version must match the persisted
   attempt and effect rows. A changed claim digest is refused before any write.
4. **Replay detection before any authority judgement.** If a settlement row
   already exists for the attempt it is rebuilt from the persisted settlement
   and observation columns, its receipt digest is re-derived, and the requested
   receipt must be byte-identical (`settlement_is_exact_replay`). The stored
   canonical request digest must also match, so a changed continuation or
   expected version is a conflict even when the receipt itself is unchanged. An
   identical replay returns the committed version, event sequence and cursor
   without a second write, and without consulting the live clock, policy
   version or authority epoch. A lost response therefore replays exactly even
   after a later policy revision.
5. **Fresh-settlement preconditions.** The attempt transition
   `expected_attempt_state -> RECEIPT_RECORDED` must be permitted (see below),
   `settled_at` and `evidence.observed_at` may not be later than the host
   trusted clock, and a committed outbound-intent row must exist for the exact
   invocation/claim identity. `evidence.observed_at` may not precede the intent's
   committed creation time, so a caller cannot invent evidence for a dispatch
   that never recorded intent.
6. **State and version CAS.** The effect must still be `IN_PROGRESS` at the
   requested version and current attempt; the effect transition
   `IN_PROGRESS -> ACCEPTED/CONFIRMED/PARTIAL/FAILED/UNKNOWN` is validated before
   writing. The attempt is CAS-settled to `RECEIPT_RECORDED` and the effect is
   CAS-advanced with `version + 1`, both guarded by the values read inside this
   transaction.
7. **Live authority and frozen continuation.** The persisted binding's policy
   version and authority epoch are compared with the trusted sample. While they
   match, an accepted or confirmed receipt may consume one batch slot. When the
   policy has been revised or the epoch revoked, the receipt and observation are
   still committed under the effect's original scoped binding — evidence that
   already occurred is never discarded — but the batch cursor is frozen at its
   committed position and no advancement or dispatch is enabled. A stale
   authority can therefore neither authorize a retry nor move a batch forward.
8. **Slot-bound batch cursor.** A continuation is accepted only for an
   `ACCEPTED` or `CONFIRMED` receipt and only when it advances the cursor by
   exactly one position: `next_position` must equal the committed position plus
   one (the first settlement starts from the implicit position `0`), and the
   proposal digest recorded at the prior position must equal the settled
   effect's proposal digest. The row must repeat the same response digest and
   proposal list, and the update is guarded by the previously read version and
   position. A skipped slot, a repeated position, a digest for a different
   proposal or a changed response digest is a typed conflict.
9. **Receipt and observation.** One minimal settlement row records the identity,
   claim digest, outcome, receipt digest, canonical request digest, committed
   version, event sequence, cursor and settlement time. One observation row
   records the evidence kind, evidence digest, observed time, bounded provider
   reference, trusted-executor flag and bounded uncertainty reason.
10. **Ordered event.** One `effect.settled` event is appended with the next
    `(owner_id, run_id)` sequence and the canonical settlement-request digest as
    evidence. The event does not distinguish outcomes; the settlement row does.

`COMMIT` returns the receipt. Any exception rolls back the attempt update, the
effect update, the batch-cursor change, the event and both receipt rows
together, so a crash after `COMMIT` replays and a crash before it leaves the
attempt redeemed with no partial receipt.

## Receipt outcomes

`ACCEPTED` records that the provider acknowledged the request; it is not
completion and `completion_confirmed` stays false. `CONFIRMED` records provider
confirmation. `PARTIAL`, `FAILED` and `UNKNOWN` stay distinct: `UNKNOWN` keeps
its bounded uncertainty reason and `needs_reconciliation` is true. None of them
may advance a batch cursor, so a batch never skips past an effect whose outcome
is unproven. A `FAILED` receipt is only constructible with trusted
pre-dispatch-failure evidence or a definitive provider rejection by the
contract; automatic retry remains a separate, explicitly authorized step.

## Persisted metadata

Transaction C adds three private tables, created idempotently by
`ensure_effect_journal_schema` (schema version 4):

| Table | Contents |
|---|---|
| `effect_journal_settlement` | Effect/invocation/attempt identity, claim digest, outcome, receipt digest, canonical request digest, committed version, event sequence, cursor, settlement time |
| `effect_journal_observation` | Attempt identity, evidence kind, evidence digest, observed time, bounded provider reference, trusted-executor flag, uncertainty reason |
| `effect_journal_batch_continuation` | Run-scoped response digest, proposal digests, one-slot-advancing `next_position`, pending approval, monotonic version |

The settlement and observation tables reference the effect through the composite
`(owner_id, tenant_id, effect_id)` foreign key; the settlement is unique on
`(owner_id, invocation_id)` and keyed `(owner_id, effect_id,
attempt_sequence)`. Existing attempt/effect rows are updated in place and the
prior attempt evidence columns are overwritten only at settlement, where the new
receipt is the authoritative outcome.

Only typed metadata and canonical digests are persisted. Raw provider payloads,
raw arguments, credentials and claim material are never stored.

## Assumptions and deliberate limits

- `SettleAttemptRequest.expected_version` is the effect record version observed
  after transaction B, i.e. `2` for the first attempt. The receipt returns
  `expected_version + 1`.
- `SettleAttemptReceipt.cursor` is the committed batch `next_position`, or the
  unchanged committed position when the settlement carries no continuation or
  when authority is stale. It is not the event sequence; `event_sequence`
  reports the ordered `effect.settled` event. A frozen continuation is visible
  because the committed cursor did not reach the requested position. A
  continuation supplied under stale authority is neither validated against nor
  applied to the stored batch; only evidence is persisted, so the caller must
  treat the batch as stopped.
- A `PARTIAL`, `FAILED` or `UNKNOWN` receipt records its evidence and freezes
  any requested advancement. Reconcile the outcome before continuing.
- Settlement requires the effect to be `IN_PROGRESS` and the attempt to carry a
  committed outbound intent. Confirming an already `ACCEPTED` effect,
  reconciling `UNKNOWN`, retry authorization after a proven pre-dispatch
  failure, and restore fencing all require protected reconciliation evidence and
  are separate units.
- The attempt transition table now permits `REDEEMED -> RECEIPT_RECORDED`.
  Transaction B commits `REDEEMED` with the durable outbound intent before the
  external call, and a connector that does not mark the boundary settles that
  same attempt directly. The alternative — synthesising an `OUTBOUND_STARTED`
  row inside settlement — would claim an observation the runtime never made, so
  it was rejected.
- Windows is unverified. Tests run on macOS with local temporary databases only.

## Guarantees verified by tests

`tests/unit/test_v1_effect_sql_settle.py` verifies:

- One accepted settlement commits one `RECEIPT_RECORDED` attempt, one `ACCEPTED`
  effect at `version + 1`, one settlement row, one observation row and one
  ordered `effect.settled` event; accepted is not reported as completion.
- A confirmed settlement is distinct from acceptance and commits `CONFIRMED`.
- An unknown settlement preserves `needs_reconciliation`, its uncertainty
  reason and `UNKNOWN` effect state, and never advances the cursor.
- A partial or failed settlement records evidence and leaves the batch cursor unchanged.
- The first settlement consumes slot `0` and commits a version-1 cursor row; a
  skipped slot, a repeated position and a slot whose proposal digest differs
  from the settled effect are typed conflicts with no state change.
- An identical replay, including after reopening the database, returns exactly
  the committed receipt, version, event sequence and cursor with a single
  settlement row and event.
- An identical replay after a policy revision and epoch revocation still returns
  the committed cursor and writes nothing new.
- A policy revision or epoch revocation still commits the receipt and
  observation under the original scoped binding while freezing the cursor at its
  committed position (including leaving the first cursor unset).
- A changed receipt, changed claim digest or changed continuation replay is a
  typed conflict and leaves the committed rows untouched.
- Cross-owner, cross-tenant, re-scoped bindings, future settlement time, evidence
  observed after settlement, stale or future effect version and stale attempt
  state are all refused without writes.
- Evidence observed before the committed outbound intent, and settlement without
  any committed outbound intent, are refused without writes. This is the
  trusted-internal-call boundary: only attempts that recorded durable intent can
  settle.
- Authority is sampled inside the write transaction.
- An injected late failure in the observation insert rolls the whole
  settlement back to `REDEEMED`/`IN_PROGRESS` with no receipt, cursor or event,
  and a retry after removing the fault succeeds.
- Two concurrent writers settling the same request both observe the same
  committed result with exactly one settlement row and one event.

`tests/unit/test_v1_effect_contract.py` additionally verifies that
`REDEEMED`, `OUTBOUND_STARTED` and `UNKNOWN` may reach `RECEIPT_RECORDED`, while
`RECORDED` and `CLAIMED` may not.

## Deliberately out of scope

- Reconciliation, recovery runs and restore fencing.
- Retry authority, new-attempt admission and approval re-consumption.
- The external network call and connector receipt collection.
- The database writer pool, WAL/synchronous configuration and migration ledger.
- Prisma/PostgreSQL parity for these tables.
