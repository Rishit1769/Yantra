# Bounded Context Compiler

Status: implemented and unit-tested (`YANTRA-002`-era F04 slice). The local runtime request boundary now composes it behind an explicit opt-in; the bounded host-definition cache covers the 7.3 reuse line. Remote retrieval, vector/memory caches and provider-aware tokenizers remain separate work.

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
- `assembly` adds earlier raw-input guards than the pure compiler, so hostile or accidental payloads are refused before canonical JSON rendering, regex tokenization, schema ranking or any estimator call:
  - the classified units plus supplied schemas plus supplements may not exceed `MAX_SEGMENTS`; this reproduces the compiler's cap exactly, so every previously compilable request still compiles;
  - one message body above `MAX_SEGMENT_CONTENT_BYTES` (checked per text block, and in UTF-8 bytes per message) is refused, because its rendered unit could never fit the inline segment cap;
  - the raw window is capped before iteration at `MAX_INPUT_MESSAGES` (`MAX_SEGMENTS * 16`) and total raw message text at `MAX_INPUT_TEXT_BYTES` (`MAX_SEGMENT_CONTENT_BYTES * MAX_SEGMENTS`).
- These guards never truncate: policy, the active objective and indivisible assistant/tool groups are classified first and either fit whole or the request fails with `ContextContractError`.
- The default `ConservativeTokenEstimator` counts one token per UTF-8 byte. Configure a safety margin for message framing. A provider-aware `TokenEstimator` can be injected and the resulting estimate is covered by the digest.
- References are never dereferenced: the estimator scores the reference string only.

## Tool schemas

Tool schemas are validated canonical JSON (`ToolSchemaContent`) and are indivisible: a schema that does not fit is omitted whole, never truncated, and `tool_schema_refs` lists only retained schemas.

`assemble_request_context` distinguishes required from optional schemas. `required_tool_names=None` keeps the original standalone contract: every supplied schema is required. An explicit sequence marks only those names (intersected with the supplied, already-authorized schemas) as mandatory; every other supplied schema is optional. A required name that current policy excluded is never fabricated or forwarded. Optional schemas are ranked deterministically by task match (shared words between trusted name/description and the active objective), then complete-schema token cost, then name, before the compiler admits them whole into the remaining budget. Provided schemas are still forwarded in their original trusted order, and the required set is unchanged when policy denies a name.

`RuntimeContextSettings.tool_capability_tags` is the optional host-owned mapping from tool names to bounded capability tags. Tags are trimmed, case-folded, validated as bounded identifiers and deduplicated; invalid keys, malformed tags, more than 16 tags per tool or more than 128 mapped tools are refused with validation errors before any request is assembled. Only currently supplied authorized optional candidates are indexed: a tag entry for an unauthorized, omitted or absent tool adds nothing, and missing tags preserve the exact existing metadata/cost/name ordering and context hash. Indexed tag terms reuse the active objective's intent terms and join the schema's name/description match words before the existing complete-schema cost and name tie breakers. Tags never infer authorization, add a schema, alter required-schema or protocol-pair behavior, affect schema token cost, or appear on the provider wire.

`RuntimeContextSettings.tool_dependencies` is the optional trusted host-owned mapping from an authorized tool name to the bounded direct dependency tool names it requires. The metadata is structural only: it never authorizes a tool, and missing metadata preserves the exact existing ordering, omissions, digest and provider schemas.

