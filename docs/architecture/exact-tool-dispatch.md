# Exact tool dispatch binding

Status: implemented and tested for the engine's in-process dispatch path.
Durable dispatch claims, durable approval settlement and effect-journal
settlement remain future work (P05).

This document describes how the agent engine connects the opt-in exact-grant
policy in `yantra.tools.policy` to a real tool invocation. It complements
[tool grants](tool-grants.md), which defines grant intersection, and
[tool contract](tool-contract.md), which defines registration.

## Purpose

The legacy scope policy is a coarse allowlist: it checks declared permission
scopes against per-run grants. It has no notion of the exact account, resource,
tool version or live revocation epoch. Exact mode adds that binding without
changing the default behavior of existing integrations.

## Configuration

`AgentExecutionEngine` accepts an optional trusted, synchronous
`exact_grant_resolver` (protocol in `yantra.runtime.engine`). When it is not
configured, the engine behaves exactly as before: only the run's name allowlist
and `PolicyContext` scope checks apply.

A resolver is trusted host code. For one invocation it receives:

- the authenticated `Principal` selected for the run,
- the pinned registered `ToolDefinition` (name, immutable version, scopes),
- a detached, schema-validated argument snapshot for resource selection,
- the canonical argument digest,
- the run identifier and model-supplied call identifier.

It returns `ExactGrantResolution(proposal, authority)` or `None`. It must never
accept grants, accounts or authority from model arguments.

## Decision pipeline

1. The run's tool-name allowlist and legacy scope policy are evaluated first.
2. If legacy policy denies, the invocation is denied without consulting the
   resolver.
3. Otherwise the resolver is called and its result is validated:
   - `authority.principal_id` must equal the authenticated `Principal.owner_id`;
   - `proposal.tool_name` and `proposal.tool_version` must equal the pinned
     registered definition;
   - `proposal.required_scopes` must equal the definition's declared scopes;
   - `proposal.arguments_sha256` must equal the digest of the current arguments.
4. `ExactGrantEvaluator` intersects owner, agent, task, connector and tool
   grants for the exact effect, resource, account and epoch.
5. The combined decision is the stricter of the legacy and exact outcomes:
   legacy `DENY` stays denied, either side may require approval, and only both
   allowing produces an allow.

The resulting `ExactDispatchBinding` records the principal, policy version,
authority epoch, proposal and exact decision as one immutable value. It is
embedded in approval requests and in the signed execution authorization, so
approval and claim issuance carry the same facts instead of parallel mutable
state.

## Revalidation

The same resolution runs:

- when the tool call is proposed,
- after trusted approval returns,
- immediately before the dispatch claim is issued, after any scheduler or
  worker wait.

Each revalidation compares the fresh decision and binding with the pinned ones.
A revocation-epoch change, tool version change, argument change, account or
resource change, or registry replacement fails the invocation before dispatch.
Approvals stay single-use and time-limited; the existing replay protection is
unchanged.

## Approval preview, approver identity and the pinned execution ID

For every approval-suspended invocation the engine composes an
`ApprovalPreview` in trusted host code from the schema-validated argument
snapshot and, in exact mode, the immutable dispatch binding. The preview
carries:

- the exact tool name and registered version;
- the exact effect class, resource kind, canonical resource, selected account,
  policy version and authority epoch in exact mode;
- the declared scopes and up to eight bounded, printable argument renderings;
- a host-authored consequence statement;
- the pinned execution identifier, the argument digest, the proposal digest in
  exact mode, and the expiry.

`ApprovalRequest` additionally records the authenticated owner, tenant and
instance for the run. The preview is transient and private to the
`ApprovalProvider` callback: it is never placed in a model prompt, tool
observation, trace entry, telemetry event or debug output, so
`format_run_result` contains no preview text, approval identifier or digest.

