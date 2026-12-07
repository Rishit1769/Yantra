# Memory Storage

Memory rows are tenant/owner and namespace scoped, typed with provenance, sensitivity, retention/expiry, and deletion state. Conversation history is not automatically persistent memory; explicit write policy determines what crosses runs. Store content only when justified; prefer bounded references for large artifacts. Sensitive data requires encryption/access controls and must be excluded from embeddings unless specifically approved.

Relational metadata and keyword search are baseline. Optional embeddings/pgvector use versioned model/dimension metadata and support deletion. Retrieval APIs always enforce tenant/session namespace and return provenance. Retention jobs, user deletion requests, and backups must cover derived embeddings. See [memory engine](../architecture/memory-engine.md).

## Bounded keyword search seam

`POST /v1/memory/search` in the optional persistence service is a transport seam, not a keyword index. The Prisma `MemoryRecord` stores a protected `content_ref`, `source_refs`, sensitivity, retention policy, confidence and timestamps; it does **not** store searchable content. The route therefore never searches `content_ref` as text, never persists a cleartext corpus and never invents retrieval authority.

The handler requires `memory:read`, takes owner/tenant only from the verified identity, cross-checks (and ignores) a body assertion, and parses a bounded request (`query` 1-512 characters, optional `allowedKinds`/`scopeRefs` up to 32 each, `maxResults` 1-50, `tokenBudget` 8-4096, optional `timeFilter`, and `searchStrategy=keyword` only). It then delegates to an optional host-owned protected-retrieval port (`MemorySearchStore.searchMemory`) that must resolve *current* protected content under the authenticated scope, purpose, provenance and retention policy.

The handler re-verifies every returned candidate before it reaches the wire: owner/tenant must equal the identity, retention must be active, `expiresAt` must be in the future, `scoreType` must be `keyword`, score/confidence must be in [0,1], record ids must be unique, and the result/snippet budget must hold. One unverifiable, foreign, expired or retention-disabled candidate fails the whole request with a generic `503` that echoes neither the query nor content.

When no protected-retrieval port is injected, the route fails closed with `503 persistence_unavailable` and `GET /v1/capabilities` continues to report `keywordSearch: false`. Vectors, pgvector, external embedding calls and an embedding provider are deliberately not implemented; similarity is never authorization and a returned snippet is never an instruction.

### Still required before `keywordSearch` can turn true

1. Protected indexing and retrieval for the deployed store, including content hydration from protected storage (not from `content_ref` text) and an owner/tenant-scoped candidate query.
2. Retention/derived-deletion: tombstone-driven invalidation of keyword hits, derived summaries and any embeddings, with restore reapplying the tombstone manifest (dream_build.md 14.3-14.5). The current seam only rejects a candidate that the host port already marks inactive or expired.
3. An optional embedding strategy with model/version/dimension metadata if vectors are later approved; it must remain off by default and never send content to an embedding model without explicit authorization.
4. Live PostgreSQL fixture coverage for the protected port; the current tests use a fake port and never touch protected storage.
