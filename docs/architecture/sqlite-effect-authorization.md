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

`authorize_effect_attempt(connection, principal=..., request=..., invocation_id=...,
claim_id=..., sample_authority=...)` performs the whole commit on a
caller-supplied `sqlite3.Connection` and returns the committed
`AuthorizeAttemptReceipt` only after `COMMIT`.

`sample_authority` is a host-local, bounded callable that returns
`TrustedAuthority(now, policy_version, authority_epoch)` from the host's own
clock and live policy state. Transaction A calls it after `BEGIN IMMEDIATE`
acquires the write lock, so a snapshot taken before lock contention cannot be
aged past an approval or lease expiry. The request's `authorized_at` is kept in
the canonical request digest for audit, but it is never trusted for expiry: a
value ahead of the sampled clock is refused, and a back-dated value cannot
revive an expired approval or lease or a stale policy version.

The trusted `GrantProposal` is also the authority for *what* may be dispatched:
`LogicalEffect.target` must equal `GrantProposal.resource`, and
`LogicalEffect.operation` must equal `canonical_operation(proposal)`, which is
the proposal's `tool_name` verbatim. There is no enum, alias or caller-input
translation, so an effect can never name a different resource or a neighbouring
operation (for example a send-like name when the approved tool creates a draft).

## Transaction contents

All statements run inside one `BEGIN IMMEDIATE` transaction:

1. **Principal binding.** The authenticated `Principal.owner_id` and
   `tenant_id` must equal the owner/tenant of the request's `EffectBinding`.
   Foreign or mismatched principals are denied before any read.