- Structural validation bounds the mapping to 128 tools and 16 direct dependencies per tool, checks bounded tool-name identifiers and deduplicates normalized names. Settings are revalidated at assembly, so a copied or tampered settings object is refused with `ContextContractError` before any schema is ranked or compiled.
- Only the dependency graph reachable from currently authorized supplied schemas is relevant. Cycles, depth beyond 16 edges and closures beyond 256 distinct dependencies in that relevant graph are refused generically with `ContextContractError`. Unrelated metadata entries are neither traversed nor able to block disclosure.
- Required tool names expand to their complete authorized transitive dependency closure **before** the compiler's budget check. If any transitive dependency of a mandatory schema is missing or excluded by policy, assembly refuses generically before any provider call and never names the forbidden tool. A disallowed tool is never fabricated, promoted or disclosed.
- An optional tool whose transitive dependency closure contains any missing or forbidden name is structurally ineligible and is never admitted or rendered. Eligible optional candidates are ranked only by the existing task-match, complete-schema cost and name order; tag terms still affect optional ranking only.
- `compile_context` accepts an optional `segment_dependencies` map and admits each optional candidate's complete transitive closure atomically using the same single compiled token estimate and admission loop. If the whole incremental closure does not fit the remaining input capacity, the candidate is omitted whole; no partial closure is admitted. A dependency already admitted or already mandatory is charged once, so shared dependencies cost once and authorized dependency tools remain independently eligible under their own rank. Omission refs, canonical ordering and the digest still derive from the retained and omitted segments.
- With no dependency metadata (or only unrelated entries) the compiler takes the unchanged per-segment admission path and produces the same ordering, omissions and `context_hash` as before this slice. Provider schemas are still forwarded complete in their original trusted authorized order.

## Digest

`context_hash` is the canonical SHA-256 digest over the strategy version, the budget, the retained segments, their schema refs, the omissions, the token estimate and the output reserve. Any change to content, trust, ordering, estimation or omissions changes the digest.

## Definition cache (7.3)

`yantra.context.definitions` implements the specified reuse of immutable host definitions. `DefinitionCache(principal)` is bound at construction to the authenticated host `Principal` and retains `DefinitionPayload` values (agent or skill kind, name and bounded body) under a `DefinitionKey` of `(owner_id, tenant_id, version, digest)`.

- The cache is scoped to the principal's owner and tenant. A key outside that scope is treated exactly like a missing key: `get` returns `None`, `discard` returns `False`, and `put` raises `ContextContractError` before any digest work or storage. Retained keys are all inside the bound scope, so `keys()` cannot enumerate another owner or tenant.
- Within scope, `get` only returns the exact `(version, digest)` identity, so no cross-version reuse is possible.
- `put` recomputes the canonical SHA-256 digest from the payload and compares it with the supplied key. A mismatch raises `ContextContractError` and leaves the cache untouched: the key is never rewritten and no substitute entry is stored.
- Only `ProvenanceSource.HOST` definitions are accepted; user, model, tool and external content, caller request text and authorization decisions are never cached.
- `max_entries`, `max_bytes` and a per-entry `max_entry_bytes` are enforced before insertion. Oversized payloads are refused before an entry is allocated, and eviction removes the least recently used entry first in a deterministic access order.
- The cache is pure in-memory state: no I/O, persistence, retrieval or provider call. It is not yet wired into runtime assembly, which does not currently receive definition entries.

### Scoped reuse with live authorization (7.5)

`ScopedDefinitionCache` is the host accessor layered over that same bounded cache; it adds no second store. It binds one `DefinitionCache` and one host `DefinitionAccessAuthority`.

