## Goal
Implement canonical content validation and message provenance per approved dream_build.md §3.2 (1029–1044), preserving established text and tool round trips and provider role protection.
## Decisions already made
Keep existing text, tool_calls and tool_result APIs and JSON compatible. Add structured and media reference blocks with explicit literal tags, using a Pydantic discriminated union for Message.content and preserving legacy omitted text tags at the old decode entry point. Structured data must be JSON-compatible and bounded using canonical validation. Media references carry only an opaque reference, MIME type and byte size. Add a bounded typed provenance field: host, user, model, tool or external. For legacy input without provenance, infer it based on the role that the trusted caller/adapter set. Reject any explicit non-host provenance paired with system/developer roles. Server/provider normalization must continue to use assistant role regardless of free text and normalized ModelResponse must reject forged nonassistant role. No new media fetch or provider entitlement. On implemented text-only transport paths, fail explicitly with UnsupportedCapabilityError for unsupported blocks before request dispatch. Preserve exact existing translation for text and existing tool fields. Retain callers on currently used adapter entry points.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. Read src/yantra/core/messages.py, src/yantra/core/serialization.py, src/yantra/providers/base.py:122, src/yantra/providers/adapters/common.py and adapter consumers of part.text. Review tests/unit/test_contracts.py for contract preservation.
## Scope
Only messages.py, affected provider transports under src/yantra/providers/adapters/, tests/unit/test_v1_messages.py, and a new docs/specifications/message-contract.md. Other P01 worker changes are off limits. Do not edit dream_build.md, commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Test malformed/missing tags, explicit untrusted provenance cannot claim system/developer, provider response cannot contain system, legacy text/tool round trip and nontext raises typed capability error before transport request on an existing text-only adapter.
## Checks
uv run pytest tests/unit/test_v1_messages.py tests/unit/test_contracts.py; Ruff for changed files. Report any known integration gap.
## Parity
Deterministic offline; no live provider calls. Import only existing dependencies.
## Reply
At most eight lines of files, behavior, red/green results and gaps.
