# Message Contract: Content Blocks and Provenance

Status: implemented in `src/yantra/core/messages.py`; tested in
`tests/unit/test_v1_messages.py`. Specification reference: v1.0.0 §3.2
(canonical message and model contracts).

This document covers the v1 normalization added on top of the existing
`Message`, `TextContent`, `ToolCall` and `ToolResult` contracts. Those existing
fields and their JSON encoding remain compatible; text still round-trips
verbatim and tool calls/results keep their translation on every adapter.

## Content union

`Message.content` is a tuple of at most `MAX_CONTENT_BLOCKS` (64) blocks, each a
Pydantic discriminated union keyed on the literal `kind` tag:

| Tag | Model | Fields |
|---|---|---|
| `text` | `TextContent` | `text` |
| `structured_data` | `StructuredDataContent` | `data` |
| `media_ref` | `MediaRefContent` | `reference`, `media_type`, `size_bytes` |

All blocks forbid extra fields and are frozen. Tool proposals and observations
are not content blocks in v1; they remain `Message.tool_calls` and
`Message.tool_result`, so existing tool JSON is unchanged.

### Structured data

`StructuredDataContent.data` must be JSON-compatible and is validated through
the canonical encoder (`yantra.core.serialization.canonical_json_dumps`) with a
262,144-byte budget plus the canonical depth (32) and collection (10,000)
limits. Non-finite numbers, non-scalar strings, unsupported Python types and
over-limit payloads are rejected at construction. The runtime never normalizes
the value; it only validates.

### Media references

`MediaRefContent` carries metadata only: an opaque `reference` (1-1024 chars),
a `type/subtype` `media_type` (3-128 chars) and a non-negative `size_bytes`.
There is no inline payload, URL fetch, provider entitlement check or storage
lookup in this contract. Media resolution remains an adapter concern after
policy, capability and size checks.

## Provenance

Every message carries `provenance`, one of `ProvenanceSource`:

- `host` - the runtime or operator.
- `user` - the authenticated principal.
- `model` - a provider completion.
- `tool` - a tool observation.
- `external` - fetched or imported content; grants no authority.

When the trusted caller omits provenance it is inferred from the
runtime-assigned role: `system`/`developer` -> `host`, `user` -> `user`,
`assistant` -> `model`, `tool` -> `tool`. An explicit non-`host` provenance on
a `system` or `developer` message is rejected, so external or model content
cannot masquerade as host instructions. `external` is allowed on other roles,
where it records untrusted origin without changing authority.

Role is never parsed from provider free text. Chat-completions normalization
always emits an assistant message regardless of a `role` field inside the
provider payload, and `ModelResponse` rejects any message that is not
`assistant` (forged `system` responses included).

## Legacy decoding

`Message.from_json` is the only entry point that upgrades payloads written
before tags were mandatory: a content block shaped exactly as `{"text": ...}`
gains `"kind": "text"`. Untagged blocks of any other shape still fail closed,
as do unknown `kind` values and blocks missing required fields. Direct
construction/validation (`Message(...)`, `Message.model_validate`) requires the
explicit tag. Serialized output always includes `kind` and `provenance`.

Payloads without `provenance` decode normally and have it inferred from role;
the next serialization records it.

`Message.from_json` reads trusted application serialization using the bounded
canonical JSON decoder. It rejects duplicate keys, nonstandard numbers and
unsupported schema versions. Callers that receive external free text assign
the role and provenance independently of that text.

## Transport behavior

Adapters that implement text-only translation (chat completions, OpenAI
Responses, Anthropic Messages, Gemini generateContent and Ollama chat) call
`text_content_parts`, which raises
`UnsupportedCapabilityError` for any non-text block before the request is
dispatched. No block is silently dropped. Tool messages, tool calls and text
joining are unchanged, so established text and tool round trips remain
byte-compatible.

## Limitations

- No media is read, fetched or uploaded; non-text blocks are rejected by every
  currently implemented transport.
- `structured_data` is validated but not currently transmitted by any adapter.
- Only `Message.from_json` performs the legacy tag upgrade.
