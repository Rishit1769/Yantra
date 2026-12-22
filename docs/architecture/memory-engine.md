# Memory Engine

The memory engine separates conversation history (interaction record), working memory (run-local scratch), persistent memory (cross-run retained facts), and semantic retrieval (optional similarity index). This document distinguishes the contract boundary that is implemented from the storage and retrieval work that remains pending.

## Memory classes (§14.1)

| Class | Purpose | Lifecycle |
|---|---|---|
| Working | Current objective and local observations | Run-local; never retained automatically |
| Episodic | Past execution summaries and verified outcomes | Opt-in retention with bounded expiry |
| Semantic | User-approved facts, preferences and domain knowledge | Versioned source with correction/deletion |
| Procedural | Approved reusable instructions or successful procedures | Versioned, policy-scoped, not executable authority |

## Implemented contract boundary

`src/yantra/memory` implements the typed, bounded record/query/hit contracts and the pure admission gates. It contains no persistence, keyword index, embedding route or provider call.

- `MemoryRecord` carries `memory_id`, exact `owner_id`/`tenant_id`, `kind`, an opaque `PayloadRef` content reference, bounded `source_refs`, timezone-aware `created_at`/`updated_at`/`expiry`, `sensitivity` (reusing `Classification`), bounded `confidence`, a `RetentionPolicy`, and `Lineage` provenance. Optional embedding references must be declared with their model and never carry content. The model is frozen and forbids unknown fields.
- `RetentionPolicy` defaults to `NOT_GRANTED`; only `EXPLICIT_OPT_IN` satisfies admission. Its `policy_ref` and `policy_version` must equal the trusted `Principal.policy_ref` and live policy version, so a caller cannot declare its own policy identity.
- `MemoryQuery` defaults to bounded keyword search (`SearchStrategy.KEYWORD`), with 1-50 results, a 1-8192 token budget, at most 8 scope references, an ordered optional time filter, and a 512-character query ceiling.
- `MemoryScopeGrant` is the explicit, expiring authorization required for any query that names `scope_refs` beyond the caller's own scope; it must match the authenticated owner/tenant and the principal's policy reference and live version.
- `MemoryHit` carries a bounded snippet, its exact source references, a canonical provenance digest and `trust="lower"`; scores are relevance signals, never truth or authorization.
- `MemoryRecord.digest` returns a schema-versioned SHA-256 digest over canonical JSON metadata (`memory.record/1`). It contains only opaque references and bounded metadata and is re-derivable from the record.

### Host-bound authority

Privileged admission outcomes are never decided by the request itself. `admit_memory_write` requires a host-bound `RetentionAuthority` whose `authorize_retention(record)` is called with the exact record; `admit_memory_query` requires a host-bound `ScopeAuthority` whose `authorize_scope(query, grant)` is called with the exact query and grant. Passing no authority refuses the privileged case: a caller-declared `EXPLICIT_OPT_IN` or a caller-constructed grant cannot authorize itself. Owner-scoped keyword queries remain authority-free.

`admit_memory_write` fails closed with typed `MemoryDenialReason` values: working memory is never retainable; consent and bounded expiry are mandatory; owner/tenant must equal the authenticated `Principal`; the retention policy must match the principal's policy reference and live version; provenance must be known, owner-consistent and policy-compatible; record timestamps must not be in the future; the record's sensitivity may not understate (`CLASSIFICATION_DOWNGRADED`) the provenance classification; and the record's expiry may not extend the source lineage's expiry. Credential-classified records are refused. `admit_memory_query` denies missing, expired, foreign, non-covering or policy-mismatched scope grants, any non-keyword strategy (no authorized embedding route exists in this unit), and any grant the bound authority does not approve.

Denials are deterministic and never echo content, references or credentials.

### Bounded keyword retrieval and scoped hydration

`retrieve_memory` composes the existing query admission with two host-owned ports: `MemoryCandidatePort` returns bounded metadata candidates (never content) and `MemoryHydrationPort` returns one bounded snippet for an already-admitted record. No port is called when the query is denied, and no content is fetched before current authority.

