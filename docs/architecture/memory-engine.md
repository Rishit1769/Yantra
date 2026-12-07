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
  Gate -->|allowed| Store[Persistence port - pending]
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

## Pending work

The keyword index itself (`MemoryCandidatePort` implementation), owner-scoped persistence (SQLite FTS5 / PostgreSQL full text), optional authorized embeddings, durable tombstone invalidation and the production adapter that re-applies revocation after restore are not implemented here. No memory provider is called and no persistence is activated.

See [context engine](context-engine.md), [memory storage](../database/memory-storage.md), and [feature policy](../features/memory.md).
