## Goal
Use the verified normalized stream validator in ModelGateway.stream, keeping provider-specific terminal semantics compatible with approved §5.4–5.6.
## Decisions already made
Wrap the iterator with ValidatedStream in a context manager so cancelled/closed consumers release it. Route streaming may fail over only before validated presentation output and only under existing approved policy; ambiguous acceptance still denies fallback. Ensure each built-in adapter emits one START and one terminal with usage before terminal, especially Chat Completions trailing usage. Only complete TOOL_CALLS with validated JSON and unique stable tool identities; reuse the same deterministic ID conventions as existing nonstream Gemini/Ollama adapters when provider omits IDs. Truncated or refused streams preserve presentation partials without declaring an executable proposal. Keep model ID refinements and existing response shape. Do not change retry/circuit code in this task.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. providers/gateway.py stream; providers/stream_validation.py; provider adapters emitting ModelStreamEvent; tests/unit/test_provider_adapters.py and pytest fixtures. Approved source §5.4–5.6 (1518–1585).
## Scope
Only gateway.py stream, src/yantra/providers/adapters/{openai_compatible,gemini,ollama,anthropic,openai}.py where terminal normalization requires it, tests/unit/test_v1_gateway_streams.py and docs/specifications/model-provider-contract.md. Preserve approved spec and the attempt-gate worker. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Test normal gateway streaming, wrong request/provider identity, EOF without terminal or post-terminal data before success, complete vs truncated tool calls, trailing OpenAI-compatible usage before terminal, and early consumer close. Use HTTPX mocks, no network.
## Checks
Bounded focused pytest plus existing adapter and gateway suites. Ruff lint/format and strict Pyright explicit interpreter.
## Parity
Offline mocked data only. Preserve documented provider-specific behavior and supported models.
## Reply
At most eight lines with files, red/green checks and remaining gaps.
