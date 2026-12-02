# Exact tool dispatch binding

Status: implemented and tested for the engine's in-process dispatch path.
Durable dispatch claims and effect-journal settlement remain future work (P05).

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
- No durable claim, effect journal or outcome reconciliation exists yet (P05).
- Only the in-process engine path is covered; worker and subprocess dispatch
  inherit the same claim verification but were not exercised here.
