# Journal Snapshot to Recovery Admission

dream_build.md 13.1 requires recovery to inspect unresolved external attempts
and reconcile or classify each one before allocating a linked recovery run.
`yantra.runtime.recovery` already implements the pure admission decision, and
`read_effect_recovery_evidence` already returns a complete, bounded,
digest-verified journal snapshot. This module is the narrow trusted seam between
them.

`yantra.runtime.recovery_journal.propose_journal_recovery` accepts one
`JournalRecoveryRequest` and returns a `RecoveryProposal` or raises a typed
refusal. It is pure: it opens no connection, samples no clock, writes no schema,
performs no network query, never retries and never dispatches. A returned
proposal is still only a plan; the caller must perform a fresh scoped lifecycle
read and admission CAS before creating the new run.

Status: implemented and unit-tested
(`tests/unit/test_v1_recovery_journal_admission.py`), including a real SQLite
journal read. Engine wiring, provider reconciliation, restore fencing and
recovery-run dispatch are not part of this module.

## Trust boundary

| Input | Required source |
| --- | --- |
| `snapshot` | `read_effect_recovery_evidence` over the authenticated principal and exact owner/tenant/run scope. It has already verified every stored digest and the completeness of each attempt series. |
| `checkpoint` | The row returned by the authenticated checkpoint read. |
| `retained` | Canonical metadata written with the checkpoint digest. |
| `authority` | The host's current verified definition, policy and authority epoch. |
| `approvals` | The current explicit decision for each retained approval. The snapshot's grants are **not** used. |
| `retained_evidence` | The current set of references the trusted store still holds. |
| `original_state` | The committed terminal state of the old run. |
| `new_run_id`, `allocation`, `now` | Caller-supplied new allocation, foreign clock is never read here. |

The request model has no `effects` field. Caller-supplied attempt
classifications cannot exist, so no input can upgrade acceptance to completion
or turn an unsettled outbound attempt into a proven non-dispatch.

## Snapshot binding checks

1. `RecoveryScopeDeniedError` — the snapshot owner/tenant differs from the
   retained principal, the run differs from the checkpoint, an effect binding
   names another owner/tenant/run/task, a grant names another run/task, or the
   checkpoint identifier differs.
2. `RecoveryPolicyDriftError` — a persisted effect or the lease carries an
   authority epoch different from the retained checkpoint. Historical approval
   grants may carry older epochs; they are ignored rather than copied into the
   new run.
3. `RecoveryJournalEvidenceError` — the snapshot exceeds the bounded effect,
   approval, per-effect attempt or total attempt limits; repeats an effect,
   approval or invocation identifier; records an incomplete, non-contiguous or
   mismatched attempt series; joins an intent or receipt to the wrong claim; or
   labels an attempt with a class its committed evidence does not support.

The binder re-derives each attempt's class and claim state from the recorded
attempt state, outbound intent, receipt and pre-dispatch proof. A forged
snapshot cannot pass an `ACCEPTED` receipt as `CONFIRMED`, or a redeemed attempt
as a proven non-dispatch.

## Status mapping

Every journal class has one explicit recovery disposition:

| Journal class | Recovery disposition | Result |
| --- | --- | --- |
| `NO_EXTERNAL_REQUEST` | `no_external_request` | resolved |
| `CONFIRMED` | `confirmed` | resolved |
| `PARTIAL` | `partial` | resolved |
| `FAILED` | `failed` | resolved |
| `CLAIM_UNRESOLVED` | `unreconciled` | `RecoveryUnresolvedEffectError` |
| `ACCEPTED` | `unreconciled` | `RecoveryUnresolvedEffectError` |
| `DISPATCH_UNSETTLED` | `unknown` | `RecoveryUnresolvedEffectError` |
| `UNKNOWN` | `unknown` | `RecoveryUnresolvedEffectError` |

`ACCEPTED` is a provider acknowledgment, not completion. A redeemed or outbound
attempt without a receipt stays `unknown`. The mapping is checked at import
time, so a new journal class cannot silently default to recoverable.

## Evidence references

A resolved attempt contributes one opaque reference derived from the joined
verified snapshot:

- `effect-receipt:sha256:<receipt digest>` for confirmed, partial and failed
  settlements;
- `effect-predispatch:sha256:<proof digest>` for a trusted pre-dispatch
  non-dispatch.

Those references are merged with the caller's current `retained_evidence`; raw
provider payloads, arguments and credentials are never present. Required
checkpoint evidence that the caller does not name still produces
`RecoveryUserInputRequired`, as does a pending approval.

## Grants are not permits

Snapshot grant rows describe what the old run recorded. They are scope-checked
but never turned into approvals for the proposal. `proposal.approvals` is
populated only from current explicit `ApprovalEvidence` that
`propose_recovery` validates against the retained approval's exact scope digest
and expiry. A `GRANTED` unconsumed row in the snapshot therefore produces a hold
when no current decision is supplied, and a current `DENIED` decision denies
recovery regardless of the snapshot row.

## Remaining obligations

This module intentionally does not:

- create the recovery run, restore state or advance a cursor;
- retry, compensate, reconcile with a provider or contact any external service;
- obtain or provision approval/retry authority for the new run;
- change the journal schema or the main writer;
- replace the required fresh lifecycle read and admission CAS.

Those remain separate integration obligations.
