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
(`tests/unit/test_v1_recovery_journal_admission.py` and
`tests/unit/test_v1_host_recovery.py`), including a real SQLite journal read and
a real protected-checkpoint host entry. Engine wiring, provider reconciliation,
restore fencing and recovery-run dispatch are not part of this module.

## Trust boundary

| Input | Required source |
| --- | --- |
| `snapshot` | `read_effect_recovery_evidence` over the authenticated principal and exact owner/tenant/run scope. It has already verified every stored digest and the completeness of each attempt series. |
| `checkpoint` | The row returned by the authenticated checkpoint read. |
| `retained` | Canonical metadata written with the checkpoint digest. |
| `authority` | The host's current verified definition, policy and authority epoch. |
| `approvals` | Current explicit decisions read by the host-owned current-evidence reader for exactly this owner/tenant/run/task scope. The snapshot's grants are **not** used, and a request has no field to assert one. |
| `retained_evidence` | The current set of references the host-owned reader confirms the trusted store still holds for the same scope. |
| `reconciliations` | Exact settlement evidence read by the host-owned reader at the sampled authority epoch. The model carries no trust flag: source enums and digests are caller-writable, so this evidence is inert unless the separate verifier below attests it. |
| `reconciliation_authority` (keyword argument, never a request field) | A host-owned verifier that attests the exact canonical reconciliation digests, the exact journal snapshot digest, the owner/tenant/run/task scope and the current authority epoch. Absent, negative, raising or mismatched verdicts are refused. |
| `original_state` | The committed terminal state of the old run. |
| `new_run_id`, `allocation`, `now` | Caller-supplied new allocation, foreign clock is never read here. |

The request model has no `effects` field. Caller-supplied attempt
classifications cannot exist; the only way an unresolved attempt becomes
terminal is a fully-scoped `EffectReconciliation`, which is restricted to
`confirmed`, `partial` and `failed` and is applied only behind a host verdict.
The verifier is passed as a keyword argument to `propose_journal_recovery`, so a
deserializable `JournalRecoveryRequest` instance can never carry or grant
reconciliation authority. A request with no reconciliation evidence needs no
verifier, so ordinary callers are unaffected.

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
| `ACCEPTED` | `accepted` | `RecoveryUnresolvedEffectError` |
| `DISPATCH_UNSETTLED` | `unknown` | `RecoveryUnresolvedEffectError` |
| `UNKNOWN` | `unknown` | `RecoveryUnresolvedEffectError` |

`ACCEPTED` is a provider acknowledgment, not completion, and is kept distinct
from both `confirmed` and `unknown`. A redeemed or outbound attempt without a
receipt stays `unknown`. The mapping is checked at import time, so a new journal
class cannot silently default to recoverable.

## Reconciliation evidence

An attempt the snapshot classifies as `ACCEPTED`, `DISPATCH_UNSETTLED` or
`UNKNOWN` is the only thing an explicit `EffectReconciliation` may settle. The
request has a bounded `reconciliations` tuple; each entry names one exact
persisted attempt
(`owner/tenant/run/task/effect`, `attempt_id`, `attempt_sequence`, `claim_digest`)
and carries:

- a `source` of `provider_receipt`, `deterministic_external_id` or
  `human_review` — the three channels §13.3 permits;
- a `disposition` of `confirmed`, `partial` or `failed` only;
- a digest-only `evidence_digest`, both `observed_at` and `expires_at`.

Those fields are evidence, not authority. A caller can construct a
self-consistent reconciliation with any source and digest, so a well-formed
model (or a digest-shaped string) never grants trust. Whenever `reconciliations`
is non-empty the seam first requires the host-owned `reconciliation_authority`
and refuses with `RecoveryAttestationError` when:

1. the authority is absent;
2. the authority raises or returns a negative (`None`) verdict;
3. the verdict echoes a different snapshot digest, owner/tenant/run/task scope,
   authority epoch, or set of canonical reconciliation digests.

The verdict (`RecoveryReconciliationAttestation`) must echo exactly what was
admitted. `recovery_journal_snapshot_digest` is the canonical, versioned digest
over every persisted scope, effect, attempt, grant and lease field, so changing
any snapshot fact invalidates a prior verdict.