2. **Exact proposal binding.** `LogicalEffect.target` must equal
   `GrantProposal.resource` and `LogicalEffect.operation` must equal
   `canonical_operation(proposal)` (the proposal's `tool_name` verbatim). A
   mismatched or translated target/operation is denied before the write
   transaction starts, so no approval is consumed and no outbound intent can
   ever be built from it.
3. **Trusted authority.** `sample_authority()` is called under the write lock
   and returns the host clock plus live policy version and authority epoch. A
   request `authorized_at` ahead of the sampled clock is denied; the binding's
   `policy_version` / `authority_epoch` must equal the sampled values. Any
   stale authority is denied.
4. **Live lease fence.** `effect_journal_lease` must hold a row for
   `(owner_id, run_id)` whose tenant, holder, fence token and expiry exactly
   match the request's `LeaseFence`, whose policy version and authority epoch
   equal the sampled values, and whose fence is not expired as of the sampled
   clock. A stale persisted lease is refused, even when the caller back-dates
   `authorized_at`.
5. **Effect scope and version.** The stored effect digest (which covers owner,
   tenant, run, task, account, policy version and authority epoch), state,
   attempt sequence and record version must match the request. A new effect
   requires `PROPOSED`, sequence 0 and `expected_version == 0`.
6. **Approval binding and debit.** The persisted approval must bind the same
   owner/tenant, `run_id`/`task_id`, immutable proposal digest (which includes
   the account), policy version, authority epoch and an unexpired `expires_at`
   (against the sampled clock, never `authorized_at`). A first attempt consumes
   one `GRANTED` approval with the expected version (`state -> CONSUMED`,
   `version + 1`) and records the effect, the **actual `invocation_id`** that
   consumed it and the sampled consume time. A consumed approval is never
   returned to `GRANTED` and is never replayed.
7. **Retry basis.** A retry does not debit again: it requires the same approval
   to have been consumed by this effect, the immediately preceding attempt to
   carry durable `PRE_DISPATCH_FAILED` settlement evidence, and the request's
   retry authority to match the original authority persisted in
   `effect_journal_retry_authority`. A caller-inflated budget, a still-issued
   claim or an unsettled attempt is refused.
8. **Original retry grant.** The optional `original_retry_grant` argument is
   the only way a retry budget enters the journal. It is a host/boundary seam:
   the runtime authenticates the original approved grant outside the journal,
   and transaction A accepts it **only on the first attempt**. Under the same
   write lock it must name the exact owner/tenant/effect scope, bind the
   immutable proposal digest and the live policy version, sit inside the
   contract's attempt ceiling and expire after the sampled clock but no later
   than the persisted approval expiry. It is then inserted once, in the same
   commit as the first approval debit and attempt, so an approval rollback
   removes the grant too. A grant presented on a later attempt (late) or one
   that is stale, mismatched, expired, outliving the approval or already
   recorded is refused, and a retry can never widen or replace it.
9. **Effect and attempt.** The logical effect becomes `AUTHORIZED` with the new
   attempt sequence and `version + 1`. The attempt row stores the claim id,
   claim digest, proposal digest, claim/fence timestamps, approval reference and
   the canonical authorization digest. Every persisted timestamp
   (`created_at`, `updated_at`, `recorded_at`, claim `issued_at`) comes from the
   sampled clock, while the caller-authored `authorized_at` remains inside the
   request digest used as authorization evidence.
10. **Claim derivation check.** The claim is derived from the trusted
   `invocation_id`/`claim_id` plus request fields and bounded by the persisted
   approval expiry, then read back from the attempt row and compared
   field-by-field and by digest. Any mismatch aborts the transaction.
11. **Authorization event.** One `effect.authorized` event is appended with the
    next `(owner_id, run_id)` sequence and the authorization digest as evidence.

`COMMIT` returns the receipt. Any exception rolls back the approval update,
effect insert/update, attempt row and event together.

## Persisted metadata

Six private tables are created by `ensure_effect_journal_schema` (idempotent,
requires an idle connection; transaction A introduced them at schema version 2,
and transactions B, C and the pre-dispatch proof extend the same schema to
version 6):

| Table | Contents |
|---|---|
| `effect_journal_effect` | Stable effect identity, binding digests, target, operation, state, attempt sequence, record version |
| `effect_journal_attempt` | Invocation/claim IDs, claim digest, proposal digest, fence metadata, approval reference, authorization digest, optional settlement evidence |
| `effect_journal_approval` | Host-provisioned approvals, their exact proposal/run/task/policy/epoch binding and single consumption |
| `effect_journal_lease` | Host-provided live fence snapshot per `(owner, run)` with policy/epoch stamp |
| `effect_journal_retry_authority` | Host-verified original bounded retry authority per effect, written once by transaction A with the first authorization |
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
- The authority sample is taken inside the write transaction; persisted
  timestamps and the claim issuance time equal the sampled clock, while the
  caller-authored `authorized_at` stays in the request digest used as evidence.
- A caller time ahead of the sampled clock is refused. A back-dated
  `authorized_at` cannot revive an expired approval, an expired lease fence or a
  stale live policy.
- A logical effect whose target differs from the proposal resource, or whose
  operation is any translated/aliased name instead of the proposal's exact
  `tool_name`, is refused before any approval is consumed.
- Owner or tenant mismatch, stale live authority epoch or policy, stale lease
  epoch, lease fence mismatch, expired approval, approval bound to another
  run/task/proposal/account, stale attempt version, and consumed-approval replay
  are refused without changing committed state.
- An injected failure on the event insert rolls back the approval debit and all
  journal rows; retrying after removing the fault succeeds with the same
  approval.
- A retry is refused while the predecessor attempt is still `CLAIMED`, and
  refused when the caller's retry authority does not match the persisted
  original authority. Only a durable `PRE_DISPATCH_FAILED` predecessor with
  matching original authority permits the next attempt, which consumes no
  second approval, advances the effect sequence and version, and appends a
  second event.
- The first authorization can persist a host-verified original retry grant
  atomically with the approval debit; the stored digest, policy version,
  ceiling and expiry equal the grant. An expired, stale-policy, foreign-scope,
  wrong-digest or approval-outliving grant is refused with no debit, and an
  injected grant-insert failure rolls back the approval and every journal row.
- An effect authorized without a grant can never retry (even after a proven
  non-dispatch), a grant present without a `PRE_DISPATCH_FAILED` proof cannot
  retry, and a grant presented on a retry is refused without widening or
  replacing the persisted row. The persisted grant alone admits exactly one
  bounded retry that reuses the original approval invocation.
- Invocation/claim identifier reuse conflicts via owner-scoped uniqueness.
- A child journal row presenting a different tenant than its effect fails the
  composite foreign key.
- Two independent SQLite connections racing for the same approval produce
  exactly one committed authorization; the loser conflicts and the approval is
  consumed once.

## Deliberately out of scope

- Transaction B (claim redemption and outbound intent), transaction C (receipt
  settlement), reconciliation and recovery.
- Approval and lease minting: the host provisions `effect_journal_approval` and
  `effect_journal_lease` from its own subsystems. This module never invents an
  approval or a lease. Retry authority is likewise minted outside the journal:
  transaction A only persists a grant the host has already authenticated, once,
  with the first authorization, and never derives one from a retry request.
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
- The runtime trust source must authenticate the original retry grant (who
  mints it, what approves it and when it may be passed) before calling
  transaction A; the journal only refuses anything that is not exact and
  bounded.

When an original retry grant is present, the attempt and authorization event carry a shared digest covering both the canonical request and the scoped retry grant.