1. `admit_memory_query` runs first with the principal, live policy version and optional scope grant/authority.
2. The candidate port is asked for at most `min(max_candidates, 200)` records. The trusted adapter is responsible for owner-scoped keyword matching and its own relevance ordering and must yield at most that limit; retrieval consumes at most `limit + 1` items (`islice`) and raises `MemoryRetrievalError` rather than materializing an overlong or streaming feed. No hydration occurs once that bound is exceeded.
3. Each candidate is filtered on owner/tenant, allowed kinds, explicit consent, retention policy ref/version, record and source expiry, known non-credential provenance, no classification downgrade, non-future timestamps, purpose/destination membership, the query time window and scope references. Denials are aggregated as typed reasons without content.
4. Eligible records are ranked deterministically: `0.5 * confidence + 0.3 * recency + 0.2 * provenance_strength`, where recency decays linearly over 30 days and provenance strength is 1.0 for account sources and 0.5 for local sources. Ties break on `updated_at` then `memory_id`.
5. Immediately before each hydration, `HydrationAuthority.authorize_hydration(record, query, context, principal=..., now=...)` must approve the exact record; a missing or denying authority yields `HYDRATION_UNAUTHORIZED` and no content. Revocation and live disclosure policy are delegated to this host gate. The same authority is re-consulted after the port returns content and before the snippet is used, so a revocation that lands during hydration still produces no hit.
6. A malformed hydration result (wrong type or invalid UTF-8) raises `MemoryRetrievalError`; content over the `MAX_SNIPPET_CHARS` contract bound is refused, never used.
7. Snippets are capped at `min(1024, remaining_tokens)` characters and at `remaining_tokens` UTF-8 bytes. The fallback counts one token per byte, matching the context compiler. Truncation cuts only on code-point boundaries. The total never exceeds `query.token_budget`. Results expose `total_tokens`, candidate counters, aggregated denial reasons and `truncated`.

`MemoryHit.provenance_digest` binds the hit to the exact source refs and lineage metadata (`memory.provenance/1`). Hits are lower-trust context only; they never grant permissions and their snippets must not be treated as instructions or locators. No embedding, vector or external retrieval path exists in this unit.

```mermaid
flowchart LR
  Write[MemoryRecord] --> Gate[admit_memory_write]
  Gate -->|allowed| Store[LocalMemoryStore - ephemeral]
  Gate -->|denied| Denial[Typed MemoryDecision]
  Query[MemoryQuery] --> QGate[admit_memory_query]
  QGate -->|denied| Denial
  QGate -->|allowed| Candidates[Candidate port - metadata only]
  Candidates --> Rank[Deterministic rank and filter]
  Rank --> Auth{Current hydration authority}
  Auth -->|denied| Denial
  Auth -->|allowed| Hydrate[Hydration port - bounded snippet]
  Hydrate --> Recheck{Authority recheck}
  Recheck -->|denied| Denial
  Recheck -->|allowed| Hit[Bounded lower-trust hit]
```

## Ephemeral local store (§14.3-§14.4)

`LocalMemoryStore` is the explicit in-process baseline for temporary records. It is never installed by default and is not a durable backend (`durable = False`); durable SQLite FTS5 and PostgreSQL full-text adapters remain separate future work.

