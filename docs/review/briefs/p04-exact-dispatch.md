FORCE-Task: T-F05-exact-dispatch
FORCE-Domain: tool-authorization

## Goal
Connect verified exact-grant policy to actual engine tool invocation in /Users/rishitsingh/Coding /Yantra. Current HEAD 20d48ce includes tool registration versions and exact-grant evaluator. Read the live Git status and approved spec §8.1–8.4, §27.2.

## Decisions already made
Add an optional trusted synchronous engine resolver using current authenticated Principal, pinned registered definition and current invocation. It supplies the exact typed proposal and live authority. Require owner match and exact tool name/version, declared scopes and argument digest. Treat legacy policy and allowlist as a ceiling. Configured exact mode never falls back after absent, malformed, wrong-owner or denied resolution. Resolve again after approval and any scheduler/worker wait, before issuing claim. Compare pinned exact decision/every bound fact including authority epoch. Existing trusted tools keep compatible behavior when exact resolution is unconfigured. Missing durable dispatch mechanism fails closed for external/destructive effects even if host authority asserts storage availability. Actual durable settlement is P05.

## Code map
Engine currently authorizes at proposal, approval return and worker lease. src/yantra/runtime/engine.py owns the loop, _authorize and _authorization_digest. policy.py supplies ExactGrantEvaluator, GrantProposal, TrustedAuthority, GrantRequest. approvals.py and execution.py issue existing argument-bound approval and HMAC claims. Trusted owner is active_principal.owner_id. Reuse current digest and policy resolution code.

## Scope
src/yantra/runtime/engine.py, src/yantra/tools/approvals.py, src/yantra/tools/execution.py, src/yantra/tools/executor.py only as necessary, tests/unit/test_v1_exact_dispatch.py and docs/architecture/exact-tool-dispatch.md. Prefer atomic typed binding in approval and claim over parallel mutable state. Exact mode may conservatively use existing tool schema selection for coarse names, then must deny result before dispatch; avoid inventing partial argument scopes. Preserve public compatibility and never show claim material to the model. Do not change policy, workspace, subprocess boundary or worker files. Preserve approved spec exactly. No commits, pushes or deployments.

## Red first
Add engine regressions for exact allow, missing resolver result, wrong owner, changed account/version/args, live epoch change while waiting, sensitive action requiring trusted approval and refusal without verified durable dispatch. Ensure direct executor and replay still fail.

## Checks
Focused new tests and engine/tool policy tests, Ruff, source Pyright with the uv interpreter.

## Parity
Use synthetic fixture calls with no live network, external actions or credentials. State exact boundaries demonstrated.

## Reply
List changes, failed-before/passing checks, edge cases, reviewed notes and remaining work. No raw records or secrets.