- Insertion requires a `DefinitionAdmission` naming the exact grant ref/digest, source revision, model/tokenizer version, purpose/destination and an absolute `expires_at`. It is metadata, never authority: the accessor stores it with the entry and nothing is inferred from it.
- Every served hit must present an admission identical to the stored one and is checked in this order: owner/tenant scope, exact binding match, expiry against the injected host clock, canonical digest recomputation, then the host authority. A wrong scope, stale grant/revision/model/purpose, expiry, digest mismatch, authority refusal or authority error all look exactly like a miss. The guarded API accepts no per-call `now`, so a caller cannot defeat expiry; only the clock injected at construction is consulted.
- The authority is consulted on every hit, including repeats; it is never cached. A refusal or an exception discards the entry, so a revoked definition can be served by neither a later hit nor the accessor listing, and it also disappears from the underlying cache keys. Authority messages and exception text are never surfaced; the caller sees only absence.
- `keys()` applies the same expiry, canonical digest and live authority checks as `fetch()`, so an independently revoked or tampered definition is absent from listing even before any fetch observes it. The accessor exposes no handle to the underlying `DefinitionCache`; there is no way to enumerate or read around expiry, lineage or authorization.
- Because the committed primitive keys entries by exact definition identity `(owner_id, tenant_id, version, digest)`, at most one live admission is retained per identity. Inserting the same identity under a different admission deterministically replaces the prior admission rather than introducing a second store; a fetch with the replaced admission is a miss.
- TTL is bounded at insertion: an already-expired admission is refused, and an expiry further than `max_ttl_seconds` (default `DEFAULT_DEFINITION_TTL_SECONDS`, ceiling `MAX_DEFINITION_TTL_SECONDS`) is refused.
- Explicit invalidation by exact key or by grant/source-revision/model-version/purpose filter removes matching admitted entries; an empty invalidation call is refused. `prune()` drops expired entries. Plain entries inserted through `DefinitionCache.put` are untouched and are never served by the accessor.
- Entry/byte caps, LRU eviction and digest verification are inherited unchanged; only host-authored immutable definitions are admitted, so no authorization decision, credential or protected retrieved payload enters the cache.

## Host-supplied supplemental segments (7.1-7.4)

`assemble_host_request_context` is the explicit host-owned entry for optional skill, memory, summary and history bodies. It is a seam, not a loader: the host has already resolved, authorized and bounded each source, and passes a `HostSupplement` record. No retrieval, persistence, ambient call or SDK route is added.

- `HostSupplement` carries `kind` (only `skill`, `memory`, `summary` or `history`), `owner_id`, `tenant_id`, `source_ref`, `source_version`, `retrieved_at`, `sensitivity`, `provenance` and `text`.
- The authenticated `Principal` is required. A supplement whose owner or tenant differs is refused with `ContextContractError` before any segment or message is built.
- The assembly boundary revalidates supplements and rejects credential-class content before provider rendering.
- Provenance is restricted to `user`, `tool` or `external`. `host` and `model` provenance are rejected, so supplemental data can never become trusted host instruction or reuse private model reasoning. Text is always rendered as a plain `user` message with no tool calls or results.
- Bytes and count are bounded before tokenization: at most `MAX_HOST_SUPPLEMENTS` records, `MAX_SUPPLEMENT_TEXT_BYTES` per body and `MAX_SUPPLEMENT_TOTAL_TEXT_BYTES` in total, using the existing UTF-8 length check.
- Supplements compile as optional, lowest-priority segments. They are trimmed before mandatory policy, the active objective, linked protocol evidence, tool schemas or higher-priority history. Only retained bodies are rendered, placed immediately before the active objective so the objective stays the last instruction.
- The frozen segment preserves resource id/version, owner (`UUID`), retrieval timestamp, source type (`kind`), sensitivity and provenance-derived trust, so all of these participate in `context_hash`. A repeated identical input yields the same digest; changing provenance or omissions changes it.
- With no supplements the entry returns exactly the same `AssembledRequest` as `assemble_request_context`, preserving existing standalone and runtime call shapes. Actual memory/skill composition and fetching remain later work.

## Derived-summary evidence (7.1-7.4)

`yantra.context.summaries.SummarySupplementAdapter` is the additive host-supplied summary seam over the existing optional `HostSupplement` path. It never generates, rewrites, stores or removes anything: the host supplies one typed `DerivedSummary` and the trusted caller supplies the injected host clock and a current `SummaryAuthorizationBinding`.