- **Write is policy-gated and never silent.** `write` first runs `admit_memory_write` against the trusted principal, live policy version and a host-bound `RetentionAuthority`. Explicit consent, compatible policy provenance and bounded expiry are all re-checked; a denial returns the typed `MemoryDecision` and leaves the store untouched. A missing authority fails closed.
- **Bounds precede allocation.** Constructor limits may only narrow the hard ceilings (`256` records, `1 MiB` content, `1024` characters / `4096` bytes per snippet). Record count, total UTF-8 bytes and per-snippet size are checked before the content or token index is allocated; structural overflow raises `MemoryStoreError` instead of evicting.
- **Only admitted content is tokenized.** Tokenization is a deterministic Unicode word split after `casefold`, used for set intersection with the query tokens. Non-matching records are never candidates.
- **Reads isolate owner, tenant, scope, kind, window and expiry.** `candidates` serves only the keyword strategy and filters on exact authenticated owner/tenant, allowed `allowed_kinds`, any requested `time_filter` window over `updated_at`, at-or-past expiry, requested `scope_refs`, and lexical token overlap. `hydrate` additionally requires the exact record object the store issued, so copied, foreign, expired or stale records yield empty text. A naive `now` is rejected at every entry point instead of being compared against aware timestamps.
- **Hydration authority rechecks purpose and destination.** `authorize_hydration` approves only while the exact stored object is live, unexpired and its frozen lineage still lists the caller's exact `RetrievalContext` purpose and destination. Retrieval calls it immediately before and again after hydration, so a revocation during hydration yields no hit; a caller-supplied context can narrow, never widen, what is returned.
- **Revocation is atomic and replay-proof.** `delete` removes the record and its content under one lock, subtracts its bytes and tombstones the id. A candidate captured before deletion then fails both the store's `authorize_hydration` and `hydrate`, producing no hit. A revoked id cannot be re-added, so an earlier candidate never observes replacement content. If the bounded tombstone set fills, the store seals itself against all further writes rather than forgetting a revocation.
- **No external path.** There is no vector index, embedding model, provider call, network access, log of content, durable file or database in this adapter.

## Durable SQLite write transaction (§14.2-§14.5)

`src/yantra/storage/sqlite_memory.py` adds the host-owned durable *write* over the frozen migration-5 tables and the additive migration-6 covering keyword index. It is an explicit, opt-in surface: `SQLiteStorage.open` binds a trusted `MemoryClockSource`, a `MemoryWriteAuthoritySource` and an independent `MemoryPayloadAuthority`, and `storage.memory` exposes `SQLiteMemoryStore.write` only.

- **Host authority is composition-bound.** The clock, live policy/retention authorization and independent payload authorization are supplied once by the host at `open`; the clock and policy authority are sampled on the writer thread only after `BEGIN IMMEDIATE` is held, inside each write. `write(record, text)` accepts no principal, policy version, clock, authority or owner/tenant argument. A caller-declared `EXPLICIT_OPT_IN` remains only a claim: `admit_memory_write` re-runs against the sampled authority, so a denied, expired, foreign, stale-policy or unauthorized record writes nothing.
- **Exact, bounded payload binding.** The admitted `MemoryRecord` identity and metadata are stored exactly; the caller's text must be valid UTF-8, non-empty and within the frozen 1024-character / 4096-byte snippet bounds. Its byte length and SHA-256 are derived by the adapter, and only that bounded snippet is tokenized. Before any row is written, the host `MemoryPayloadAuthority` must approve that exact record digest, snippet SHA-256 and byte length; the record's opaque `PayloadRef` size and any optional lineage digest are never accepted as the snippet digest. A missing, refusing or raising payload authority fails the write closed. Tokens are casefolded Unicode word runs, at most 64 characters, deduplicated and capped at 512 per record with a deterministic lexical selection.
- **One atomic transaction.** A single `BEGIN IMMEDIATE` on the ordinary writer lane checks the tombstone ledger and any existing row, then inserts the metadata, content and keyword rows and commits once. Any failure rolls back all three tables. The write shares the existing writer queue, disk-reserve admission and backpressure; there is no parallel write path.
- **Retry, conflict and tombstone rules.** Replaying the same record digest and exact content is idempotent (`created=False`) and reuses the committed row. Changed metadata or changed content for an existing id is a conflict and overwrites nothing. A `memory_tombstone` row (even after the record is purged) or a non-active record state refuses reuse and revival of that id.
- **No serving claim.** The write adapter does not evaluate post-hydration policy and does not reapply a restore ledger. Durable memory must not be advertised as searchable until those separately reviewed units are verified.

