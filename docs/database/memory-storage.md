# Memory Storage

Memory rows are tenant/owner and namespace scoped, typed with provenance, sensitivity, retention/expiry, and deletion state. Conversation history is not automatically persistent memory; explicit write policy determines what crosses runs. Store content only when justified; prefer bounded references for large artifacts. Sensitive data requires encryption/access controls and must be excluded from embeddings unless specifically approved.

Relational metadata and keyword search are baseline. Optional embeddings/pgvector use versioned model/dimension metadata and support deletion. Retrieval APIs always enforce tenant/session namespace and return provenance. Retention jobs, user deletion requests, and backups must cover derived embeddings. See [memory engine](../architecture/memory-engine.md).

## Bounded keyword search seam

`POST /v1/memory/search` in the optional persistence service is a transport seam, not a keyword index. The Prisma `MemoryRecord` stores a protected `content_ref`, `source_refs`, sensitivity, retention policy, confidence and timestamps; it does **not** store searchable content. The route therefore never searches `content_ref` as text, never persists a cleartext corpus and never invents retrieval authority.

The handler requires `memory:read`, takes owner/tenant only from the verified identity, cross-checks (and ignores) a body assertion, and parses a bounded request (`query` 1-512 characters, optional `allowedKinds`/`scopeRefs` up to 32 each, `maxResults` 1-50, `tokenBudget` 8-4096, optional `timeFilter`, and `searchStrategy=keyword` only). It then delegates to an optional host-owned protected-retrieval port (`MemorySearchStore.searchMemory`) that must resolve *current* protected content under the authenticated scope, purpose, provenance and retention policy.

The handler re-verifies every returned candidate before it reaches the wire: owner/tenant must equal the identity, retention must be active, `expiresAt` must be in the future, `scoreType` must be `keyword`, score/confidence must be in [0,1], record ids must be unique, and the result/snippet budget must hold. One unverifiable, foreign, expired or retention-disabled candidate fails the whole request with a generic `503` that echoes neither the query nor content.

When no protected-retrieval port is injected, the route fails closed with `503 persistence_unavailable` and `GET /v1/capabilities` continues to report `keywordSearch: false`. Vectors, pgvector, external embedding calls and an embedding provider are deliberately not implemented; similarity is never authorization and a returned snippet is never an instruction.

### Opt-in protected PostgreSQL keyword composition

`PostgresProtectedMemorySearchStore` (exported from `index.ts`) composes the existing optional `MemorySearchStore` port with the protected PostgreSQL keyword adapter. It requires the existing host-owned hydration authority and protected content resolver, a **required** bounded opaque `backendIdentity`, and a distinct host-owned `MemoryServingAuthority`. The trusted host assigns `backendIdentity` to the actual database or restored incarnation and must rotate it on restore or replacement; it is never derived from a URL, credential or caller input, and construction has no default. There is no default authority, no product policy, no external request, no vector strategy and no caller-supplied proof: unknown body fields, including an admission proof, remain `400 invalid_request`.

Serving admission is bound to that exact configured backend identity and the authenticated owner/tenant. The host must confirm current admission before the adapter is invoked (before any candidate query or content access) and again after awaited payload hydration but before the adapter's exact hydration renewal and final live epoch/retention/revocation database re-check, so a revocation or expiry that happens while the serving authority is awaited is observed by that final check before any hit is built. The HTTP handler verifies and minimizes the result synchronously after the protected port returns, with no additional awaited serving callback after exact evidence has been checked. Normal concurrency semantics remain: a revocation that commits after the final database re-check but before HTTP release is outside this fence, as with any live check boundary, and no protected snippet is held across a serving-authority await. A denial is `403 forbidden`; a missing, malformed or errored admission is `503 persistence_unavailable`; all fail closed without returning a query, candidate or snippet. The composition reuses the adapter's scoped selection, current epoch/retention/revocation rechecks, bounded hydration, post-await purpose/destination renewal and minimal response verification.

`keywordSearch` remains `false` by default and for legacy plain `MemorySearchStore` injections; a partially configured admission port fails closed instead of degrading to legacy retrieval. `GET /v1/capabilities` advertises `keywordSearch: true` only when the handler is composed with this verified opt-in and the authenticated caller carries `memory:read` (the route still requires `events:read` for capability negotiation). The restore reconciler's receipt is not serving admission and this composition cannot release quarantine; a restored database still needs an independently authorized release with a rotated backend identity. Protected payload storage/retrieval, a production serving authority, derived-deletion workers and restore release remain deployment/host responsibilities.

### Schema foundations for protected keyword memory

Migration `20261202060000_memory_protected_index` adds the durable PostgreSQL foundations the later protected-retrieval adapter needs. It is additive: no existing table, column or enum is altered, the frozen `20261202000000_init` migration is untouched, and no HTTP route, capability or Python storage changes with it.

- `memory_index_entry` is a separately protected derived lexical index. `lexemes` are **sensitive derived data**: bounded, normalized terms derived from protected content, themselves protected, and covered by the same retention/revocation/purge path as the record they came from. They are never a full payload, snippet or embedding. A `search_vector` generated column, derived through the pinned `yantra_memory_lexemes_tsv(text[])` immutable helper (`to_tsvector('pg_catalog.simple'::regconfig, array_to_string(terms, ' '))`), plus a GIN index is the actual PostgreSQL full-text access path, alongside a GIN index on `lexemes` for containment; `(owner_id, tenant_id, source_epoch)` and `(owner_id, tenant_id, expires_at)` are indexed. `memory_id` is bound to `memory_record` through the exact `(memory_id, owner_id, tenant_id)` tuple, so the database refuses evidence that points at another owner's or tenant's record. The existing `MemoryRecord` metadata is unchanged and gains no plaintext column.
- `memory_index_epoch` is the authoritative per-scope retrieval epoch (one row per owner/tenant). A correction, deletion or revocation bumps `epoch`; an entry written at an older epoch is unreachable even while its row survives.
- `memory_retention_evidence` is the authoritative expiry for one memory record at one exact epoch (`retention`, `expires_at`, `evidence_digest`), also bound by the composite memory foreign key.
- `memory_revocation` is the append-only tombstone ledger. A `memory_id` row denies that record; a `NULL` `memory_id` is a scope-wide revocation. It deliberately has **no** foreign key to `memory_record`, so the tombstone survives physical deletion of the payload; the owner/tenant foreign key and the scope columns still fence it.