- `DerivedSummary` binds exact `owner_id`/`tenant_id`, `source_ref`, summary revision (`source_version`), timezone-aware `retrieved_at` and `expires_at`, finite `confidence` in `[0, 1]`, bounded text (same 16 384-byte cap as supplements), non-credential sensitivity, untrusted-only provenance (`user`, `tool` or `external`) and one to 128 ordered `SummaryReference` citations (`session_id`, `message_id`, `ordinal`). Segment kind is fixed to `summary`; duplicate references and malformed/oversized fields are refused by validation.
- `SummaryAuthorizationBinding.from_summary(...)` builds the exact binding a host supplies; it carries scope, resource id/revision, canonical summary digest and canonical digest over the ordered original references. It is metadata, never authority. `release(...)` checks schema validity, clock awareness, expiry against the injected clock only, principal/owner/tenant scope, exact binding lineage for the summary and all references, then asks the live `SummaryAccessAuthority` once. It checks the clock again before creating a supplement, refusing expiry or clock regression during authorization. Expired, stale, foreign, revoked, malformed, oversized or duplicate evidence fails with a sanitized `ContextContractError` before any supplement exists; authority or clock failures and their messages are never surfaced.
- On success `release(...)` returns an immutable `SummaryRecord` retaining the full validated `DerivedSummary` (including references, confidence and expiry), its digest and the existing `HostSupplement` value. The supplement keeps the legacy shape and renders only as an optional lowest-priority untrusted `user` message through `assemble_host_request_context`; it cannot become trusted policy, and existing trimming/budget and mandatory policy, objective, unresolved-call and tool-pair behavior are unchanged.

## Host supplement port (runtime wiring)

`AgentExecutionEngine(context_settings=..., supplement_port=...)` is the explicit host composition port for bounded, already-authorized supplemental records. It is an optional constructor seam; it is never discovered, never configured by the model or user, and performs no durable-memory retrieval of its own.

- `HostSupplementPort.supplements_for_turn(request)` is awaited at most once per model turn, and only when compiler-backed assembly is enabled. Composing a port without `context_settings` is refused with `ValueError` before any run, so no lookup can happen while assembly is disabled.
- `SupplementRequest` carries only authenticated scope and selected step facts: the fixed `SupplementPurpose.AGENT_MODEL_TURN`, the principal's `owner_id`/`tenant_id`/`instance_id`, the selected model, the zero-based `step_index`, the tool names authorized for that turn, the input capacity after subtracting the output reserve and safety margin, and the actual run `session_id` (optional so existing callers remain valid; the engine always populates it). No message text, tool payload, credential or approval value crosses the record.
- Selection requires a known context window and positive input capacity. An unknown window or an exhausted input budget refuses the turn before the port runs.
- Returned records must be `HostSupplement` values. Ownership, provenance, kind, credential rejection and byte/count bounds are revalidated by `assemble_host_request_context` before any provider call. A port that raises, returns a non-sequence, returns a foreign or credential-class record, or exceeds `MAX_HOST_SUPPLEMENTS` fails the turn closed with `ContextContractError` (`error_code` `context_contract_error`, termination reason `TOKEN_BUDGET`) and makes zero provider calls.
- Retained supplements stay optional lowest-priority segments: mandatory policy, the active objective, pending call evidence and required tool schemas are preserved, and trimming removes supplement bodies first.
- Without a port the engine calls the plain `assemble_request_context`, producing byte-identical requests to the previous runtime slice.

## Scoped history supplement (runtime adapter, 7.1-7.5)

`yantra.runtime.history_supplements.HistorySupplementAdapter` is the explicit host-composed adapter exposing one bounded SQLite history window per model turn as an optional `history` supplement. It is constructed with a principal-bound storage view (the bound `read_session_history_window` seam), the trusted `Principal`, one exact `session_id`, a live `HistorySelectionAuthority`, and explicit exclusive `after_ordinal`/`max_messages`/`max_bytes` bounds. It reads at most one window per turn through the existing `HostSupplementPort`; there is no pagination, fallback, scan, durable-memory access or additional source.

