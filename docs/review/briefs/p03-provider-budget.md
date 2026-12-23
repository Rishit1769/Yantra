## Goal
Add the bounded process-local provider token/cost reservation ledger from approved dream_build.md §5.6 (1563–1587), for use by the gateway in its later integration.
## Decisions already made
Use configured opaque ProviderEndpointKey accounts. Atomically reserve a known finite token estimate and Decimal USD estimate against global and per-account limits under one lock; no first-come mutation failure. Immutable typed reservation handle with distinct identity. Settle actual known values exactly once. If actual usage/cost is unknown or the attempt may have been accepted, retain an explicitly labelled conservative estimate and record unknown separately; never claim it was observed. Proven pre-dispatch rejection releases estimates without spending. Actuals over estimate still record evidence, which can deny future admission. Bounded in-flight reservations and configured accounts; no automatic reset, external billing calls, paid inference or model policy changes. Optional limits and handling unknown amounts must be explicit: strict applicable limits require estimates before dispatch.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/providers/attempt_gate.py ProviderEndpointKey. src/yantra/core/contracts.py TokenUsage; providers/catalog.py ModelPricing; existing ExecutionBudgetError. New provider module, not gateway wiring yet.
## Scope
Only src/yantra/providers/attempt_budget.py, tests/unit/test_v1_provider_attempt_budget.py and docs/architecture/provider-attempt-budget.md. Preserve approved spec and sibling stream worker. Do not commit, push, deploy, expose credentials or modify unrelated repositories. Host execution, no isolation claims.
## Red first
Verify races cannot oversubscribe either ceiling; pre-dispatch release, known/unknown vs actual-over-estimate settlement, stale or duplicate handles, unknown estimate under strict limits, and unchanged other account balance.
## Checks
Bounded focused pytest, Ruff lint/format and strict Pyright explicit uv interpreter.
## Parity
Offline decimal accounting and asyncio mock fixtures.
## Reply
At most eight lines with changes, red/green checks and gaps.
