# SQLite effect authorization (transaction A)

Status: implemented and tested on local SQLite fixture databases. Transaction B,
transaction C, recovery and writer-pool integration are not implemented.

This document describes `yantra.storage.effect_sql`, the durable half of
transaction A from the approved specification (12.5, 13.4). It complements
[effect journal contracts](effect-journal-contract.md), which defines the
immutable request/receipt shapes this module persists.

## Purpose

Transaction A is the last commit before a consequential external call. It must
atomically consume one approval, record the logical effect and attempt, derive
and store the dispatch claim digest, and append the authorization event. The
network boundary is never inside this transaction, and a failure at any point
must leave no approval debit and no journal rows.

`authorize_effect_attempt(connection, principal=..., request=...,
invocation_id=..., claim_id=..., trusted=...)` performs the whole commit on a
caller-supplied `sqlite3.Connection` and returns the committed
`AuthorizeAttemptReceipt` only after `COMMIT`.

`trusted` is a `TrustedAuthority(now, policy_version, authority_epoch)` supplied
by the host from its own clock and live policy state. The request's
`authorized_at`, `policy_version` and `authority_epoch` are compared against
these trusted values, so a caller cannot back-date an expiry or claim an
obsolete epoch.

## Transaction contents

All statements run inside one `BEGIN IMMEDIATE` transaction:

1. **Principal binding.** The authenticated `Principal.owner_id` and
   `tenant_id` must equal the owner/tenant of the request's `EffectBinding`.
   Foreign or mismatched principals are denied before any read.
2. **Trusted authority.** `request.authorized_at` must equal the trusted host
   clock, and the binding's `policy_version` / `authority_epoch` must equal the
   live trusted values. Any drift or stale authority is denied.
3. **Live lease fence.** `effect_journal_lease` must hold a row for
   `(owner_id, run_id)` whose tenant, holder, fence token and expiry exactly
   match the request's `LeaseFence`, whose policy version and authority epoch
   equal the trusted values, and whose fence is not expired as of the trusted
   clock. A stale persisted lease is refused.
4. **Effect scope and version.** The stored effect digest (which covers owner,
   tenant, run, task, account, policy version and authority epoch), state,
   attempt sequence and record version must match the request. A new effect
   requires `PROPOSED`, sequence 0 and `expected_version == 0`.
5. **Approval binding and debit.** The persisted approval must bind the same
   owner/tenant, `run_id`/`task_id`, immutable proposal digest (which includes
   the account), policy version, authority epoch and an unexpired `expires_at`
   (against the trusted clock). A first attempt consumes one `GRANTED` approval
   with the expected version (`state -> CONSUMED`, `version + 1`) and records
   the effect, the **actual `invocation_id`** that consumed it and the trusted
   consume time. A consumed approval is never returned to `GRANTED` and is never
   replayed.
6. **Retry basis.** A retry does not debit again: it requires the same approval
   to have been consumed by this effect, the immediately preceding attempt to
   carry durable `PRE_DISPATCH_FAILED` settlement evidence, and the request's
   retry authority to match the original authority persisted in
   `effect_journal_retry_authority`. A caller-inflated budget, a still-issued
   claim or an unsettled attempt is refused.
7. **Effect and attempt.** The logical effect becomes `AUTHORIZED` with the new
   attempt sequence and `version + 1`. The attempt row stores the claim id,
   claim digest, proposal digest, claim/fence timestamps, approval reference and
   the canonical authorization digest.
8. **Claim derivation check.** The claim is derived from the trusted
   `invocation_id`/`claim_id` plus request fields and bounded by the persisted
   approval expiry, then read back from the attempt row and compared
   field-by-field and by digest. Any mismatch aborts the transaction.
9. **Authorization event.** One `effect.authorized` event is appended with the
   next `(owner_id, run_id)` sequence and the authorization digest as evidence.

`COMMIT` returns the receipt. Any exception rolls back the approval update,
effect insert/update, attempt row and event together.

