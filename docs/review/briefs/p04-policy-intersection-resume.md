FORCE-Task: T-F05-grant-intersection
FORCE-Domain: tool-authorization
FORCE-Lane-Slot: 2
FORCE-Parallel-Reason: Standalone policy types and evaluator own disjoint files and preserve existing policy inputs consumed by the concurrent registration and executor task.

## Goal
Implement the F05 trusted exact-grant intersection and default effect policy contracts in /Users/rishitsingh/Coding /Yantra. Read approved dream_build.md §8.1–8.5 and the current engine authorization call sites.
## Decisions already made
Use the current policy evaluator and immutable request/context/decision models. Tested trusted application host is the source of principal, scopes, resources, selected account and policy version. Model arguments can identify the proposed target; they cannot grant authority. Exact/versioned effect policy is opt-in until host engine integration supplies the full trusted bindings. Existing scoped local handler behavior remains for integrations that rely on current contracts, with explicit engine composition downstream.
## Code map
src/yantra/tools/policy.py has PermissionScope and DefaultPolicyEvaluator. ToolDefinition in base.py provides existing legacy effect metadata, and AgentEngine._authorize is the integration point. Exact claim and engine plumbing are separate work units.
## Scope
Only src/yantra/tools/policy.py, tests/unit/test_v1_tool_grants.py and docs/architecture/tool-grants.md. Define typed values for exact canonical resource/account authority and independently model owner, agent, task, connector and tool grants. Require conjunction across all applicable contexts and fail closed on missing or ambiguous bindings. Distinguish read, local write/overwrite, external write, destructive and privileged expectations. Design affirmative result to carry policy version and proposal digest for exact dispatch binding. Consequential writes must require approval and eventual verified durability, and privileged effects require verified boundaries. Do not implement mail connector delivery or classify arbitrary behavior from names alone. Do not modify the approved spec or commit, push or deploy.
## Red first
Cover missing and contradictory grants, cross-account and cross-resource deny, exact matching, revocation epoch behavior, protected effect approval, malformed or ambiguous resource identities, no weaker legacy decision inside configured strict mode, and legacy regression tests.
## Checks
Run focused and existing policy tests and Ruff lint/format. Run strict source Pyright with active uv Python interpreter.
## Parity
Use portable typed policy data and trusted fixtures; no live actions or credentials. Report required integration and any actual proof limits.
## Reply
List changed files, red and green checks and decisions reviewers need to see. Include no private data.
