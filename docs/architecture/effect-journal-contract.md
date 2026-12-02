# Effect journal transaction contracts

Status: implemented and tested as fixture-only data contracts
(`yantra.storage.effect_contract`, specification 12.5 and 13.4). No storage
adapter, claim issuance or runtime dispatch is implemented by this module.
Durable SQLite/Prisma writers, live claim minting and engine integration remain
future work.

## Purpose

A consequential external action cannot be one database transaction: the network
call sits between two commits. The effect journal therefore splits the action
into three commits, and this module defines the immutable request/receipt
shapes each commit exchanges:

1. **Transaction A — authorize.** Revalidate the exact proposal, policy
   version, approval, lease fence and deadline; record the attempt; mint the
   single-use dispatch claim. `AuthorizeAttemptRequest` /
   `AuthorizeAttemptReceipt`.
2. **Transaction B — redeem.** Redeem the claim once against the current fence,
   expiry and policy, and persist outbound intent before crossing the external
   boundary. `RedeemClaimRequest` / `RedeemClaimReceipt`.
3. **Transaction C — settle.** Store the receipt, settle the attempt and
   logical effect, and advance the event/cursor. `SettleAttemptRequest` /
   `SettleAttemptReceipt`.

Each request carries a `TransactionKind` discriminator and a canonical digest;
the three shapes are not interchangeable and their digests differ even when
they reference the same attempt.

## Identity and bindings

- `EffectBinding` pins owner, tenant, run, task, account, policy version and
  authority epoch. It is written once and never rewritten by retries or
  recovery runs.
- `LogicalEffect.effect_id` is the stable logical effect ID; it survives retries
  and linked recovery runs. `LogicalEffect.digest()` is stable across equivalent
  construction and changes when a bound field changes.
- `EffectAttempt.invocation_id` is new for every external attempt, and
  `sequence` is bounded by `MAX_EFFECT_ATTEMPTS` (8). The same effect may have
  several attempts but only one effect identity.
- `DispatchClaim` binds the proposal digest, claim expiry, lease fence
  (holder, fence and expiry), effect, invocation and attempt sequence. Its
  `digest()` covers all of those fields.
- Transaction A rejects a principal that does not own the binding, a decision
  or logical effect whose policy version or proposal digest disagrees, a
  denied decision, an account mismatch, an expired fence or approval, a
  non-`GRANTED` approval (including `CONSUMED`), and retries without explicit
  bounded `RetryAuthority`.
- `LogicalEffect.target` must equal `GrantProposal.resource` and
  `LogicalEffect.operation` must equal `canonical_operation(proposal)` — the
  proposal's `tool_name` verbatim. Operations are never translated from caller
  input, an enum, or an alias table, so the approved tool and the persisted
  operation are byte-identical.

## Receipt evidence

`SettlementReceipt` combines one `ReceiptOutcome` with an `EffectEvidence` kind:

| Outcome | Permitted evidence | Meaning |
|---|---|---|
| `ACCEPTED` | `PROVIDER_ACKNOWLEDGED` | Provider acknowledged; completion is not verified. |
| `CONFIRMED` | `PROVIDER_CONFIRMED` | Provider evidence confirms completion. |
| `PARTIAL` | `PROVIDER_ACKNOWLEDGED` / `PROVIDER_CONFIRMED` | Some of the intended effect exists. |
| `FAILED` | `PRE_DISPATCH_FAILED` (trusted executor proof) / `PROVIDER_REJECTED` | No effect, or a definitive provider refusal. |
| `UNKNOWN` | `DISPATCH_UNCERTAIN` | Outcome cannot be proven; reconciliation required. |

Properties make the distinction explicit:

- `completion_confirmed` is true only for `CONFIRMED`.
- `needs_reconciliation` is true only for `UNKNOWN`.
- `permits_automatic_retry` is true only for `FAILED` with a trusted
  pre-dispatch proof, and even then only under a matching `RetryAuthority`.

An `UNKNOWN` receipt requires an `UncertaintyReason`. A `PRE_DISPATCH_FAILED`
evidence record requires `trusted_executor=True` and must not carry a provider
reference. Receipts, evidence and claims contain digests and bounded provider
references only — never raw arguments, payloads or credentials.

## Replay and conflict

`settlement_is_exact_replay(committed, incoming)` returns `True` only for a
byte-identical receipt digest for the same effect/invocation/attempt. Replaying
transaction C then returns the committed result without repeating the effect.
A different settlement for the same attempt raises `SettlementConflict`;
receipts for different attempts raise `EffectContractError`.

## Fail-closed transitions

Transition predicates cover logical effects, attempts, approvals and claims:

- Effect: `PROPOSED -> AUTHORIZED -> IN_PROGRESS -> ACCEPTED/CONFIRMED/
  PARTIAL/FAILED/UNKNOWN`; `ACCEPTED` may later become `CONFIRMED`, `PARTIAL`,
  `FAILED` or `UNKNOWN`; `UNKNOWN -> RECONCILING -> CONFIRMED/PARTIAL/FAILED/
  UNKNOWN`; `DENIED`/`CANCELLED` only before dispatch; `CONFIRMED`, `PARTIAL`,
  `FAILED`, `DENIED` and `CANCELLED` are terminal.
- Attempt: `RECORDED -> CLAIMED -> REDEEMED -> RECEIPT_RECORDED` after durable
  outbound intent, with optional `OUTBOUND_STARTED` and `PRE_DISPATCH_FAILED` and `UNKNOWN` as defined exits;
  `UNKNOWN` may only become `RECEIPT_RECORDED` after reconciliation.
- Approval: `PENDING -> GRANTED/DENIED/EXPIRED/REVOKED`; `GRANTED ->
  CONSUMED/EXPIRED/REVOKED`; `CONSUMED` never returns to `GRANTED`.
- Claim: `ISSUED -> REDEEMED/EXPIRED/REVOKED`; redemption happens at most once.

`require_*_transition` helpers raise `EffectContractError` for refused
transitions. Unknown enum values fail Pydantic validation, so an unrecognized
state can never be persisted or interpreted as permitted.

## Bounded digests

All digests use `yantra.core.serialization.canonical_json_digest` under schema
version `storage.effect-journal/1`, bounded to 64 KiB, depth 16 and 256
collection items. Inputs over a limit raise `CanonicalJSONLimitError` rather
than producing a digest.

## Deliberately out of scope

- No database, SQLite migration, Prisma service call or state transaction.
- No live claim minting, signing or redemption side effects.
- No engine integration: the process-local `ExecutionAuthorization` claim in
  `yantra.tools.execution` remains separate until the durable journal adapter
  lands.
- No retention policy, artifact handling or reconciliation logic; follow-on
  transaction units must prove atomicity and crash evidence against these
  shapes.

## Verification

`tests/unit/test_v1_effect_contract.py` covers invalid enums, owner/policy/
account bindings, consumed approvals, claim/invocation/fence mismatches,
receipt evidence compatibility, accepted-versus-confirmed and unknown
reconciliation semantics, exact replay and conflict, digest stability and
canonical limits, distinct transaction inputs, terminal transitions and
bounded retry authority.

Authorization digests include the decision conditions, approval expiry and
retry authority. Settlement digests include the continuation cursor and
pending approval binding.
