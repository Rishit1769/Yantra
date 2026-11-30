# Cross-provider continuation (YANTRA 6.4-6.5)

Status: helper implemented in `src/yantra/routing/continuation.py`; tested in
`tests/unit/test_v1_routing_continuation.py`. Specification reference:
dream_build §6.4-6.5. The helper is **not yet wired into gateway dispatch**;
that integration is a separate unit.

`build_cross_provider_history` rebuilds the immutable history that will actually
be forwarded to a different provider. It performs no model or tool call, no
remote action, no policy decision and no observation synthesis. It does not
decide whether fallback is authorized; the gateway/policy path must settle that
first and then call this builder for an approved attempt.

## Contract

    build_cross_provider_history(
        request,
        *,
        source_provider_id,
        destination_provider_id,
        authority: ContinuationAuthority | None = None,
    ) -> ModelRequest

- `request` is the normalized `ModelRequest` (the model id, tools, generation
  settings, capability requirements and schema are preserved unchanged).
- The result keeps the request id, every `message_id`, role and content order.
  No message is inserted, removed, summarized or reordered.
- `source_provider_id` and `destination_provider_id` must be distinct,
  lower-case provider identifiers; passing the same provider twice is rejected
  because this is a cross-provider reconstruction, not an in-place retry.
- `provider_options` are opaque source-provider settings and are cleared.
  `provider_extensions` on every message are cleared, which removes private
  reasoning, thinking signatures and vendor content blocks in one place.
  Opaque message and request metadata are cleared. Timestamps are retained.

## History validation

Committed assistant tool proposals and tool observations are matched by
`call_id`:

- a tool result must follow exactly one unresolved proposal for that id
  (otherwise it is an orphan);
- a tool result's `name` must equal the proposal's `name`;
- call ids must be unique across the whole forwarded history, including ids
  that were already settled;
- results must follow their proposal before any intervening conversation turn.

Any of these failures, an assistant message with neither content nor tool calls
(reasoning-only), or a message carrying a content block that the built-in
translations cannot represent raises `ContinuationRepresentationError`.

The failure messages are bounded and never echo payloads, arguments or results.

## Lineage authority

`ContinuationAuthority` carries the trusted host facts: authenticated
`owner_id`, `current_provider_policy_version`, `purpose`, destination policy
provider ID, snapshot and current
`ConfigEpoch`, an aware `now`, and a map of source provider id to its
`Lineage`/`DerivedLineage` record.

When `authority` is supplied:

- the exact destination provider ID must match the forwarding target;
- disclosure uses the model surface;

- the forwarding source must have an entry (otherwise the history cannot be
  validated and the call is denied with `UNKNOWN_PROVENANCE`);
- every configured source is checked with `authorize_lineage_access` in sorted
  id order, so identical input always produces the same first denial;
- any denial fails closed with `ContinuationLineageError`, whose `reasons`
  tuple carries the deterministic `DenialReason` values. A prohibited
  destination, stale/rolled-back epoch, mismatched provider policy, expiry,
  unknown provenance, owner mismatch or credential disclosure all deny even
  when the rest of the configuration is valid.

Tool and externally sourced messages require configured host lineage.
Ordinary host and conversation messages may be forwarded under the gateway's
approved fallback policy when the host supplies no lineage authority.

## Representability

Only what the built-in translations in `yantra/providers/adapters` actually
handle is accepted:

- every built-in request translation consumes text blocks via
  `text_content_parts`, so `structured_data` and `media_ref` content is
  rejected here instead of being silently dropped or flattened;
- all adapters translate assistant `tool_calls` and tool results by `call_id`;
  Anthropic and Gemini additionally require the result name to match, which the
  builder enforces for every destination;
- role/order constraints specific to one protocol (for example, Anthropic and
  Gemini requiring system instructions before conversation turns) stay with the
  adapters; this helper does not claim universal interoperability, and an
  adapter may still reject a request before dispatch.

## Verification

`tests/unit/test_v1_routing_continuation.py` uses mocked messages and lineage
records only. It covers multi-tool turns with stable ids and results, orphan,
duplicate and unresolved call ids, mismatched result names, reasoning-only
messages, non-text blocks, removal of extensions and provider options, and
lineage allowance/denial (prohibited destination, stale epoch, uncovered
source). No live provider, network or gateway behavior is exercised or claimed.
