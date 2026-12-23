## Goal
Use the independently verified provider attempt gate and token/cost ledger in normal gateway complete/retry/fallback and stream paths. Follow approved §5.5–5.6.
## Decisions already made
Accept optional trusted host gate, budget and configured per-provider ProviderEndpointKey mapping. Existing callers without configuration keep current behavior. For configured admission, reject missing or mismatched keys before provider invocation. Admit each actual attempt using the existing request deadline, then reserve preflight estimated input+max-output tokens and catalog maximum USD where available. Strict estimates fail before dispatch. Release the attempt permit before retry sleeps or fallback. Settle successful normalized usage and provider-reported cost, keeping unavailable values unknown with the ledger's conservative exposure. Release budget on proven pre-dispatch rejection; ambiguous accepted errors, deadline and caller cancellation after the adapter starts retain conservative exposure. Use the gate's outcome classes, and do not invent charge or usage values. Apply to stream lifetime, including explicit consumer close, and enforce total monotonic deadline without leaving an active timeout around user code between yields. Preserve stable request identity, exact fallback policy and current result fields.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/providers/gateway.py complete, stream and _complete_with_retries. providers/attempt_gate.py and attempt_budget.py; existing retries and core errors. Tests in tests/unit/test_gateway_foundation.py and test_v1_gateway_streams.py.
## Scope
Only gateway.py, tests/unit/test_v1_gateway_attempt_admission.py and docs/architecture/model-gateway.md after other gate/budget/transport files have settled. Preserve approved spec and existing tests. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Test concurrent same-key requests through gateway, different account independence, deadline/cancel settlement, strict budget reject before provider callback, retry and fallback count as separate reservations, and streaming unknown/observed usage and early close. Keep all provider execution mocked.
## Checks
Bounded pytest focused and gateway/stream baseline, Ruff lint/format, strict Pyright explicit interpreter.
## Parity
Offline deterministic fixtures. No live credentials, paid inference or production claims.
## Reply
At most eight lines with changed files, red/green checks and limitations.
