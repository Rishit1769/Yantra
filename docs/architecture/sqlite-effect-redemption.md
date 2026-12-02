# SQLite effect redemption (transaction B)

Status: implemented and tested on local SQLite fixture databases. See
[SQLite effect settlement](sqlite-effect-settlement.md) for transaction C.
Reconciliation, recovery and writer-pool integration remain pending.

This document describes the transaction-B half of `yantra.storage.effect_sql`
from the approved specification (12.5, 13.4). Transaction A is documented in
[sqlite effect authorization](sqlite-effect-authorization.md); the immutable
request/receipt shapes live in [effect journal contracts](effect-journal-contract.md).

## Purpose

Transaction B is the last durable commit before the network boundary is crossed.
It redeems exactly one issued dispatch claim and persists the outbound intent in
the same atomic commit, so a crash after `COMMIT` and before (or during) the
external call leaves durable evidence that the intent may have been sent. The
external call itself is never performed inside the transaction.

`redeem_effect_claim(connection, principal=..., request=..., trusted=...)`
performs the commit on a caller-supplied `sqlite3.Connection` and returns the
`RedeemClaimReceipt` only after `COMMIT`.

## Transaction contents

All statements run inside one `BEGIN IMMEDIATE` transaction:

1. **Principal binding.** The authenticated `Principal.owner_id` and
   `tenant_id` must equal the claim binding's owner/tenant. A foreign
   principal is denied before any read.
2. **Trusted clock.** `request.redeemed_at` may not be later than the
   host-supplied `TrustedAuthority.now`. The trusted clock, not `redeemed_at`,
   is the authority for every expiry decision below.
3. **Persisted effect and attempt.** The effect row is loaded for
   `(owner_id, effect_id)` and must belong to the claim's tenant. The attempt
   row is loaded for `(owner_id, effect_id, attempt_sequence)` and must belong
   to the same tenant; the attempt's proposal digest must equal the effect's.
4. **Exact claim reconstruction.** A `DispatchClaim` is rebuilt from the
   persisted binding (owner, tenant, run, task, account, policy, epoch), the
   attempt's claim/invocation/sequence identifiers, proposal digest, fence
   snapshot and timestamps, and compared field-for-field with the request's
   claim. The rebuilt claim's digest must re-derive the stored `claim_digest`.
   A changed or forged claim is refused.
5. **Live policy and epoch.** `expected_policy_version`, the persisted claim
   policy and the persisted claim authority epoch must all equal the
   host-trusted live values. Stale authority is refused.
6. **Single redemption.** The attempt must still be `CLAIMED`. A `REDEEMED`
   attempt is a typed conflict (`claim has already been redeemed`); any other
   non-`CLAIMED` state is a typed conflict. The attempt must be the effect's
   current attempt and the effect must still be `AUTHORIZED`.
7. **Persisted live lease.** `effect_journal_lease` must hold a row for
   `(owner_id, run_id)` whose tenant, holder, fence token and expiry match the
   claim's fence snapshot, whose policy/epoch equal the trusted values, and
   whose expiry is after the trusted clock. A replaced or expired lease is
   refused.
8. **Claim expiry.** The rebuilt claim's `expires_at` must be after the trusted
   clock.
9. **Redemption CAS.** One conditional update flips the attempt
   `CLAIMED -> REDEEMED` and one conditional update advances the effect
   `AUTHORIZED -> IN_PROGRESS` with `version + 1`, both guarded by the values
   read inside this transaction.
10. **Outbound intent.** One `OutboundIntent` row is inserted with the effect,
    invocation, attempt sequence, claim digest, target, operation, idempotency
    reference, canonical intent digest and trusted creation time. This row is
    the durable record that the runtime may cross the external boundary.
11. **Ordered event.** One `effect.redeemed` event is appended with the next
    `(owner_id, run_id)` sequence and the canonical redemption-request digest as
    evidence.

`COMMIT` returns the receipt. Any exception rolls back the attempt update,
effect update, outbound-intent insert and event together.

## Persisted metadata

Transaction B adds one private table, created idempotently by
`ensure_effect_journal_schema` (the outbound intent was introduced in schema version 3):

| Table | Contents |
|---|---|
| `effect_journal_outbound_intent` | Effect/invocation/attempt identity, claim digest, target, operation, idempotency reference, canonical intent digest, created time |

The table references the effect through the composite
`(owner_id, tenant_id, effect_id)` foreign key and is unique on
`(owner_id, invocation_id)`. Existing attempt/effect rows are updated in place;
no prior evidence column is modified or erased, so the authorization record
remains auditable.

Only typed metadata and canonical digests are stored. The raw claim, raw
arguments and credential payloads are never persisted.

## Trusted time and sampling inside the transaction

The host supplies a local, bounded sampler that returns
`TrustedAuthority(now, policy_version, authority_epoch)` after `BEGIN IMMEDIATE`
acquires the write lock. Tests can inject a deterministic sample. The same
transaction reads the lease, effect and attempt and checks expiry and authority
against that sample. Because SQLite serialises writers, two racing redemptions cannot
both observe `CLAIMED`.

`redeemed_at` is audited but is not trusted for expiry: a caller cannot
back-date it to extend a claim, because claim expiry, lease expiry, policy and
epoch are all judged against the trusted clock. A `redeemed_at` in the future of
the trusted clock is refused outright.

Transaction A already samples its clock, policy, epoch and lease inside its own
write transaction, so the two halves share the same discipline: an out-of-band
lease or state change that commits between a read and the transaction cannot be
smuggled into either commit, and lock contention cannot age a pre-lock clock or
policy sample. Transaction A is otherwise unchanged by transaction B; only the
shared lease helper and event helper were factored out.

## Guarantees verified by tests

- One redemption commits exactly one `IN_PROGRESS` effect (version + 1), one
  `REDEEMED` attempt, one outbound-intent row and one ordered `effect.redeemed`
  event; the intent digest equals the returned receipt's intent digest.
- A repeated redemption raises a typed conflict and never returns a second
  dispatch permit; the single intent row remains.
- Two concurrent connections racing to redeem the same claim produce exactly
  one receipt and one typed failure, with one intent row.
- Cross-owner and cross-tenant principals are denied without writes.
- A changed claim identifier is refused because it does not match the persisted
  claim; the attempt stays `CLAIMED`.
- A replaced lease (different holder/fence) and an expired lease are refused.
- An expired claim is refused against the trusted clock.
- A stale policy version and a stale authority epoch are refused.
- A `redeemed_at` ahead of the trusted clock is refused.
- An injected failure after the attempt/effect updates rolls back to
  `CLAIMED`/`AUTHORIZED`, leaves no intent row and no redemption event; retrying
  after removing the fault succeeds.
- Outbound intent and the redeemed states survive reopening the database; the
  persisted intent digest matches the committed receipt.

## Deliberately out of scope

- Reconciliation and crash recovery.
- The external network call and connector dispatch; this module stops at the
  durable intent.
- The database writer pool, WAL/synchronous configuration and migration ledger.
- Approval, lease and retry-authority minting (host-provisioned, as in A).
- Windows verification. The tests run on macOS with local temporary databases
  only.

## Open obligations for later units

- Transaction C must settle the receipt, attempt/effect state, event and batch
  cursor together, distinguishing accepted, confirmed, partial, failed and
  unknown.
- Recovery must treat a persisted outbound intent without a receipt as unknown
  unless a trusted executor proves no external request occurred, must never
  re-mint or re-permit the redeemed claim, and must reconcile rather than
  blindly replay.
- Writer integration must route redemption through the single durable writer
  and add the new table to the migration ledger.