Only after that verdict does `_require_reconciliation` enforce, in order:

1. `RecoveryScopeDeniedError` — the reconciliation names another owner, tenant,
   run, task or effect than the persisted binding.
2. `RecoveryReconciliationError` — the reconciliation does not match the
   persisted attempt identity, targets an attempt that is already settled or
   that never persisted an outbound intent (`CLAIM_UNRESOLVED`), was observed
   before the attempt was issued, was observed after the trusted admission
   clock, or has expired.

A reconciliation therefore cannot claim proven non-dispatch (only the trusted
executor's pre-dispatch proof can), cannot relabel a resolved receipt, cannot
reconcile a claim that never crossed the network boundary, and cannot be replayed
against the same attempt twice. It settles the *evidence*, never a retry right:
the proposal exposes no retry authority and still requires a fresh scoped
lifecycle read, current authority and admission CAS.

Settled attempts contribute `effect-reconciliation:sha256:<digest>` to the
merged evidence set, so a checkpoint that requires exactly the retained
provider/human decision is satisfied by the same evidence that settled the
attempt.

## Evidence references

A resolved attempt contributes one opaque reference derived from the joined
verified snapshot:

- `effect-receipt:sha256:<receipt digest>` for confirmed, partial and failed
  settlements;
- `effect-predispatch:sha256:<proof digest>` for a trusted pre-dispatch
  non-dispatch.

Those references are merged with the host reader's current
`retained_evidence`; raw provider payloads, arguments and credentials are never
present. Required checkpoint evidence that the host reader does not name still
produces `RecoveryUserInputRequired`, as does a pending approval.

## Grants are not permits

Snapshot grant rows describe what the old run recorded. They are scope-checked
but never turned into approvals for the proposal. `proposal.approvals` is
populated only from the current explicit `ApprovalEvidence` read by the
host-owned current-evidence source, which `propose_recovery` then validates
against the retained approval's exact scope digest and expiry. A `GRANTED`
unconsumed row in the snapshot therefore produces a hold when the host reads no
current decision, and a current `DENIED` decision denies recovery regardless of
the snapshot row.

## Host-composed entry

`LocalHost.compose_recovery(...)` binds one `LocalHostRecovery` to an open
host; `LocalHost.propose_recovery(request)` is the entry an embedding
application calls. Composition is a host act, performed exactly once, and every
member is a live capability rather than a string or mapping:

| Member | Required source |
| --- | --- |
| `checkpoints` | A `LocalCheckpointRuntime` bound to *this* host's storage instance and principal. Its new `read_committed` returns the committed checkpoint row plus the verified retained document. |
| `lifecycle` | `RecoveryRunLifecyclePort.read_run_state`, a committed, principal-scoped read of the old run's state. |
| `evidence` | `RecoveryJournalEvidencePort.read_recovery_evidence`, a local, bounded adapter over `read_effect_recovery_evidence` for one exact owner/tenant/run scope. |
| `authority` | `RecoveryAuthoritySource.sample`, returning one fresh `TrustedRecoveryAuthority` (current definition id/digest, current policy ref/digest, epoch and clock). |
| `current_evidence` | Optional `RecoveryCurrentEvidenceSource.read_current_evidence`, a local, bounded host reader that returns `TrustedRecoveryEvidence` for exactly one owner/tenant/run/task scope at the epoch sampled for this admission. Without it the entry binds a host-owned empty reader, so approvals and settlements fail closed. |
| `reconciliation_authority` | Optional host verifier, forwarded unchanged to `propose_journal_recovery`. |

`LocalHostRecoveryRequest` carries only caller choices: the exact committed
checkpoint being recovered, the identifier and explicit budget of the new run.
It has no `snapshot`, `checkpoint`, `retained`, `authority`, `original_state`,
`now`, `principal`, `approvals`, `retained_evidence` or `reconciliations` field,
so a deserialized request can neither substitute a lifecycle view, a clock or a
journal snapshot nor fabricate an approval or settlement. A request that reuses
the original run identifier is rejected by the model itself.

The entry reads the committed lifecycle state, the exact scoped checkpoint and
the journal snapshot, samples the clock and authority, then asks the
current-evidence reader for approvals, references and settlements at that
sampled epoch. It samples again after the async read and refuses drift before
using the latest clock for admission. Current evidence naming another scope is refused with
`HostRecoveryEvidenceError`, and evidence naming another authority epoch is
refused with `RecoveryPolicyDriftError`. The host liveness probe is checked
after those async reads, so a host that began closing mid-admission refuses
with `LocalHostClosedError` instead of returning a proposal. An unreadable
lifecycle, checkpoint, journal or current-evidence input raises
`HostRecoveryEvidenceError`.

The entry refuses, without producing a proposal and without writing anything,
when the host is closed, in memory mode, opened without durable effect support,
already composed, given a checkpoint reader bound to another storage instance
or principal, or when the lifecycle read, the checkpoint read or the journal
read cannot be completed (`HostRecoveryEvidenceError` for an unreadable trusted
input). Recovery policy — terminal-but-not-completed source state, definition
and policy drift, unresolved effects, bounded allocation and pending approvals
— is applied by the shared admission contract, so the host entry adds no second
rule.

`read_committed` exists because recovery cannot know the retained boundary state
before reading the document, and the live run has usually settled to a terminal
state after the checkpoint was written. The expected boundary state is taken
from the digest-covered metadata; the boundary then re-reads the protected bytes
and verifies the committed digest, scope, locator, state version and cursor. The
committed checkpoint row and the retained document returned to a proposal are
therefore both verified facts, not caller assertions.

The returned proposal is still only a linked plan: `reopens_original` is false,
the old run keeps its terminal state and version, no new run row is written and
repeated admission of the same request yields the same proposal digest.

## Remaining obligations

This module intentionally does not:

- create the recovery run, restore state or advance a cursor;
- query a provider, obtain a human decision, retry, compensate or otherwise
  reconcile an effect itself — it only applies exact evidence the host already
  holds;
- provide a production `RecoveryCurrentEvidenceSource`. The protocol fixes only
  the contract; no concrete store in this repository reads current approvals,
  retained references and settlement evidence for one exact scope today. Until
  an embedding application injects one through `compose_recovery`, the entry
  binds a host-owned empty reader, so every checkpoint that needs a current
  approval or a reconciliation holds rather than being fabricated. Injecting a
  reader is therefore the only supported composition; there is no
  request-supplied or process-global fallback;
- provide a production `RecoveryReconciliationAuthority`. The protocol fixes
  only the contract; the host must implement provider/human verification, live
  epoch sampling and mapping of trusted retained evidence into
  `EffectReconciliation`. Until that composition exists, a real deployment has
  no verifier and every reconciliation request fails closed;
- convert storage-lane retained evidence (`RetainedEffectOutcome`) into
  `EffectReconciliation`: that adapter is not implemented yet, so until it
  exists the host must construct the reconciliation from its own trusted source;
- obtain or provision approval/retry authority for the new run;
- change the journal schema or the main writer;
- replace the required fresh lifecycle read and admission CAS;
- provide a production `RecoveryJournalEvidencePort`. `SQLiteEffectJournal` and
  `SQLiteStorage` expose no public, scoped call that runs
  `read_effect_recovery_evidence` on a bounded reader connection, so the host
  cannot currently serve journal evidence from the storage it owns. Until that
  read port exists, `compose_recovery` is only usable when trusted embedding
  code supplies an adapter over its own durable journal, and a host with no such
  adapter fails closed with `LocalHostRecoveryUnavailableError`;
- provide a production `RecoveryRunLifecyclePort`. The local adapter reads
  `run_state` only through a private helper, so a committed local run state is
  not reachable through a public port today; the Postgres client's `get_run` is
  the only public equivalent;
- let `LocalHost.open` configure the artifact root and artifact clock. It
  forwards neither today, so a checkpoint-capable storage must be opened
  directly and handed to `LocalHost` before `compose_recovery` can accept a
  verified checkpoint reader. Adding that passthrough is a host-lane change;
- create the new run, restore state or admit the proposal.

Those remain separate integration obligations.
