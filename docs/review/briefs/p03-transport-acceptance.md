## Goal
Classify provider transport failures by whether submission may have happened, for approved §5.4–5.6. Keep default ambiguous outcomes fail-closed.
## Decisions already made
For HTTPX connect/pool failures and connect timeouts, use existing typed errors with accepted=False. For read/write timeout, remote protocol interruptions and non-connect network failures where submission may have occurred, use typed accepted=True. An outer asyncio deadline remains conservatively ambiguous. Preserve diagnostics redaction, TLS/egress controls, bounded body handling and error class compatibility. Handle malformed Retry-After without inventing a wait or treating an invalid infinite delay as valid. Do not modify gateway, adapter or retry implementation in this lane.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/providers/http.py request_json/stream_response/parse_retry_after. ProviderError.accepted and ProviderTimeoutError from core/errors.py. Existing provider transport and adapter tests. Approved lines 1518–1585.
## Scope
Only providers/http.py, tests/unit/test_v1_provider_transport_acceptance.py and docs/architecture/model-gateway.md relevant transport note. Preserve approved spec and sibling files. Do not commit, push, deploy, expose credentials or modify unrelated repositories. Host execution, no isolation claims.
## Red first
Inject HTTPX connect/read/write/pool errors with mock transport. Assert acceptance classification, typed errors, and no raw diagnostics. Show strict default retry/fallback can distinguish ambiguity. No network.
## Checks
Bounded pytest for focused and legacy transport tests, Ruff check/format and strict Pyright explicit uv interpreter.
## Parity
Deterministic HTTPX mock only.
## Reply
At most eight lines with files, red/green checks and gaps.