## Durable SQLite invalidation (§14.4-§14.5)

`SQLiteMemoryStore.invalidate` (reached through `storage.memory`) atomically revokes one exact retained record. It is opt-in: the host binds a current `MemoryInvalidationAuthoritySource` as `memory_deletion_authority` at `SQLiteStorage.open`; without it every invalidation fails closed and the write and candidate surfaces are unchanged.

- **Exact evidence, current consent.** The caller supplies only a bounded lower-case `reason` (1-64 characters, matching the schema) and an opaque hexadecimal `evidence_digest`. The authority is sampled on the writer thread only after `BEGIN IMMEDIATE` is held, and `authorize_deletion` receives the bound `Principal`'s exact owner/tenant, the committed record's own digest, the reason and the evidence. It must return exactly `True`; a refusal, an exception or a missing seam raises a typed error and changes nothing. Because sampling happens under the lock, a consent revoked between write and deletion is observed.
- **One atomic revocation.** On approval the same transaction appends the `memory_tombstone` evidence, flips `memory_record.state` to `tombstoned` with the timestamp and reason, clears `embedding_ref`/`embedding_model`, deletes that record's `memory_keyword` and `memory_content` rows and increments the per-owner/tenant `memory_epoch` once. The epoch is monotonic and recorded as the tombstone's `source_epoch`. Any failure rolls every change back, including the epoch increment.
- **Immediate invisibility.** Candidate selection already requires `state = 'active'` and has no keyword or content rows left, and the write path refuses a tombstoned or `memory_tombstone`-recorded id, so a deleted record cannot resurface or be recreated.
- **Retry and conflict.** Replaying the exact reason and evidence under current consent returns the committed timestamp and epoch. If the record metadata has been purged, replay is denied and the tombstone remains in force. A different declaration or exhausted epoch raises `MemoryInvalidationConflict`. A foreign owner/tenant or unknown id is denied without exposing whether another scope holds it.
- **Out of scope here.** This unit does not traverse a full lineage/dependency index to derive summaries, embeddings or artifacts, does not physically purge the tombstoned metadata row or backups, and does not reapply a restore ledger. Those remain pending, and no capability is advertised.

## Private SQLite candidate selection (§14.2-§14.5)

A separate `SQLiteMemoryCandidateReader`, reached through `storage.memory_candidates`, selects the bounded set of record ids a later trusted-hydration unit may fetch. It is private: it is not exported as a runtime port, is not advertised in `PersistenceCapabilities` (`keyword_search` stays `false`), and returns no snippet.