- Before any storage call, `supplements_for_turn` validates the `SupplementRequest`, requires its owner, tenant, instance, session and purpose to match the adapter's bound principal and exact session, and asks the host authority whether this turn may select history. The authority receives an immutable `HistorySelection` with the exact session, exclusive `after_ordinal`, `max_messages` and `max_bytes`. A foreign, missing or denied request fails closed with `ContextContractError` and zero reads.
- The adapter calls `read_session_history_window` exactly once with the bound session ID and its explicit cursor and limits. After the await it re-checks request scope, validates the returned window bounds and eligible text first, and reads the trusted clock before the final authority call. The final authority sees the same immutable selection plus the finite ordered record IDs selected for disclosure, so it can deny a revoked record; neither authority call receives message content, metadata or provider extensions. After the final authority nothing is awaited, read or consulted again, and a denial closes the turn with no supplement and no provider call; storage and authority errors are sanitized.
- Only ordinary visible `user`/`assistant` text is eligible. Any `system`/`developer`/`tool` role, tool call, tool result, non-text content block or empty body makes the whole window ineligible and is refused as one unit. Historic protocol calls/args/observations are never reconstructed, and historic trusted-role constraints are never promoted.
- The entire window is rendered as a single indivisible `HostSupplement` of kind `history` with untrusted `external` provenance and `user_private` sensitivity, using deterministic provenance digests and the injected host clock. `source_ref` binds the exact scoped selection and `source_version` binds the bounded window revision, so distinct sessions or windows do not share provenance. Only role labels and visible text are exported: message/session/call/provider identifiers, timestamps, metadata, provider extensions and private reasoning are not forwarded. The renderer counts UTF-8 bytes while it builds and refuses a window over `MAX_SUPPLEMENT_TEXT_BYTES` rather than joining a large body or truncating it.
- Through `assemble_host_request_context` the record remains optional lowest-priority untrusted `user` data and cannot become trusted policy. The active run's real protocol pairs, objective, mandatory policy, required tool schemas and budget behavior are unchanged. Without this explicit port, runtime behavior is unchanged.

## Errors

- `ContextContractError` — invalid segment, duplicate id, trust/role violation, invalid or oversized schema, oversize text, raw input over the pre-render count/byte ceiling, no active user objective.
- `ContextBudgetExceededError` — mandatory material plus output reserve exceeds capacity. Raised before any provider call.
- `ContextModelLimitUnavailableError` — the selected model's real context window is unknown while compilation is explicitly enabled.

## Runtime assembly (local request boundary)

`AgentExecutionEngine(context_settings=RuntimeContextSettings(...))` is an explicit opt-in. Without it the engine sends exactly the requests it sent before; `estimated_input_tokens` stays unset.

When enabled, every model turn is assembled from the typed messages already held by the loop:

- host `system`/`developer` messages become trusted mandatory policy segments;
- the most recent user message becomes the mandatory active objective;
- every other message becomes optional history, grouped so an assistant tool-call message and its tool results are one indivisible unit; a unit with an unanswered call is marked required so pending evidence cannot be dropped;
- authorized tool schemas from the existing `_schemas` selection become schema segments for budgeting. `RuntimeContextSettings.required_tool_names` (explicit host configuration, empty by default) marks which of them must fit; the rest are optional and ranked as described above. `RuntimeContextSettings.tool_capability_tags` is an optional bounded host mapping that can refine optional rank through normalized tag terms for currently authorized candidates only; tags never authorize, enter the provider wire or change mandatory behavior. `RuntimeContextSettings.tool_dependencies` optionally records trusted dependency metadata; mandatory closure expands before budgeting and optional candidates are admitted only as complete authorized closures under the same budget. Every schema forwarded through the gateway's typed `tools` channel is still complete and already authorized.

Capacity is the smaller of the model context window and any remaining run token budget. `ModelGateway.describe` reads local model metadata. The configured output reserve is capped by the model's known output limit, and the gateway request uses that reserve or any tighter scheduler limit. An unknown context window refuses the request.

