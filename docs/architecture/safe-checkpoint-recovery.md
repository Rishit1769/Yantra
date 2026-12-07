# Safe Checkpoint and Recovery Admission

dream_build.md 13.1 requires recovery to load a committed safe checkpoint,
validate the definition, policy and owner, inspect unresolved external attempts,
reconcile or mark the outcome unknown, and resume from observations with
remaining budget. 13.2 adds that an expired or revoked approval never
dispatches, and that a terminal failed/unknown run is never reopened: a new
recovery attempt links to it and carries explicitly allocated budget.

`yantra.runtime.recovery` implements the declarative half of that flow. It is
pure: it opens no storage, starts no provider or tool, writes no schema and
never dispatches. It compares one persisted
[`TransitionCheckpoint`](persistence-transition-contract.md) with canonical
retained metadata and returns either a linked `RecoveryProposal` or a typed
refusal.

Status: implemented and unit-tested (`tests/unit/test_v1_safe_recovery.py`).
Restoration of state, automatic approval replay, provider reconciliation
implementation, checkpoint emission by the engine and new-run dispatch are not
part of this module.

## Trust sources

The caller supplies every input; the module never infers one. Documented sources:

| Input | Trusted source |
| --- | --- |
| `checkpoint` | The row returned by `HostStorage.get_checkpoint` bound to the authenticated `Principal`. A checkpoint from another principal or session cannot be read. |
| `retained` | Canonical `RetainedCheckpoint` metadata written by the committing transition writer in the same atomic commit that stored the checkpoint digest. It is derived from persisted facts, never from model output. |
| `authority` | The host's verified current definition, policy identity and authority epoch (the same authority the runtime uses at admission). |
| `approvals` | The approval journal's current decision for each required approval, including its exact scope digest and expiry. |
| `effects` | Reconciled attempt outcomes from the trusted effect executor, provider receipts/idempotency evidence, or explicit human review. An unreconciled attempt is `accepted`, `unknown` or `unreconciled`, never assumed successful. |
| `retained_evidence` | The set of opaque references the trusted store still retains. A required reference absent from it means the evidence is gone. |
| `original_state` | The committed run state read from persistence. |

Model output, prompt text, tool arguments and credentials are never accepted as
evidence. The checkpoint contract has no field for them.

## Retained checkpoint metadata

`RetainedCheckpoint` is immutable (`extra="forbid"`, `frozen=True`) and bounded:

- owner, tenant, session, run and task identifiers;
- the nonterminal run state, committed `state_version` and `event_cursor`;
- immutable definition identity and SHA-256 digest;
- policy reference and SHA-256 digest;
- an optional scheme-prefixed `state_ref` matching the persisted checkpoint;
- up to 256 permitted observation references (`event`, `artifact`, `receipt`,
  `observation`, `memory`), each an opaque scheme-prefixed reference with an
  optional digest — never the referenced content;
- up to 256 required evidence references, which must be a subset of the
  permitted observations;
- up to 64 approval records with exact scope digest, status and expiry;
- the remaining budget: `ResourceVector` plus optional token and USD terms;
- the commit instant, normalized to UTC.

There is deliberately no field for a partial model stream, message history,
tool arguments, secret values or provider payloads. Constructing one with such
a field is a validation error, so an in-flight model call can never be recorded
as completed content.

`metadata_digest` is the SHA-256 digest over the canonical JSON encoding of the
whole document under `yantra.safe-checkpoint.v1`. Every committing writer must
store exactly this value as the persisted checkpoint `digest`; anything else is
treated as tampering.

## Admission

`propose_recovery(request) -> RecoveryProposal` evaluates in this fixed order.
All refusals are typed errors carrying a stable `code`.

1. `RecoveryScopeDeniedError` — the owner/tenant does not match the
   authenticated principal, or the checkpoint belongs to another run or has a
   different checkpoint identifier.
2. `RecoveryCheckpointIntegrityError` — persisted `state_version`,
   `event_cursor`, `state_ref` or `digest` disagrees with the canonical retained
   metadata.
3. `RecoveryCheckpointStateError` — the original run is still active (fence and
   stop it first) or already completed (nothing to recover). Terminal failed,
   cancelled, budget-exhausted, deadline-exceeded and outcome-unknown runs are
   recoverable.
4. `RecoveryDefinitionDriftError` — the retained definition identity or digest
   is no longer the verified current definition.
5. `RecoveryPolicyDriftError` — the retained policy reference or digest is no
   longer the current verified policy.
6. `RecoveryUnresolvedEffectError` — any external attempt is `accepted`,
   `unknown` or `unreconciled`. The error lists the attempt identifiers;
   recovery never guesses at an in-flight effect and never treats a provider
   acknowledgment as completion.
7. `RecoveryApprovalError` — a required approval is expired (including an
   unexpired record whose `expires_at` is at or before the supplied clock),
   revoked, consumed, or recorded against a different scope digest.
8. `RecoveryBudgetError` — the allocation is empty, exceeds the retained
   remaining budget in a known dimension, or requests a dimension whose
   remaining term was not retained.
9. `RecoveryUserInputRequired` — a hold, not a denial: a required approval is
   still pending, a reconciled attempt's receipt is missing from retained
   evidence, or a required evidence reference is no longer retained. The
   `missing` tuple is sorted and stable.

Consumed approvals are never replayed and pending approvals are never
auto-granted: both require a fresh trusted decision. A hold can be retried once
the named inputs exist; a denial needs corrected evidence.

## Budget and linkage

The proposal always names an explicit new `new_run_id`. It must differ from the
original run; passing the original identifier is rejected at construction. The
proposal records `original_run_id`, `reopens_original=False` and the checkpoint
cursor and version, so the new run links to the evidence without reopening the
original.

`allocation` must be positive and fit within the retained remaining budget.
`unverified` terms fail closed: a positive allocation for a dimension whose
remaining amount was not retained is denied rather than treated as unlimited.
`remaining_after_allocation` is the exact remainder the new run may spend.

Observation references that the store no longer retains are reported in
`unavailable_observations` and excluded from the proposal; every required
reference must be retained for admission to succeed. `proposal_digest` is a
canonical digest a caller can bind to the new-run request or idempotency key.

## Non-goals

- Restoring run state, messages or tool results from the checkpoint.
- Automatically replaying or re-granting approvals.
- Querying a provider, compensating an effect or re-executing it. The pure API
  accepts reconciliation evidence a trusted host already obtained; it never
  fetches it. `EffectReconciliation` carries no caller trust flag: a
  self-consistent model is evidence only, and the journal seam applies one only
  when a separate host-owned verifier attests the exact snapshot, scope,
  authority epoch and reconciliation digests.
- New persistent schema or changes to `TransitionCheckpoint`.
- Engine/`LocalHost` wiring or dispatching the proposed run.
- Returning raw model buffers or secrets as observations.

## Related

- [Persistence transition contract](persistence-transition-contract.md) — the
  atomic transition, checkpoint and idempotency rules this metadata extends.
- [Local host persistence](local-host-persistence.md) — the principal-bound
  host surface that supplies the persisted checkpoint.
- [Execution lifecycle](execution-lifecycle.md) and
  [state machine](state-machine.md) — run states and terminal semantics.
- [Effect journal](effect-journal-contract.md) — attempt and receipt states
  that a reconciled effect outcome must reflect.

The checkpoint digest binds its authority epoch. The host must supply the complete attempt evidence set, with an explicit empty tuple when the journal confirms there are no attempts. Each attempt carries the same owner, tenant and original run. Every resolved attempt requires a retained evidence reference, including proof that no external request occurred.