An `ApprovalDecision` may assert the authenticated approver identity (owner,
tenant and instance together), the pinned execution identifier and the
`preview_sha256` the approver was shown. When a decision supplies any of these,
the engine and the atomic in-memory store both require them to match the stored
request; a mismatch fails with `tool_approval_mismatched` (trace outcome
`approver_binding`). A decision that omits them keeps the previous behavior:
the callback itself is the trusted in-process boundary. Hosts that need
approver attribution should always supply the full identity and preview
digest.

The execution identifier generated for the approval request is the same value
embedded in the signed dispatch claim, so a claim cannot be minted for a
different execution than the one that was approved. Approval expiry is checked
when the callback returns and again immediately before the claim is minted,
after any scheduler or worker wait.

## Failure behavior

Configured exact mode fails closed and never falls back to legacy allow:

| Condition | Result |
|---|---|
| Resolver returns `None` | denied (`missing_binding`) |
| Resolver raises or returns malformed data | denied (`invalid_policy`) |
| Owner, version, scopes or argument digest mismatch | denied (`missing_binding`) |
| Exact evaluator denies or policy is inconsistent | denied with its reason |
| Decision requires verified durability | denied (`durability_unavailable`) |

External writes and destructive effects require both approval and a durable
effect journal. The engine has no durable dispatch claim or effect journal yet,
so those effect classes are denied even when the host authority reports durable
storage. They become dispatchable only when P05 supplies actual durable
settlement.

## Boundaries demonstrated by tests

`tests/unit/test_v1_exact_dispatch.py` covers, with offline fixtures and a
synthetic provider:

- exact allow dispatching once with a signed binding;
- absent, raising and malformed resolutions denying without legacy fallback;
- wrong-owner authority, changed version, changed scopes, changed arguments and
  changed account being denied;
- legacy scope denial not widened by an exact allow, and legacy approval
  requirements surviving an exact allow;
- sensitive overwrite requiring trusted approval and binding the exact decision
  into the approval request;
- an exact approval preview bound to the validated arguments, exact
  effect/resource/account/version, policy version and epoch, execution
  identifier, argument digest and expiry;
- matching approver identity and preview digest being accepted, and mismatched
  owner, tenant, execution identifier or digest failing closed;
- approval expiry being rechecked immediately before the claim, after a worker
  wait, and the claim reusing the approved execution identifier;
- preview text, approval identifiers and digests being absent from model-facing
  tool observations, provider schemas, trace entries and the rendered result;
- a live epoch change during approval failing closed;
- a rebinding between the last recheck and claim issuance failing closed;
- external writes denied without durable dispatch even when the host asserts
  availability;
- direct executor invocation without a claim and replay of a consumed claim
  failing.

## Known limitations

- The resolver owns effect-class and resource selection. Exact privileged
  proposals are denied until this engine has an isolation dispatch boundary. The engine checks
  identity, version, scopes and argument digest, not the semantic correctness of
  the selected effect class; a misclassifying host resolver is a trusted-host
  defect.
- Tool schemas remain selected by coarse legacy policy because exact binding is
  argument-dependent. A tool may be advertised and then denied before dispatch.
- Grants, revocation epochs and durable storage are host state; the engine
  evaluates the snapshot the resolver returns at each revalidation.
- The approval store is process-local and in memory. Approvals are invalid on
  restart, and there is no durable approval settlement or bridge to another
  process. External write and destructive effects remain denied until P05.
- Approver identity and `preview_sha256` are optional on `ApprovalDecision` so
  established trusted in-process callbacks keep working. A host that omits them
  gets no authenticated approver attribution or preview acknowledgement.
- The preview inherits the trusted resolver's choice of effect class, resource
  and account; a misclassifying host resolver is a trusted-host defect.
- No durable claim, effect journal or outcome reconciliation exists yet (P05).
- Only the in-process engine path is covered; worker and subprocess dispatch
  inherit the same claim verification but were not exercised here.

The signed claim carries the approved validated-argument digest and approval
expiry. The executor checks both before entering the handler.
