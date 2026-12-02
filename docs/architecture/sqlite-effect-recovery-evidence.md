# SQLite effect recovery evidence

Status: implemented and tested on local SQLite fixture databases.
Reconciliation, recovery-run admission, restore fencing, provider lookup and
runtime wiring are not implemented.

`read_effect_recovery_evidence(connection, principal=..., scope=...)` in
`yantra.storage.effect_sql` reads one complete, bounded, owner/tenant/run-scoped
snapshot of the effect journal for a recovery decision. It is the read-only
companion of the four journal commits documented in
[sqlite effect authorization](sqlite-effect-authorization.md),
[sqlite effect redemption](sqlite-effect-redemption.md),
[sqlite effect settlement](sqlite-effect-settlement.md) and
[sqlite effect pre-dispatch revocation](sqlite-effect-predispatch.md); the
request/receipt shapes live in
[effect journal contracts](effect-journal-contract.md).

dream_build.md 13.1 requires recovery to inspect unresolved external attempts
and reconcile or mark them unknown before resuming, and 13.2/13.4 require a
crash between claim redemption and socket dispatch to be treated as unknown
unless the executor can prove no external request occurred. This snapshot
supplies that evidence; it performs no reconciliation and dispatches nothing.

## Read boundary

The read runs inside one `BEGIN` (deferred) transaction on an idle
caller-supplied `sqlite3.Connection`. Every query therefore observes a single
consistent SQLite snapshot: a writer committing between two of the queries can
never produce a partly old, partly new evidence set. The read:

- never upgrades to a write lock, never mutates a row and never samples a
  clock;
- never contacts a provider, never replays a claim and never re-admits work;
- raises `EffectJournalRecoveryError` if the connection is already in a
  transaction, if a statement fails, or if the scope is internally
  inconsistent;
- returns `EffectJournalDenied` when the authenticated `Principal` owner/tenant
  does not own the explicit `RecoveryEffectScope`.

A returned snapshot is always complete for its scope: an empty snapshot means
the journal confirmed no evidence for this exact owner, tenant and run. A
failed, interrupted, unreadable or over-limit read raises instead, so recovery
must treat every exception as "recovery unavailable" and never as "nothing
happened".

## Scope and bounds

`RecoveryEffectScope(owner_id, tenant_id, run_id)` is explicit and must match
the authenticated principal's owner and tenant. Queries filter on all three
identities, so one tenant cannot observe another tenant's effects, approvals or
lease even when a run identifier collides.

| Evidence | Bound | Constant |
| --- | --- | --- |
| logical effects per run | 256 | `RECOVERY_EVIDENCE_MAX_EFFECTS` |
| approvals per run | 64 | `RECOVERY_EVIDENCE_MAX_APPROVALS` |
| attempts per effect | 8 (`MAX_EFFECT_ATTEMPTS`) | contract constant |

Each query retrieves at most one row more than its bound. Exceeding the bound
raises `EffectJournalRecoveryError` instead of returning a truncated snapshot,
because a partial evidence set could make an unresolved effect look finalized.
Rows are ordered deterministically: effects by `(created_at, effect_id)`,
attempts by sequence, per-attempt evidence by sequence.

## What the snapshot contains

`RecoveryJournalSnapshot` carries `scope`, `effects`, `grants` and `lease`, plus
the derived `attempts`, `awaiting_dispatch`, `unresolved_attempts` and
`requires_reconciliation` views.

- `RecoveryEffectEvidence` — effect id, exact rebuilt `EffectBinding`, effect
  state, version, proposal digest and the ordered attempts.
- `RecoveryAttemptEvidence` — invocation, attempt state, derived claim state,
  claim digest, approval id/version, claim issue and expiry instants, lease
  fence, classification and, when committed, the rebuilt `OutboundIntent`,
  `EffectEvidence` pre-dispatch proof and `SettlementReceipt`.
- `RecoveryGrantEvidence` — every approval row granted against the exact run:
  state, version, proposal/policy/epoch, argument, authorization and preview
  digests, consumption time. A `GRANTED` row with no `consumed_at` is the
  before-A boundary (`awaits_dispatch`).
- `RecoveryLeaseEvidence` — the persisted `(owner, tenant, run)` fence row.
  Expiry is reported, not judged: the caller compares it with its own trusted
  clock.

