# Bounded Context Compiler

Status: implemented and unit-tested (`YANTRA-002`-era F04 slice). The local runtime request boundary now composes it behind an explicit opt-in; remote retrieval, caches and provider-aware tokenizers remain separate work.

The compiler in `yantra.context` turns caller-described segments into one frozen, digest-bound `CompiledContext`. It implements dream_build 7.1-7.5 for the *pure* part of context assembly only: no I/O, no retrieval, no provider call, no credential access and no secret fields. `yantra.context.assembly` is the narrow host bridge that derives segments from typed runtime messages.

## Contract

`SegmentSpec` is the caller-supplied description (`segment_id`, `kind`, `role`, `provenance`, `sensitivity`, optional `source_ref`/`source_version`/`owner_id`/`retrieved_at`, `content_ref_or_text`, `priority`, `required`). `compile_context` derives the rest.

Compiled per-segment fields follow the approved schema: `segment_id`, `kind`, `role`, `provenance`, `trust`, `sensitivity`, `content_ref_or_text`, `estimated_tokens`, `priority`, `required`. `CompiledContext` carries `schema_version`, `strategy_version`, `ordered_segments`, `tool_schema_refs`, `token_estimate`, `reserved_output`, `context_hash` and `omitted_refs`.

## Trust and provenance

- `trust` is derived from declared provenance: only `ProvenanceSource.HOST` is `TRUSTED`; user, model, tool and external content is `UNTRUSTED`.
- `system` and `developer` roles require host provenance, so a text field cannot elevate its own role by claiming to be a system message. Injected instructions (email, skill, webpage, retrieved memory) stay data.
- `policy` segments must be host-authored system/developer content; `objective` segments must be user-authored; approval previews and unresolved calls must be host-composed runtime records.

## Budget and trimming

- `ContextBudget` fixes `model_context_tokens`, the mandatory `reserved_output_tokens` and an optional `safety_margin_tokens`. Effective input capacity is the remainder.
- Mandatory material is: policy, objective, approval preview, unresolved call, plus any segment marked `required` (for example a required tool schema), plus the output reserve. If it does not fit, `compile_context` raises `ContextBudgetExceededError` instead of trimming or switching models.
- Optional segments are admitted in deterministic `(priority, kind rank, segment_id)` order; lowest priority is discarded first. Discarded segments are recorded whole in `omitted_refs`.
- Emitted segments are ordered canonically by `(kind rank, segment_id)`, so permutations of the same input yield identical segments and an identical `context_hash`.
- `token_estimate` always includes the retained segments plus `reserved_output`.

## Sizes and estimation

- Text is capped at 65 536 UTF-8 bytes, tool schemas at 32 768 bytes and a compilation at 256 segments, before any estimation runs.
- The default `ConservativeTokenEstimator` counts one token per UTF-8 byte. Configure a safety margin for message framing. A provider-aware `TokenEstimator` can be injected and the resulting estimate is covered by the digest.
- References are never dereferenced: the estimator scores the reference string only.

## Tool schemas

Tool schemas are validated canonical JSON (`ToolSchemaContent`) and are indivisible: a schema that does not fit is omitted whole, never truncated, and `tool_schema_refs` lists only retained schemas.

## Digest

`context_hash` is the canonical SHA-256 digest over the strategy version, the budget, the retained segments, their schema refs, the omissions, the token estimate and the output reserve. Any change to content, trust, ordering, estimation or omissions changes the digest.

## Errors

- `ContextContractError` — invalid segment, duplicate id, trust/role violation, invalid or oversized schema, oversize text, no active user objective.
- `ContextBudgetExceededError` — mandatory material plus output reserve exceeds capacity. Raised before any provider call.
- `ContextModelLimitUnavailableError` — the selected model's real context window is unknown while compilation is explicitly enabled.

## Runtime assembly (local request boundary)

`AgentExecutionEngine(context_settings=RuntimeContextSettings(...))` is an explicit opt-in. Without it the engine sends exactly the requests it sent before; `estimated_input_tokens` stays unset.

When enabled, every model turn is assembled from the typed messages already held by the loop:

- host `system`/`developer` messages become trusted mandatory policy segments;
- the most recent user message becomes the mandatory active objective;
- every other message becomes optional history, grouped so an assistant tool-call message and its tool results are one indivisible unit; a unit with an unanswered call is marked required so pending evidence cannot be dropped;
- authorized tool schemas from the existing `_schemas` selection become mandatory schema segments for budgeting only and are forwarded unchanged through the gateway's typed `tools` channel.

Capacity is the smaller of the model context window and any remaining run token budget. `ModelGateway.describe` reads local model metadata. The configured output reserve is capped by the model's known output limit, and the gateway request uses that reserve or any tighter scheduler limit. An unknown context window refuses the request.

A refusal settles the run as `FAILED` with `error_code` `context_budget_exceeded`, `context_window_unavailable` or `context_contract_error` and termination reason `TOKEN_BUDGET`, before any provider call. Admitted requests pass the compiled message list and its input-token estimate to the gateway; tool schemas are not repeated as message text.

Known limits: one history unit must fit the inline 65 536-byte segment cap (larger host content must be split or referenced by a pagination layer); message framing is covered by the optional safety margin; no retrieval, summarization, redaction or provider-aware tokenizer is performed here.

## Not in this slice

Provider-aware tokenizers, caches, memory/history retrieval, summaries, redaction and provider request rendering. The compiler is pure so those layers can compose it without changing these contracts.