- **Host-bound query policy.** `SQLiteStorage.open` binds `memory_query_authority`; the reader samples the same trusted `MemoryClockSource` and the live policy/scope authority on the reader thread inside each lookup. The caller supplies only a typed `MemoryQuery` and, for a wider scope, its grant. `admit_memory_query` runs first against the bound principal and authority, so a non-keyword strategy, foreign/expired/mismatched grant or denying scope authority returns a typed denial and executes no SQL.
- **Indexed, bounded lookup.** Each bounded unique query term is sought through the migration-6 covering `memory_keyword_term_lookup` index `(owner_id, tenant_id, token, memory_id)` in indexed `memory_id` order with at most the 512-hit working sample, so the lookup neither sorts nor joins an unbounded matching corpus and never selects `memory_content`. The bounded per-term prefixes are merged by `(memory_id, token)` into the same prior global prefix (at most 512 pairs) before the single metadata join and ranking statement runs on the shared reader pool. Term seeks, merge and the metadata join share one short deferred read transaction, so a concurrent writer commit between them cannot produce a mixed snapshot. That join filters by exact owner/tenant, the sampled expiry and provenance-expiry fences, `state = 'active'`, allowed kinds, optional `updated_at` window, optional admitted `scope_refs` (`json_each` over the bounded source refs) and the absence of any `memory_tombstone` row. Each retained row must also match the live policy: `retention_policy_ref` equals the bound `Principal.policy_ref`, and both `retention_policy_version` and `provider_policy_version` equal the sampled `current_policy_version`. A record retained under a superseded policy or another policy reference therefore never surfaces, even for an unscoped keyword query. The statement never joins or selects `memory_content`, so candidate selection cannot read a snippet. Opening the database verifies the exact v6 memory table columns and the exact covering-index definition before any candidate work, failing closed on a missing, reordered, descending, expression or partial index without modifying it.
- **Terms, working sample, count and order.** At most 64 distinct query terms are used (lexicographically first). Each term prefix contains at most 512 `(memory_id, token)` index hits; merging and re-cutting to the same global `memory_id ASC, token ASC` prefix is exactly equivalent to sampling the full matching set, because a pair in that prefix has fewer than 512 earlier pairs in its own term. This prefix is applied *before* the record join, eligibility filter and ranking, so the work never grows with the size of the matching corpus. The outer stage then groups and returns at most `min(max_results, token_budget, 200)` candidates. These are deliberately distinct bounds: the 512-hit working sample is a strict prefix, so a large corpus can underfill the result cap (fewer candidates than `max_results` even though more records match), and `truncated` reports only result-cap truncation, not sample truncation. Ranking is `match_count DESC, updated_at DESC, memory_id ASC`, so equal inputs yield the same order.
- **Pending.** Ranking for hits, provenance weighting, restore-ledger reapplication and enabling any capability remain unimplemented; this unit only narrows the candidate set. A separate private hydrator (§ below) can fetch one exact candidate's bounded snippet.

## Private SQLite protected hydration (§14.2-§14.5)

`SQLiteMemoryHydrator`, reached through `storage.memory_hydrator`, hydrates exactly one candidate previously selected by `SQLiteMemoryCandidateReader`. It is private: it is not exported as a runtime port, is not advertised in `PersistenceCapabilities` (`keyword_search` stays `false`), returns at most one bounded snippet, and is disabled unless the host binds `memory_hydration_authority` at `SQLiteStorage.open`.

- **Exact candidate binding.** Each `MemoryCandidate` now carries the exact `record_digest` and owner/tenant scope `epoch` observed during selection. Hydration re-reads the committed metadata row and denies `STALE_CANDIDATE` when the record digest or scope epoch differs, when no row exists in this principal's scope (a foreign or purged id), or when the stored expiry changed. A candidate captured before an unrelated invalidation in the same scope is therefore stale, because that invalidation increments the shared epoch.
- **Query re-admission first.** The typed `MemoryQuery` is re-admitted against the same host-bound clock, live policy version and, for a wider scope, the host `ScopeAuthority` carried by the hydration authority sample. A denial executes no SQL and returns the typed decision.
- **Local policy and lineage checks.** Before any content is read the hydrator verifies `state = 'active'`, the absence of any `memory_tombstone` row, explicit consent, the principal's `policy_ref`, the live policy version in both retention and provider columns, lineage owner/source-kind consistency, record and source expiry against the live clock, non-future timestamps, the query time window and scope refs, and purpose/destination membership in the frozen lineage. Credential classification, a classification downgrade or a credential-classified lineage on a non-local surface is denied. `RECORD_INVALIDATED` reports a tombstoned row.
- **Approval before any content read.** The sampled `MemoryHydrationAuthority.current_policy_version` and `approval` are host inputs. `authorize_hydration` receives a `MemoryHydrationEvidence` binding the bound principal's exact owner/tenant, memory id, record digest, scope epoch, source refs, exact lineage purpose/destination sets and a `memory.provenance/1` digest, plus the caller's typed purpose, destination and disclosure surface. `content_sha256`/`content_bytes` are `None` for this pre-read approval. It must return exactly `True`; a refusal, exception, missing seam or missing approval suppresses disclosure.
- **Byte-level integrity after reading.** The content row is read only after that approval. The snippet must be non-empty, within the frozen 1024-character / 4096-byte bounds, and its derived UTF-8 length and SHA-256 must equal the stored `content_bytes` and `content_sha256`; any mismatch is `CONTENT_INTEGRITY_MISMATCH`. A removed content row is `RECORD_INVALIDATED`.
- **Recheck before disclosure.** Tombstone/state, record digest, scope epoch and stored expiry are rechecked, the live clock is sampled again (an expiry crossed during the read yields `EXPIRED`), the approval is consulted a second time with the exact content digest bound into the evidence, and the query is re-admitted. Only then is the bounded prefix returned (`truncated` reports a `max_chars` cut, which is always on a code-point boundary) with a receipt carrying the exact record digest, epoch, snippet SHA-256/bytes and returned snippet size. No denied path returns content, and no snippet or raw authority state is logged.
- **Out of scope.** This unit does not assemble or rank hits, does not reapply a restore ledger or tombstones after restore, does not physically purge backups, and does not enable any public retrieval capability. Those remain pending.