Only typed identifiers, states, instants and SHA-256 digests are returned. The
preview, tool arguments, provider payloads and credential values are never
stored by the journal, so they cannot leak through this read.

## Integrity checks

Every stored digest is re-derived from the persisted metadata, so a restored,
truncated or hand-edited database fails closed rather than looking recoverable:

- the effect binding digest and effect digest must match their columns;
- each attempt's `DispatchClaim` is rebuilt from its columns and its digest
  must match `claim_digest`;
- the outbound intent digest must match, and its claim digest, invocation and
  attempt must be the attempt's;
- the settlement receipt digest must match its settlement and observation
  columns;
- a settlement without its observation row, an observation without its
  settlement, or evidence for an attempt that does not exist is rejected;
- the effect row and its attempt series must agree: exactly attempts `1..n`
  with `n = current_attempt_sequence`, and an effect state that the current
  attempt's evidence can actually produce.

Rows that the four commits cannot produce are integrity failures, not
recoverable states: a redeemed attempt without committed outbound intent, a
claimed attempt carrying dispatch evidence, a `pre_dispatch_failed` attempt
without its trusted proof, or a settlement recorded for an attempt that never
recorded its receipt.

## Conservative classification

`RecoveryAttemptEvidenceClass` maps each verified attempt join as follows. The
journal stores no separate claim row, so the claim state is derived: `ISSUED`
for a still-claimable attempt, `REVOKED` for proven non-dispatch and `REDEEMED`
once redemption committed.

| Crash boundary | Persisted evidence | Classification | Resolved |
| --- | --- | --- | --- |
| before A | granted approval, no attempt | `awaits_dispatch` grant | n/a |
| after A before B | `claimed`, no intent, no proof | `claim_unresolved` | no |
| after proven non-dispatch | `pre_dispatch_failed` + trusted proof | `no_external_request` | yes |
| during B / after redemption | `redeemed`, committed intent | `dispatch_unsettled` | no |
| after C, accepted receipt | receipt `accepted` | `accepted` | no |
| after C, confirmed receipt | receipt `confirmed` | `confirmed` | yes |
| after C, partial receipt | receipt `partial` | `partial` | yes |
| after C, failed receipt | receipt `failed` | `failed` | yes |
| after C, unknown receipt | receipt `unknown` | `unknown` | no |
| explicitly unknown attempt | `unknown`, no receipt | `unknown` | no |

`is_resolved` is true only for `no_external_request`, `confirmed`, `partial`
and `failed`. `requires_reconciliation` is true for `accepted`,
`dispatch_unsettled` and `unknown`; an `accepted` receipt is provider
acknowledgment only, never verified completion. `claim_unresolved` is neither:
a claim is not permission, so the host must obtain dedicated non-dispatch proof
before a bounded retry, and otherwise treat the attempt as unknown. No attempt
is ever relabelled from this snapshot, and no snapshot permits automatic
replay.

## Relationship to the recovery gate

`yantra.runtime.recovery.propose_recovery` requires an explicit
`EffectAttemptEvidence` per attempt and refuses while any attempt is unknown or
unreconciled. This module does not build that record: mapping the snapshot
(stable attempt identity, owner/tenant/run, classification, evidence digest) to
a retained evidence reference and the recovery proposal remains a runtime
obligation. A proven non-dispatch attempt already carries the evidence needed
for `no_external_request`; an `accepted` or `dispatch_unsettled` attempt must
first be resolved from provider receipts, idempotency lookups or human review.

## Deliberately out of scope

- Provider reconciliation, compensation and human review.
- Recovery-run allocation, checkpoint restoration and restore fencing.
- Any write, claim replay, approval re-consumption or automatic retry.
- Journal migrations, the database writer pool and Prisma/PostgreSQL parity.
- Judging lease, approval or claim expiry against a trusted clock.

## Tests

`tests/unit/test_v1_effect_recovery_evidence.py` covers owner/tenant/run
scoping, complete and ordered retrieval, the effect/approval/attempt bounds,
each crash-boundary classification, accepted versus confirmed, and the refusal
of missing, tampered or contradictory evidence. It also asserts that the read
leaves every journal row, `total_changes` and the transaction state untouched.
