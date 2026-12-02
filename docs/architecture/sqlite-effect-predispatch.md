# SQLite proven pre-dispatch failure (after A, before B)

Status: implemented and tested on local SQLite fixture databases. Recovery
runs, executor classification after redemption, provider reconciliation and
writer-pool integration are not implemented.

This document describes the non-dispatch proof of `yantra.storage.effect_sql`
from the approved specification (13.2, 13.3, 13.4). Transaction A is documented
in [sqlite effect authorization](sqlite-effect-authorization.md), transaction B
in [sqlite effect redemption](sqlite-effect-redemption.md), transaction C in
[sqlite effect settlement](sqlite-effect-settlement.md), and the immutable
request/receipt shapes live in
[effect journal contracts](effect-journal-contract.md).

## Purpose

The specification's crash-boundary table requires two distinct results for the
window between authorization and dispatch:

| Injected crash boundary | Required result |
|---|---|
| After A before B | Claim may be revoked; only proven non-dispatch permits a bounded new attempt. |
| During B / after redemption | Unknown unless a trusted executor proves no request; never reuse the claim. |

`record_pre_dispatch_failure(connection, principal=..., request=...,
sample_authority=...)` implements only the first row. It is the single path
that may revoke a dispatch claim, and it refuses everything that could have
crossed the external boundary, so a redeemed claim can never be relabelled as a
non-dispatch. The second row stays an open host-lifecycle obligation.

## Request shape

`PreDispatchFailureRequest` (defined in `effect_sql`, not in the shared
contract module) carries:

- the exact persisted `EffectBinding` (owner, tenant, run, task, account,
  policy version, authority epoch);
- the logical `effect_id`, the `invocation_id` and the `attempt_sequence`;
- the issued `claim_digest`;
- the `expected_version` the caller observed for the logical effect;
- the live `LeaseFence`;
- one `EffectEvidence` with kind `PRE_DISPATCH_FAILED`, a canonical evidence
  digest and `trusted_executor=True` (the contract already refuses a
  pre-dispatch proof without a trusted executor or with a provider reference).

It deliberately carries **no** retry authority. A bounded retry must be
authorized by the retry authority persisted with the original authorization,
which transaction A revalidates; a caller-supplied budget can never mint one.
`PreDispatchFailureRequest.digest()` is a canonical digest under the shared
effect-journal schema namespace and a stable `pre_dispatch_failure` domain
separator.

## Transaction contents

All statements run inside one `BEGIN IMMEDIATE` transaction:

1. **Principal binding.** The authenticated `Principal.owner_id` and
   `tenant_id` must equal the request binding's owner/tenant.
2. **Trusted authority under the write lock.** `sample_authority` runs after
   `BEGIN IMMEDIATE`, so lock contention cannot age a pre-lock sample. The host
   sampler must be local and bounded.
3. **Persisted effect binding.** The effect row is rebuilt into an
   `EffectBinding` and must equal the request binding; a different tenant is
   denied. The persisted policy version and authority epoch must equal the
   trusted live values.
4. **Persisted live lease.** `effect_journal_lease` must hold the request's
   holder, fence token and expiry, at the live policy/epoch, unexpired against
   the trusted clock.
5. **Exact attempt and claim.** The attempt row for
   `(owner, effect, attempt_sequence)` must belong to the same tenant, carry the
   request's invocation, and its `DispatchClaim` must be rebuilt from persisted
   metadata. The rebuilt claim's digest must re-derive the stored claim digest
   and equal the request's `claim_digest`; the attempt sequence must equal the
   request's.
6. **Provable non-dispatch.** The attempt must still be `CLAIMED`. A
   `REDEEMED` attempt is a typed conflict with an explicit message that
   non-dispatch cannot be proven; any other state is a typed conflict. No
   `effect_journal_outbound_intent` row may exist for the attempt.
7. **Effect state and version.** The effect must be `AUTHORIZED`, its
   `current_attempt_sequence` must equal the attempt and its `version` must
   equal `expected_version`.
8. **Bounded evidence.** `observed_at` may not be ahead of the trusted clock and
   may not predate the issued claim, so a proof cannot be fabricated before the
   claim existed or in the future.
9. **Revocation CAS.** One conditional update flips the attempt
   `CLAIMED -> PRE_DISPATCH_FAILED`, writes the evidence kind and digest and
   advances `updated_at`, guarded by the exact state and claim digest read in
   this transaction. The contract's claim transition
   `ISSUED -> REVOKED` is asserted first, so a claim can never be redeemed
   afterwards.
10. **Effect version CAS.** One conditional update advances the logical effect
    `version + 1` while leaving it `AUTHORIZED`. `FAILED` and `CANCELLED` are
    terminal, so the effect must stay authorized for a bounded retry to be
    admissible at all.