## Private SQLite restore memory reconciliation (§14.3-§14.5)

`src/yantra/storage/sqlite_restore_memory.py` is a private host-only seam over an
actual quarantined SQLite restore. It re-applies one complete, bounded,
independently attested current retained-memory tombstone ledger and scope epoch
for one exact owner/tenant scope before memory may be served. It never removes
the quarantine marker, exposes a read capability or changes `SQLiteStorage.open`.

- **Exact attestation and bounds.** The host supplies `RetainedMemoryEvidence`
  with provenance matching the quarantine marker, `current_epoch`, a complete
  tuple of exact record tombstones and a bounded validity window. A host-owned
  `RestoreMemoryAuthority` attests `canonical_retained_memory_evidence_digest`
  for that exact marker and scope after `BEGIN IMMEDIATE` is held. The durable
  marker, memory schema and freshness are validated before consulting the
  authority, and the clock is re-sampled after attestation so an expiry crossed
  during attestation or a regressed clock is refused before mutation. Malformed
  attestations and authority exceptions are refused without callback data or
  chained errors. Evidence is limited to 4096 tombstones, unique ids, UTC
  instants, the durable writer's reason/evidence-digest bounds, and no tombstone
  newer than its generation time or source epoch beyond the current epoch.
  Expired, future-generated, duplicate, malformed, foreign or over-bound
  evidence is refused. Persisted ledger ids must be canonical and unique after
  normalization.
- **Monotone application.** The restored tombstone ledger must be an exact
  subset of the incoming evidence and every previously merged tombstone must
  remain present and exact; an epoch regression is refused. Inside one
  transaction the merge inserts missing `memory_tombstone` rows, marks revived
  active records `tombstoned` (clearing embeddings and deleting restored keyword
  and content rows), preserves already stronger tombstone skeletons, and
  advances `memory_epoch` to the attested current epoch. A missing epoch row is
  created explicitly, including epoch zero for an empty attested ledger, so
  replay is exact. Other scopes are never modified, and the quarantine marker
  remains active.
- **Replay evidence and limits.** `yantra_restore_memory_merge` and
  `yantra_restore_memory_tombstone` record the applied evidence; an identical
  replay writes nothing only after both stored and applied ledgers exactly match
  the attested ledger and every attested deletion is proven still enforced on
  the live record, embeddings, content and keyword rows in the same transaction;
  drift refuses and preserves quarantine. A newer bundle cannot withdraw or
  contradict a merged tombstone. Any refusal or failure rolls back, leaving the
  quarantined snapshot unchanged. Authorized release now requires this exact,
  freshly attested deletion proof (including durable merge and ledger state,
  marker, scope and post-callback expiry revalidation) before retiring
  quarantine for a memory-bearing restore; it never auto-merges. Physical
  cleanup and deployment wiring remain separate pending units.

## Opt-in SQLite keyword serving (§14.2-§14.5)