## Persisted metadata

Six private tables are created by `ensure_effect_journal_schema` (idempotent,
requires an idle connection, schema version 2):

| Table | Contents |
|---|---|
| `effect_journal_effect` | Stable effect identity, binding digests, target, operation, state, attempt sequence, record version |
| `effect_journal_attempt` | Invocation/claim IDs, claim digest, proposal digest, fence metadata, approval reference, authorization digest, optional settlement evidence |
| `effect_journal_approval` | Host-provisioned approvals, their exact proposal/run/task/policy/epoch binding and single consumption |
| `effect_journal_lease` | Host-provided live fence snapshot per `(owner, run)` with policy/epoch stamp |
| `effect_journal_retry_authority` | Host-provided original bounded retry authority per effect |
| `effect_journal_event` | Ordered authorization evidence per `(owner, run)` |

The attempt and event tables reference the effect through a composite
`(owner_id, tenant_id, effect_id)` foreign key, so a child row cannot claim a
different tenant than the effect it points at. The retry-authority table uses
the same composite key.

Only typed metadata and canonical digests are stored. The raw claim object,
raw arguments and credential payloads are never persisted. Tests scan the
database file bytes to confirm the serialized claim and argument text are
absent.

## Guarantees verified by tests

- Successful authorization leaves exactly one authorized effect, one claimed
  attempt, one consumed approval and one ordered event, and the returned claim
  digest equals the persisted digest. The consumed approval records the actual
  invocation identifier, not the approval identifier.
- Owner or tenant mismatch, caller-authored clock drift, stale live authority
  epoch or policy, stale lease epoch, lease fence mismatch, expired approval,
  approval bound to another run/task/proposal/account, stale attempt version,
  and consumed-approval replay are refused without changing committed state.
- An injected failure on the event insert rolls back the approval debit and all
  journal rows; retrying after removing the fault succeeds with the same
  approval.
- A retry is refused while the predecessor attempt is still `CLAIMED`, and
  refused when the caller's retry authority does not match the persisted
  original authority. Only a durable `PRE_DISPATCH_FAILED` predecessor with
  matching original authority permits the next attempt, which consumes no
  second approval, advances the effect sequence and version, and appends a
  second event.
- Invocation/claim identifier reuse conflicts via owner-scoped uniqueness.
- A child journal row presenting a different tenant than its effect fails the
  composite foreign key.
- Two independent SQLite connections racing for the same approval produce
  exactly one committed authorization; the loser conflicts and the approval is
  consumed once.

## Deliberately out of scope

- Transaction B (claim redemption and outbound intent), transaction C (receipt
  settlement), reconciliation and recovery.
- Approval, lease and retry-authority minting: the host seeds
  `effect_journal_approval`, `effect_journal_lease` and
  `effect_journal_retry_authority` from its own subsystems. This module never
  invents a grant, a lease or a retry budget. The retry-authority row references
  an existing effect, so it is seeded after the first attempt commits and before
  any retry.
- The database writer pool, WAL/synchronous configuration and migration
  ledger. Callers supply an already configured connection (for example the
  foundation's single writer); integration follows when that foundation is
  committed.
- Connector dispatch, real external effects, deployment, retention and
  encryption.
- Windows verification. The tests run on macOS with local temporary databases
  only.

## Open obligations for later units

- Transaction B must atomically redeem the claim once, revalidate the current
  fence/policy/expiry, persist outbound intent, and never re-mint the claim.
- Transaction C must settle the receipt, attempt/effect state, event and batch
  cursor together, and distinguish accepted from confirmed and unknown. It is
  also what writes the durable `PRE_DISPATCH_FAILED` evidence that a later retry
  consumes.
- Recovery must classify claims redeemed without a receipt as unknown unless a
  trusted executor proves no external request occurred, and must never replay
  a consumed approval.
- Writer integration must route this function through the single durable writer
  and keep the fixture schema in the migration ledger.