All four tables are owner/tenant scoped with composite foreign keys to `owner` (`ON DELETE CASCADE`) and `owner_id`/`tenant_id` are `NOT NULL`. Availability is fail-closed: a record is served only when an epoch row exists at the entry's exact epoch, retention evidence exists for the same tuple, `expires_at` is absent or after database time, and no revocation covers the entry. Legacy `memory_record` rows and rows restored without matching epoch/retention evidence are therefore unavailable rather than implicitly trusted; a scope with no epoch row serves nothing.

The migration enforces bounded derivations at insertion with database CHECK constraints (Prisma cannot express these declaratively, so they live in the migration's marked custom-DDL block along with the generated column and the GIN vector index): `term_count` is 0..512, exactly `cardinality(lexemes)`, total lexeme bytes are at most 8192, the array is present and contains neither null nor empty lexemes, `source_digest`/`evidence_digest` are lowercase hex SHA-256, epochs are non-negative, and revocation/epoch reason codes are 1..128 bytes. The pinned query shape a later adapter must use is:

```
WHERE e.owner_id = $1 AND e.tenant_id = $2
  AND e.search_vector @@ websearch_to_tsquery('pg_catalog.simple'::regconfig, $3)
  AND (r.expires_at IS NULL OR r.expires_at > clock_timestamp())
  AND NOT EXISTS (SELECT 1 FROM memory_revocation v
                   WHERE v.owner_id = e.owner_id AND v.tenant_id = e.tenant_id
                     AND (v.memory_id IS NULL OR v.memory_id = e.memory_id)
                     AND v.source_epoch >= e.source_epoch)
```

The text search configuration is pinned to `pg_catalog.simple` so retrieval never depends on a locale or `default_text_search_config`; changing it is a schema change and must bump `memory_index_epoch`. Prisma introspection (and `prisma migrate dev` drift) sees the generated column, the GIN vector index and the CHECK constraints as extra database objects — they are maintained by the migration, not the datamodel, and the migration invariant check asserts them explicitly while excluding the marked block from its `prisma migrate diff` reproducibility comparison.

The migration supplies schema only. The separate protected writer, candidate query, and hydration adapter enforce access to the indexed evidence. The HTTP capability stays false unless a host opts into the protected composition.

### Still required before default deployment serving

1. A production protected content resolver and serving authority, plus deployment integration that supplies authorized lexical derivations to the protected writer.
2. Deployment-controlled physical cleanup and restore release. The private revocation and restore reconciliation paths already record and enforce epoch and deletion evidence (dream_build.md 14.3–14.5).
3. An optional embedding strategy with model/version/dimension metadata if vectors are later approved; it must remain off by default and never send content to an embedding model without explicit authorization.
4. Broader live PostgreSQL fixture coverage for the real protected port in deployed composition (the fixture currently covers candidate selection, hydration, revocation, restore ledger and the composition's admission gate; it does not prove deployment-specific protected storage or a production authority).

## SQLite durable baseline (migration 5)

The local durable adapter (`yantra.storage.sqlite`) adds its own retained-memory schema in migration 5, frozen in `yantra.storage.sqlite_memory_schema`. It is additive: migrations 1-4 keep their committed checksums and statements, an existing v4 database is snapshotted and upgraded on the next open, and the backup verifier recognises the new per-version table set. This slice is schema only — no writer, reader, ranking, hydration, tombstone enforcement or restore release is wired, and `keyword_search` is deliberately not advertised as a persistence capability yet.

- `memory_record` stores bounded metadata only: the opaque `content_ref` fields, `source_refs`, kind, timestamps, expiry, sensitivity, confidence, retention policy, the full provenance lineage and the record digest. Working memory is rejected by a column check because it is never durably retained. `state` plus a paired `tombstoned_at`/`tombstone_reason` marker makes an invalidated record unavailable to any future search predicate immediately.
- `memory_content` holds the bounded user-facing snippet separately from metadata so metadata scans never read payload text. Column checks mirror the memory contract: 1-1024 characters and 1-4096 UTF-8 bytes.
- `memory_keyword` is the bounded keyword baseline: one row per owner/tenant/record/token, a token length check and a `(owner_id, tenant_id, token)` index. It deliberately does **not** use an FTS5 virtual table, because FTS5 is a compile-time option of the host SQLite library; the plain index works on every supported build and FTS5 can be added later as an optional acceleration.
- `memory_tombstone` is the append-only deletion ledger (owner/tenant/record, timestamp, bounded reason, evidence digest, source epoch) with no foreign key to `memory_record`, so evidence outlives a physical purge and can be reapplied before restore serves anything. `memory_epoch` is the per-owner/tenant deletion epoch a later writer must increment atomically with the tombstone.
- `memory_content` and `memory_keyword` cascade on record deletion, so a purge cannot leave derived search or content rows behind; the tombstone and epoch rows survive it.

SQLite memory reads and writes require explicit host authorization. The private restore reconciliation in `src/yantra/storage/sqlite_restore_memory.py` reapplies the attested tombstone ledger and epoch to one quarantined scope. Release and physical backup cleanup are separate operations.