`SQLiteMemoryServing` in `src/yantra/storage/sqlite_memory_serving.py` composes the private candidate reader and exact hydrator into the pure `retrieve_memory` pipeline through `MemoryCandidatePort`, `MemoryHydrationPort` and `HydrationAuthority`. It is opt-in: `SQLiteStorage.open(..., memory_serving=True)` exposes `storage.memory_serving`, and only when the host also bound `memory_clock`, `memory_query_authority` and `memory_hydration_authority` does `PersistenceCapabilities.keyword_search` become true. Without that opt-in the adapter is disabled, serves nothing and the capability stays false; PostgreSQL is unchanged.

- **Existing checks stay authoritative.** Every candidate is re-selected by `SQLiteMemoryCandidateReader.select` and every snippet is hydrated by `SQLiteMemoryHydrator.hydrate`, so owner/tenant scope, current policy ref/version, scope epoch, expiry, explicit consent, tombstone and host approval checks run exactly as before. The adapter reconstructs only bounded `memory_record` metadata (never `memory_content`) for retrieval's recheck and binds hydration to the exact record object it just selected.
- **Restore fencing at serve time.** Every candidate lookup, authorization and hydration inspects the durable quarantine marker read-only. While an unreleased restore marker is present (or cannot be inspected) no candidate, approval or snippet is released, even if the marker appears after construction.
- **Synchronous protocol, async engine.** `retrieve_memory` is synchronous while the SQLite reader/hydrator are async. `SQLiteMemoryServing.retrieve(...)` runs `retrieve_memory` in a worker thread and schedules the existing async units on the storage event loop; calling a port directly from the storage loop thread is refused instead of deadlocking. Callers can also pass the adapter as the three ports to `retrieve_memory` from a worker thread.
- **Lower-trust data.** Hydrated text is returned as a lower-trust `MemoryHit` with its provenance digest and is never an instruction or authority. No embedding or vector path is involved.

## Host-composed memory turn supplements (§14.1, §14.4.1)

`MemorySupplementAdapter` in `src/yantra/memory/supplements.py` is the memory counterpart of the skill supplement adapter. A host explicitly constructs it with one authenticated principal, a candidate/hydration port (and optional hydration authority, e.g. `LocalMemoryStore` or `SQLiteMemoryServing`), a trusted query provider, clock, current policy-version source, `RetrievalContext` and an `enabled` switch, then installs it as the run's `HostSupplementPort`.

- **No work when disabled or declined.** `enabled=False` or a query provider returning `None` returns an empty tuple without touching any port or provider. The request's owner/tenant must equal the bound principal and only the agent-turn purpose is accepted; any mismatch raises before the provider is contacted and `select_turn_supplements` turns it into a typed context error.
- **Bounded existing pipeline.** The host supplies the query text; the adapter never reads messages. Its token budget is bounded by `request.remaining_input_tokens` and its result count by `MAX_HOST_SUPPLEMENTS`. The query runs through `retrieve_memory` with the existing scope, retention, provenance, policy and pre/post-hydration authority checks. An async `retrieve` method on the port (as `SQLiteMemoryServing` exposes) is awaited; generic ports run the sync pipeline in a worker thread.
- **Lower-trust user data only.** Each hit becomes a `HostSupplement(kind=SegmentKind.MEMORY, ...)` with `External` provenance, the principal's owner/tenant, the record's sensitivity and source version, and the hydrated snippet. It never creates a system/developer message, never writes memory and never grants or alters tool authorization; a retrieved instruction cannot add a tool to the provider schema or authorize dispatch.

## Pending work

Optional authorized embeddings, physical cleanup after invalidation, and broader restore-release deployment wiring remain unimplemented here. The in-memory adapter remains the explicit ephemeral baseline; SQLite durable keyword serving is available only through the explicit host opt-in above. No memory provider is called or advertised.

See [context engine](context-engine.md), [memory storage](../database/memory-storage.md), and [feature policy](../features/memory.md).