11. **Durable evidence row.** One `effect_journal_predispatch_evidence` row
    records the effect, attempt, claim digest, evidence kind and digest,
    observation time, `trusted_executor = 1`, the canonical request digest and
    the trusted commit time.
12. **Ordered event.** One `effect.pre_dispatch_failed` event is appended with
    the next `(owner, run)` sequence and the canonical request digest as
    evidence.

`COMMIT` returns a `PreDispatchFailureReceipt` (`committed_version`,
`claim_digest`, `event_sequence`, `evidence`, `effect_state = AUTHORIZED`,
`attempt_state = PRE_DISPATCH_FAILED`, `claim_state = REVOKED`). Any exception
rolls back the attempt CAS, effect CAS, evidence row and event together.

## What the proof does and does not grant

- It grants nothing by itself. It only removes a dispatch path that provably
  never crossed the network boundary, and it never writes
  `effect_journal_retry_authority`.
- A bounded retry is still transaction A: the effect must be `AUTHORIZED` at the
  post-proof version, the preceding attempt must be `PRE_DISPATCH_FAILED` with
  persisted evidence, and the request's `RetryAuthority` must match the
  authority the host persisted under the original authorization. A consumed
  approval is never replayed; the retry confirms the original debit instead.
- A later attempt does not reopen the revoked attempt: the evidence row is
  unique per `(owner, effect, attempt_sequence)` and the revoked attempt is
  terminal.
- Claims that reached redemption, or that have a committed outbound intent, stay
  unavailable for this path. Their classification belongs to trusted executor
  evidence after B, not to a database relabelling.

## Persisted metadata

The commit adds one private table, created idempotently by
`ensure_effect_journal_schema` (schema version 5):

| Table | Contents |
|---|---|
| `effect_journal_predispatch_evidence` | Effect/attempt identity, claim digest, evidence kind and digest, observation time, trusted-executor flag, canonical request digest, recorded time |

The table references the effect through the composite
`(owner_id, tenant_id, effect_id)` foreign key and is keyed on
`(owner_id, effect_id, attempt_sequence)`. Its `evidence_kind` is constrained to
`pre_dispatch_failed` and `trusted_executor` is constrained to `1`, so the table
cannot record a weaker proof. The attempt row's existing evidence columns are
written in the same commit because transaction A's retry gate reads them. No
prior evidence column is erased, so the authorization record remains auditable.

Only typed metadata and canonical digests are stored. Raw arguments, provider
payloads and credential material are never persisted.

## Guarantees verified by tests

- The proof commits one `PRE_DISPATCH_FAILED` attempt, an unchanged
  `AUTHORIZED` effect at `version + 1`, one evidence row whose `request_digest`
  equals the canonical request digest, and one ordered
  `effect.pre_dispatch_failed` event; no outbound intent and no retry authority
  are written.
- The authority sampler observes an open write transaction.
- A repeated proof conflicts without new writes.
- A redeemed claim is refused with an explicit "non-dispatch cannot be proven"
  conflict, and a proven failure can never be redeemed afterwards.
- One connection redeeming and one connection proving non-dispatch for the same
  claim yield exactly one winner and one typed failure, with consistent final
  rows.
- An injected failure on the evidence insert rolls the attempt CAS and effect
  CAS back to `CLAIMED`/`AUTHORIZED` at the original version, with no evidence
  row and no event; removing the fault lets the same request commit.
- Foreign principals, a changed claim digest, a changed binding, a replaced
  lease, a stale effect version, an unrecorded attempt, a changed invocation, a
  stale policy version, a stale authority epoch, future evidence and evidence
  that predates the claim are all refused without writes.
- After a proven failure, transaction A denies a retry until the host persists
  the original retry authority, then admits attempt 2 without replaying the
  approval; the revoked attempt stays terminal.
- The evidence row, attempt state and event ordering survive reopening the
  database.

## Deliberately out of scope

- Executor classification of claims that reached transaction B, and any
  inference of non-dispatch after redemption.
- Provisioning the original retry authority grant; the host owns it.
- Reconciliation, linked recovery runs, restore fencing and lease minting.
- The database writer pool, WAL/synchronous configuration and the migration
  ledger for upgrade of pre-existing files.
- Windows verification. The tests run on macOS with local temporary databases
  only.

## Open obligations for later units

- The host lifecycle must classify a redeemed claim from trusted executor
  evidence and never reuse the claim.
- Recovery must link a new run to a terminal effect and carry remaining budget
  rather than reopening it.
- Writer integration must route this commit through the single durable writer
  and add the version-5 table to the migration ledger for existing databases.

Transaction A requires the dedicated trusted proof row to match the predecessor claim and evidence digests, with no outbound intent for that attempt. The attempt state alone cannot authorize a retry.
