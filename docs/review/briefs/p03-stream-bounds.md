## Goal
Bound complete SSE lines and frames while reading bytes so an unterminated line cannot bypass the existing stream byte ceiling. Approved dream_build.md §5.4–5.6 (1518–1585).
## Decisions already made
Replace unbounded response.aiter_lines use inside iter_sse_data with a bounded byte-based line/framing decoder reusing existing byte budgets. Account for wire-decoded bytes before retaining chunks; support LF/CRLF, fragmented UTF-8 and delimiters, final data frame, comments and multiple data lines. Reject invalid UTF-8 and over-limit input with existing ProviderProtocolError, without including contents. Preserve current callers and response close paths; no HTTP network calls in tests. Apply the same line bound to Ollama NDJSON if it can reuse the helper without changing transport semantics. Do not edit gateway.py (separate lane).
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/providers/adapters/common.py iter_sse_data; ollama.py streaming lines; test_provider_adapters.py and test_provider_transport.py. Approved source 1518–1585.
## Scope
Only common.py, ollama.py, tests/unit/test_v1_provider_stream_bounds.py and a brief doc note in docs/specifications/model-provider-contract.md. Preserve approved spec and sibling files. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Use httpx.MockTransport/AsyncByteStream to drive fragmented valid SSE, invalid UTF-8 and a no-newline stream exceeding the byte ceiling. Verify reader aborts before consuming all supplied chunks and retains no raw content in diagnostics.
## Checks
Bounded pytest focused and existing provider adapter/transport suites. Ruff lint/format, strict Pyright explicit uv interpreter.
## Parity
Offline no live providers. Preserve mocked adapter regressions.
## Reply
At most eight lines with files, red/green checks and remaining validation gaps.
