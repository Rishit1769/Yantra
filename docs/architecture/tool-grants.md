# Tool Grants

The tool grant contracts define the opt-in exact authorization surface for tool dispatch: a trusted application host supplies the principal, policy version, revocation epoch, resource, account and grants, and `ExactGrantEvaluator` intersects them. Model arguments only identify the proposed target; they never contribute authority.

Status: implemented as typed offline contracts in `src/yantra/tools/policy.py`, opt-in for callers that supply all trusted bindings. The runtime engine still composes the pre-existing scoped policy path (`DefaultPolicyEvaluator`) until a later integration task wires these contracts in. No connector delivery, approval store or durable effect journal behavior is implemented here.

## Why exact grants

Specification §8.2 requires effective permissions to be an intersection, not a union:

* owner policy,
* agent allowlist,
* task allocation,
* selected account grants,
* exact resource scope, and
* tool policy.

A broad provider OAuth grant never authorizes all of those actions for an agent. Missing or ambiguous scope denies. Because the authority arrives from the trusted host rather than the model, a proposal cannot widen its own rights by naming extra scopes, accounts or resources.

## Typed model

All models are frozen, reject unknown fields, and compare by value.

| Type | Purpose |
| --- | --- |
| `EffectClass` | `read`, `local_write`, `local_overwrite`, `external_write`, `destructive`, `privileged`. Callers classify at registration; names alone are never classified. |
| `ResourceKind` | `file`, `workspace`, `mailbox`, `mail_draft`, `calendar`, `endpoint`, `worker`. |
| `CanonicalResource` | Exact `(kind, identifier)` identity. Path kinds must be absolute POSIX paths without `.`/`..` segments, repeated separators, trailing separators, wildcards, percent escapes, backslashes, control characters or surrounding whitespace. Endpoints must be canonical lowercase `https` URLs without query or fragment. Opaque kinds use a restricted canonical token. |
| `AccountRef` | Lowercase canonical account token. No wildcards, whitespace, separators or case variants, so an account name can never match two ways. |
| `ExactGrant` | One source's grant: `source`, `effect_class`, `resource`, optional `account`, exact `scopes`, `epoch`, and (tool source only) `tool_name`. Account-scoped resources require an account. |
| `EffectPolicyRule` / `EffectPolicy` | Versioned default behavior per effect class, including mandatory grant sources. Must define exactly one rule per class. |
| `TrustedAuthority` | Principal UUID, policy version, revocation epoch, effect policy, grants, verified isolation boundaries and durable-effect-journal availability. Rejects grants that contradict each other for the same exact binding. |
| `GrantProposal` | Trusted description of the call: tool name and integer registration version, effect class, required scopes, resource, account, required boundary for privileged effects, and the caller-computed argument digest. |
| `GrantRequest` | Proposal plus the grant sources the host considers applicable in this run. |
| `ExactPolicyDecision` | `effect`, `reason`, `policy_version`, `effective_scopes`, `proposal_digest` and outstanding `conditions`. |

`GrantSource` values are `owner`, `agent`, `task`, `connector` and `tool`. Each source is modeled independently even when one trusted store produces several of them; the evaluator never merges sources.

## Default effect policy

`default_effect_policy()` returns version `v1`. Versioned policy is explicit: `TrustedAuthority` requires an `EffectPolicy` whose version equals `policy_version`, and the advisory `proposal_digest` includes the policy version.

| Effect class | Mandatory sources | Approval | Durable journal | Verified boundary |
| --- | --- | --- | --- | --- |
| read | owner, agent, tool | no | no | no |
| local_write | owner, agent, tool | no | no | no |
| local_overwrite | owner, agent, tool | yes | no | no |
| external_write | owner, agent, task, connector, tool | yes | yes | no |
| destructive | owner, agent, task, tool | yes | yes | no |
| privileged | owner, agent, task, tool | no | no | yes |

`GrantRequest.applicable_sources` adds further required sources for a specific run; it cannot remove a mandatory source. This keeps per-run narrowing conjunctive.

Effect policy rules are data, not code paths keyed by tool name. A host can supply a stricter versioned policy. Custom rules must preserve the required grant sources and minimum approval, durability and isolation controls. A proposal with a selected account also requires the connector grant.

