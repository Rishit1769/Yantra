## Goal
Validate normalized stream lifecycles and bounded tool fragments under approved §§5.4–5.6. Build the reusable validator without modifying the gateway in its routing lane.
## Decisions already made
Use a typed validator/async iterator wrapper accepting expected request ID and provider ID. Require one START before deltas, one terminal completion/failure and no post-terminal events. Preserve provider-reported model IDs (some adapters refine the name during the stream). Bound event count, tool indices/count and aggregate UTF-8 argument bytes before retaining fragments. Assemble fragments only for validation, never dispatch tools. A terminal TOOL_CALLS finish requires valid bounded canonical JSON object arguments for fully identified proposals; truncated/refused/failed streams can retain presentation deltas as partial evidence and do not assert completion. Close owned generator iterators where supported on cancellation. Diagnostics exclude raw stream data.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/providers/base.py ModelStreamEvent/ToolCallDelta/FinishReason. core/serialization.py canonical_json_loads. Existing gateway streams and common adapters as compatibility references. Approved dream_build.md lines 1518–1585.
## Scope
Only src/yantra/providers/stream_validation.py, tests/unit/test_v1_normalized_stream.py and docs/specifications/model-provider-contract.md. Preserve approved spec. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Test wrong request/provider, duplicate/out-of-order start or terminal, exhaustion before completion, size limits, valid split tool JSON and malformed truncated proposal that cannot be treated as completion. Test cancellation cleanup.
## Checks
Bounded focused pytest, Ruff lint/format and strict Pyright explicit uv interpreter.
## Parity
Offline mock event sequences, no live providers.
## Reply
At most eight lines with files, red/green checks and remaining wiring.
