## Goal
Enforce total provider retry/fallback deadlines and Retry-After semantics from approved dream_build.md §5.4–5.6 (1518–1585) and §6.4.
## Decisions already made
Keep default one attempt and existing public retry policy for callers. Validate retry delay settings are finite, inject controlled randomness/time as needed for tests. Retry-After is a minimum server wait, not truncated to the local jitter cap. If it cannot fit the remaining request deadline, do not retry. Repeat only explicitly retryable pre-acceptance or transient classified failures; ambiguous accepted attempts stay distinct and are not retried by default. Respect the request's total monotonic deadline across retry delays and complete/fallback attempts. Preserve request correlation and assign a fresh Invocation ID to actual attempts as bounded evidence, with no credentials or raw payload. Do not change HTTP transport or routing policy outside applicable deadline/accounting semantics.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/providers/retries.py RetryPolicy; gateway.py generate and _complete_with_retries; src/yantra/core/errors.py normalized failures; existing test_gateway_foundation.py.
## Scope
Only retries.py, gateway.py, src/yantra/observability/gateway_events.py and core/errors.py if needed, tests/unit/test_v1_gateway_retries.py and docs/architecture/model-gateway.md. Finalize exact paths before launch. Preserve approved spec and unrelated files. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Fake-clock or event tests show server retry delay is never shortened, elapsed time prevents a second callback, attempts have unique correlation and ambiguous counters do not trigger retry.
## Checks
Bounded focused tests and existing gateway foundation; Ruff lint/format, strict Pyright explicit uv interpreter.
## Parity
Offline mocked provider transports. No live provider calls or credentials.
## Reply
At most eight lines with files, red/green checks and gaps.