## Evaluation

`ExactGrantEvaluator.evaluate(request, authority)` is deterministic and synchronous:

1. Compute the proposal digest over the canonical JSON of the proposal and policy version.
2. Apply effect-policy preconditions. An effect that requires a durable journal is denied with `durability_unavailable` when the host reports no verified journal. A privileged effect is denied with `unsafe_boundary` unless its declared boundary is in `verified_boundaries`.
3. Required sources are the policy rule's mandatory sources union the request's applicable sources.
4. For each source, match grants on source, effect class, exact resource, exact account and (for the tool source) exact tool name. No wildcard, prefix or case-insensitive matching exists.
5. Missing match denies `missing_binding`. Candidates at more than one epoch, or a single epoch newer than the authority's revocation epoch, deny `ambiguous_binding`. Candidates older than `revocation_epoch` deny `revoked_grant`.
6. Effective scopes start at the proposal's required scopes and are intersected with each source's scopes. If any required scope is lost, deny `missing_scope`.
7. An approval-required effect returns `approval_required` with `GrantCondition.APPROVAL` and, for journaled effects, `GrantCondition.VERIFIED_DURABILITY`. Otherwise the evaluator returns `allow`.

Decision invariants are validated on construction: `allow` carries no outstanding conditions, `approval_required` must include approval, and `deny` carries no effective scopes or conditions.

### Affirmative binding

`ExactPolicyDecision.proposal_digest` is the SHA-256 of canonical JSON containing tool name, tool version, effect class, required scopes, resource kind and identifier, account, required boundary, argument digest and policy version. Changing any bound field, including the recipient-resolving account or resource, invalidates the digest and therefore any approval or dispatch claim built from it. `policy_version` is carried on every decision, including denials, for audit.

Tool grants bind both registration name and version. The digest uses the shared versioned canonical JSON encoder. Minting and atomically consuming a single-use dispatch claim, approval preview, effect journal record and handler dispatch remain downstream integration work.

## Fail-closed properties

* No legacy fallback: `ExactGrantEvaluator` never consults `DefaultPolicyEvaluator`. Scopes granted in a `PolicyContext` cannot produce an affirmative exact decision without matching grants from every mandatory source.
* No partial grants: a grant for account A or resource X never authorizes account B or resource Y, and a grant for tool A never authorizes tool B.
* No self-granting proposals: `GrantProposal` and `GrantRequest` reject unknown fields, so model-supplied `granted_scopes`, `authority` or `policy_version` values fail validation.
* No ambiguous policy: effect policies must cover every effect class exactly once, must retain the mandatory grant sources, and must use the same version as the authority that embeds them.
* No ambiguous resources or accounts: malformed or non-canonical identities fail validation rather than being normalized, because normalization is where identity confusion arises.
* Revocation is epoch-based: after a revocation bump, older grants deny even if otherwise exact.

## Integration obligations

The following remain outside this unit and must be implemented before exact mode can be enabled in the runtime engine:

* `AgentEngine._authorize` composition: build a `GrantProposal` from validated tool metadata and trusted call context, build `TrustedAuthority` from owner/agent/task/connector stores, and pass the decision into the existing approval and dispatch flow.
* Approval preview, trusted approver identity, single-use consumption and digest revalidation at dispatch.
* Durable effect journal atomicity for `external_write` and `destructive` effects, plus verified isolation reporting for privileged effects.
* Revocation propagation that bumps `revocation_epoch` and re-evaluates cached decisions.
* Connector-level classification and delivery prohibition (§8.5). This unit deliberately does not implement mail delivery or infer effect classes from tool names.

## Proof limits

* Tests cover the typed contracts and evaluator offline; they do not prove engine wiring, approval durability, journal atomicity or isolation enforcement.
* `verified_boundaries` and `durable_effect_journal` are host assertions; the contracts cannot verify the host's claim.
* Resource identity is byte-exact. The host must supply platform-canonical paths (for example, correct case handling on case-insensitive filesystems); the contracts do not perform filesystem resolution.
* Conjunction semantics are only as strong as the host's construction of grants; a host that mislabels a connector grant as an owner grant weakens the intersection. Grant construction must stay inside trusted code.
