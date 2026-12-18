# Memory Storage

Memory rows are tenant/owner and namespace scoped, typed with provenance, sensitivity, retention/expiry, and deletion state. Conversation history is not automatically persistent memory; explicit write policy determines what crosses runs. Store content only when justified; prefer bounded references for large artifacts. Sensitive data requires encryption/access controls and must be excluded from embeddings unless specifically approved.

Relational metadata and keyword search are baseline. Optional embeddings/pgvector use versioned model/dimension metadata and support deletion. Retrieval APIs always enforce tenant/session namespace and return provenance. Retention jobs, user deletion requests, and backups must cover derived embeddings. See [memory engine](../architecture/memory-engine.md).

## Bounded keyword search seam

`POST /v1/memory/search` in the optional persistence service is a transport seam, not a keyword index. The Prisma `MemoryRecord` stores a protected `content_ref`, `source_refs`, sensitivity, retention policy, confidence and timestamps; it does **not** store searchable content. The route therefore never searches `content_ref` as text, never persists a cleartext corpus and never invents retrieval authority.

The handler requires `memory:read`, takes owner/tenant only from the verified identity, cross-checks (and ignores) a body assertion, and parses a bounded request (`query` 1-512 characters, optional `allowedKinds`/`scopeRefs` up to 32 each, `maxResults` 1-50, `tokenBudget` 8-4096, optional `timeFilter`, and `searchStrategy=keyword` only). It then delegates to an optional host-owned protected-retrieval port (`MemorySearchStore.searchMemory`) that must resolve *current* protected content under the authenticated scope, purpose, provenance and retention policy.

The handler re-verifies every returned candidate before it reaches the wire: owner/tenant must equal the identity, retention must be active, `expiresAt` must be in the future, `scoreType` must be `keyword`, score/confidence must be in [0,1], record ids must be unique, and the result/snippet budget must hold. One unverifiable, foreign, expired or retention-disabled candidate fails the whole request with a generic `503` that echoes neither the query nor content.

When no protected-retrieval port is injected, the route fails closed with `503 persistence_unavailable` and `GET /v1/capabilities` continues to report `keywordSearch: false`. Vectors, pgvector, external embedding calls and an embedding provider are deliberately not implemented; similarity is never authorization and a returned snippet is never an instruction.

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

This slice deliberately stops at schema. There is still no host port that writes `lexemes`, no keyword query in the service, and `keywordSearch` remains `false`. The query composition, protected content hydration and snippet extraction belong to the separate protected-memory retrieval task.

### Still required before `keywordSearch` can turn true

1. Protected *content* retrieval (not index-only) and the host port that derives and writes `lexemes`; the schema added above is the durable substrate, not the implementation.
2. A retention/derived-deletion worker that bumps `memory_index_epoch`, writes `memory_revocation`, deletes index entries and reapplies the tombstone manifest after restore (dream_build.md 14.3-14.5). The current seam only rejects a candidate that the host port already marks inactive or expired.
3. An optional embedding strategy with model/version/dimension metadata if vectors are later approved; it must remain off by default and never send content to an embedding model without explicit authorization.
4. Live PostgreSQL fixture coverage for the real protected port; the schema itself is now covered by the live fixture, but the handler still uses a fake port.

## SQLite durable baseline (migration 5)

The local durable adapter (`yantra.storage.sqlite`) adds its own retained-memory schema in migration 5, frozen in `yantra.storage.sqlite_memory_schema`. It is additive: migrations 1-4 keep their committed checksums and statements, an existing v4 database is snapshotted and upgraded on the next open, and the backup verifier recognises the new per-version table set. This slice is schema only — no writer, reader, ranking, hydration, tombstone enforcement or restore release is wired, and `keyword_search` is deliberately not advertised as a persistence capability yet.

- `memory_record` stores bounded metadata only: the opaque `content_ref` fields, `source_refs`, kind, timestamps, expiry, sensitivity, confidence, retention policy, the full provenance lineage and the record digest. Working memory is rejected by a column check because it is never durably retained. `state` plus a paired `tombstoned_at`/`tombstone_reason` marker makes an invalidated record unavailable to any future search predicate immediately.
- `memory_content` holds the bounded user-facing snippet separately from metadata so metadata scans never read payload text. Column checks mirror the memory contract: 1-1024 characters and 1-4096 UTF-8 bytes.
- `memory_keyword` is the bounded keyword baseline: one row per owner/tenant/record/token, a token length check and a `(owner_id, tenant_id, token)` index. It deliberately does **not** use an FTS5 virtual table, because FTS5 is a compile-time option of the host SQLite library; the plain index works on every supported build and FTS5 can be added later as an optional acceleration.
- `memory_tombstone` is the append-only deletion ledger (owner/tenant/record, timestamp, bounded reason, evidence digest, source epoch) with no foreign key to `memory_record`, so evidence outlives a physical purge and can be reapplied before restore serves anything. `memory_epoch` is the per-owner/tenant deletion epoch a later writer must increment atomically with the tombstone.
- `memory_content` and `memory_keyword` cascade on record deletion, so a purge cannot leave derived search or content rows behind; the tombstone and epoch rows survive it.

SQLite memory reads and writes require explicit host authorization. The private restore reconciliation in `src/yantra/storage/sqlite_restore_memory.py` reapplies the attested tombstone ledger and epoch to one quarantined scope. Release and physical backup cleanup are separate operations.
