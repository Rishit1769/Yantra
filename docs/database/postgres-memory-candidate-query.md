# PostgreSQL protected-memory keyword candidate selection

Status: implemented as a **private** module of the optional TypeScript/Prisma
service (`src/memory-candidate-query.ts`). It is not exported from `index.ts`,
not a route, not a capability and not wired to `POST /v1/memory/search`.
`keywordSearch` stays `false` in `PERSISTENCE_CAPABILITIES`, and the route
continues to fail closed with 503 because no trusted hydration port is
provisioned. This unit is **not** complete memory search: it selects the
authorized candidate set only.

Supersedes nothing; migration `20261202060000_memory_protected_index` and
`docs/database/memory-storage.md` are unchanged.

## Purpose

Migration `20261202060000_memory_protected_index` added the generated
`search_vector`, the pinned `pg_catalog.simple` full-text configuration, the GIN
indexes, the authoritative per-scope epoch row, per-epoch retention evidence and
the append-only revocation ledger (dream_build.md 14.2-14.5). This unit is the
read side of that schema: given a verified workload identity and a bounded typed
keyword query, it resolves the record ids a later, separately reviewed
trusted-hydration adapter may fetch protected content for.

It deliberately answers *which* records are authorized and *how strongly* they
match. It does not fetch snippets, does not read `memory_record.content_ref`,
does not open protected storage and does not call an embedding model.

## Seam

```ts
new PostgresMemoryCandidateQuery(client).selectCandidates(identity, input)
  : Promise<readonly MemoryCandidate[]>
```

`identity` is the authenticated `WorkloadIdentity` with `memory:read`; `input` is the already
bounded `MemorySearchInput` from `parseMemorySearch`. `MemoryCandidate` carries
`memoryId`, `kind`, `score`, `scoreType: "keyword"`, `confidence`,
`sourceEpoch`, `sourceDigest`, `evidenceDigest`, `createdAt` and
`retentionExpiresAt` — no term, snippet, locator, owner or tenant.

One statement, one database clock sample. Every value is a bound parameter; the
keyword query is normalized by PostgreSQL's pinned `pg_catalog.simple` parser,
so no term is ever concatenated into SQL text.

## Availability rules (fail closed)

A row is a candidate only when **all** of the following hold:

- the index entry, record, epoch row and retention evidence all match the exact
  authenticated `(owner_id, tenant_id)` tuple, and the record exists at that
  exact `(memory_id, owner_id, tenant_id)`;
- `memory_index_entry.source_epoch` equals the scope's current
  `memory_index_epoch.epoch` (a bumped epoch strands older entries);
- retention evidence exists for that exact `(memory_id, owner_id, tenant_id,
  source_epoch)` and matches the record's current retention label;
- both expiry fences hold against the single `clock_timestamp()` sample: the
  defensive `memory_index_entry.expires_at` and the authoritative
  `memory_retention_evidence.expires_at` (NULL = no expiry);
- no applicable `memory_revocation` row exists at or above the entry's epoch —
  record-scoped (`memory_id` equal) or scope-wide (`memory_id IS NULL`);
- `search_vector @@ websearch_to_tsquery('pg_catalog.simple', $query)` matches.

The statement uses the GIN `search_vector` index. A database error, a missing
schema object, an unexpected row shape or an unverifiable scope fails the whole
selection: there is no partial or speculative candidate set and the error
carries neither the query nor any content.

## Ranking and bounds

`score = round(0.8 * clamp(ts_rank, 0, 1) + 0.2 * recency, 6)` where
`recency = 1 / (1 + age_seconds / 2_592_000)` (30-day scale), both computed from
the one database clock sample. Ranking is deterministic for a fixed database
clock and is ordered by `score DESC, created_at DESC, memory_id ASC`.

Candidate count is `min(maxResults, tokenBudget, MAX_MEMORY_RESULTS)`: one
candidate cannot be hydrated for less than one token, so a token budget below
the requested result count can only shrink the set. Inputs are revalidated at
the seam (query length/control characters, kind and evidence-ref shape, time
filter order, integer bounds) before any statement runs.

Provenance weighting beyond `confidence` and recency is deferred to hydration,
where `source_refs` and the protected payload are re-read under the same scope.

## Filters

- `allowedKinds` → `memory_record.type = ANY(...)`;
- `scopeRefs` → `memory_record.source_refs && ...` (at least one permitted
  source reference must be present);
- `timeFilter.after`/`before` → `memory_record.created_at` inclusive bounds.

## Not implemented (pending)

- Protected payload storage/retrieval and the deployment composition that
  injects the private hydration adapter (`src/memory-hydration.ts`, see
  `docs/database/postgres-memory-hydration.md`) plus its purpose/destination
  authority and protected content resolver.
- Enabling `keywordSearch`, vector search or any advertised memory capability,
  any new route and any change to base route behaviour. `keywordSearch`, vector
  search and `distributedLeases` stay false.
- Writer/epoch-bump and tombstone-append paths.

## Verification

`tests/memory-candidate-query.test.mjs` (Node) drives the selector against a
migrated PostgreSQL from `scripts/verify-postgres-fixture.sh` and covers: true
keyword matches and deterministic bounded ranking; kinds/source-ref/time
filters; stale epoch, record tombstone, scope-wide tombstone, expired entry,
expired evidence and missing evidence; cross-scope denial; token/result budgets;
malformed input, unverifiable scope and unavailable database failing closed with
no candidate output. Static assertions pin the module's privacy and that it
never selects `content_ref`, lexemes or snippets.