A refusal settles the run as `FAILED` with `error_code` `context_budget_exceeded`, `context_window_unavailable` or `context_contract_error` and termination reason `TOKEN_BUDGET`, before any provider call. Admitted requests pass the compiled message list and its input-token estimate to the gateway; tool schemas are not repeated as message text.

Known limits: one history unit must fit the inline 65 536-byte segment cap (larger host content must be split or referenced by a pagination layer); message framing is covered by the optional safety margin; no retrieval, summarization, redaction or provider-aware tokenizer is performed here.

## Indexed history window (storage seam, 7.1-7.4)

`yantra.storage.sqlite_history.read_session_history_window` is the bounded history reader over the durable message log. It is exposed to hosts as `SQLiteStorage.read_session_history_window` and `BoundSQLiteStorage.read_session_history_window` (both through `_PrincipalBoundSQLiteOperations`): the host supplies the session id plus optional `after_ordinal`, `max_messages` and `max_bytes`, and the owner/tenant scope comes only from the already-bound storage view. The read goes through the shared bounded reader pool via `_engine.submit_read`, so reader-pool limits, shutdown refusal (`SQLiteClosedError`) and restore quarantine behavior are unchanged. It supplies the already-authorized chronological window that bounded assembly expects; it does not assemble, summarize or retrieve anything itself and is not wired into the runtime, storage protocol or `list_messages`.

- The bound `Principal` owner and tenant are re-checked with the adapter's existing scope test inside one short read transaction, so a foreign or absent session raises `RecordNotFoundError` exactly like a missing one, including from a `bind_principal` view with the same owner and another tenant.
- Rows are selected through `messages_session_order` by the stored append `ordinal` (`WHERE session_id = ? AND ordinal > ? ORDER BY ordinal LIMIT ?`), so pagination is stable and index-backed rather than timestamp-based or a full scan.
- Each SQL page is `LIMIT`-bounded and iterated lazily. A row's stored payload byte length is computed in SQL and checked against the window byte bound **before** the payload is decoded: a payload above the bound is projected as `NULL` so it never crosses the driver boundary into Python, and a corrupt stored payload raises `SQLiteIntegrityError` rather than returning a partial window.
- A window is returned only when complete: the caller receives an immutable `HistoryWindow` with messages, the total payload bytes, and a `next_ordinal` continuation cursor (`None` when the log ends).
- An oversized row encountered outside an open tool-call group stops the window at the last completed prefix. The cursor is the ordinal of the last returned message. A subsequent fetch after that cursor raises `HistoryWindowLimitError` with reason `message_exceeds_byte_bound`. When a tool-call group is open, the read fails closed with the same error because it cannot determine the oversized row's role safely.
- Tool-call units are indivisible: one assistant message with `tool_calls` plus the directly following tool messages answering those call ids form one unit. The window stops before a unit that does not fit the remaining budget; a unit that cannot fit a fresh bounded window raises the typed `HistoryWindowLimitError` with a stable reason instead of being split. A stored tool result that answers no open call raises `HistoryWindowIntegrityError` rather than being rendered alone.
- A non-zero `after_ordinal` that lands inside an assistant/tool group (the first row after it is a tool result) is refused with `HistoryCursorError` before any window is formed; the cursor error and integrity error carry no payload text or record ids.
- The established whole-session `list_messages` API and default runtime behavior are unchanged.

## Not in this slice

Provider-aware tokenizers, memory/history retrieval, summarization generation, summaries' durable storage, redaction, vector caches and provider request rendering. The definition cache is a standalone seam; runtime assembly does not consume it yet, and `assemble_host_request_context` accepts host-supplied records rather than composing memory or skills itself. The runtime supplement port selects those records per turn; concrete skill/memory adapters, concrete summary generation/loading, default admission, automatic history loading and durable retrieval remain separate work. The scoped history adapter reads one explicitly configured window from a host-supplied principal-bound SQLite view; it is not auto-wired into runtime composition or the generic storage protocol. The compiler is pure so those layers can compose it without changing these contracts.
