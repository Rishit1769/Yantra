# PostgreSQL protected-memory publication

Status: implemented as a **private** module of the optional TypeScript/Prisma
service (`src/memory-writer.ts`). It is not exported from `index.ts`, not a
route and not a capability. `keywordSearch` stays `false`, the default Prisma
store remains read-fail-closed and no migration, OpenAPI artifact, HTTP handler
or Python storage code changes in this unit.

## Purpose

Migrations `20261202060000_memory_protected_index` and
`20261202000000_init` define the protected memory tables (dream_build.md 12.7,
14.1-14.5): an owner/tenant-scoped `memory_record` with an opaque protected
`content_ref`, an authoritative per-scope `memory_index_epoch`, per-epoch
`memory_retention_evidence`, a derived `memory_index_entry` and an append-only
`memory_revocation` ledger. The candidate query and hydration adapter read that
shape. This module is the write side: publishing one **already-admitted,
already-protected** record at its exact current epoch.

It publishes metadata only. It never receives, reads or hashes protected
payload text, never writes a snippet/embedding/raw content column, and never
computes the stored `search_vector` (a generated column).

## Seam

```ts
new PostgresMemoryRecordWriter({ client, retentionAuthority, projectionAuthority })
  .publishMemoryRecord(identity, admittedRecord): Promise<PublishedMemoryRecord>
```

`identity` is the verified `WorkloadIdentity` with `memory:write`; owner and
tenant come only from it. `AdmittedMemoryPublication` carries `memoryId`, `kind`,
`sensitivity`, the opaque `contentRef`, `sourceRefs`, optional `confidence` and
the producer's CAS assertion `expectedEpoch`. Unknown fields are rejected, so a
caller cannot supply lexemes, a retention label/digest or projection evidence.

Two independent host-owned ports are required:

- `MemoryRetentionAuthority.authorizeRetention(identity, record)` — decides the
  current retention label, the authoritative `expiresAt` and the retention
  `evidenceDigest` (lowercase hex SHA-256). It is asked only inside the locked
  transaction, after the epoch lock, the database clock sample and the
  revocation gate, and before any lexical projection is requested.
- `MemoryLexicalProjectionAuthority.projectLexicalTerms(identity, record)` —
  derives the bounded normalized terms and the `sourceDigest` from the protected
  payload, and must echo the exact `memoryId` **and** `contentRef` it projected,
  so a projection cannot be re-pointed at different content. It is only called
  after retention has been authorized.

Both grants must also echo the verified `ownerId`/`tenantId` and the
`sourceEpoch` they decided under; a grant carried across records, scopes or
epochs is an integrity failure. `expiresAt` is required and finite: this
portable retained-record writer never publishes a record without an explicit
retention expiry (the Python admission contract has the same requirement), and
there is no synthetic hundred-year fallback.

A `null` grant is a denial (`ForbiddenError`); a malformed or mismatched grant is
an integrity failure (`PersistenceUnavailableError`). Neither echoes record ids,
terms or content. The ports are bounded and local: they must not re-enter this
writer or make outbound requests, and the writer holds the scope epoch lock
across both calls.

`PublishedMemoryRecord` returns `memoryId`, `kind`, `sourceEpoch`,
`sourceDigest`, `evidenceDigest`, `createdAt` and `replay` — never terms, the
locator or the payload.

## Write flow (fail closed)

One serializable transaction per attempt, bounded to three retries for
serialization/unique conflicts. Host decisions are sampled inside each attempt,
so a retry re-authorizes rather than committing evidence that was current (or
merely readable) before the transaction started:

1. Lock the exact scope row (`memory_index_epoch … FOR UPDATE`) and sample
   `clock_timestamp()` in the same statement. An absent row means publication is
   not provisioned: there is no implicit epoch.
2. The locked epoch must equal the admitted `expectedEpoch`; otherwise the
   publication is stale (`ConflictError`).
3. A tombstone permanently denies republication of its exact record ID.
   Scope-wide revocation (`memory_id IS NULL`) denies publication at or below
   its epoch. Both checks precede host access to protected content.
4. Ask the retention port for the current decision under the locked epoch. Its
   grant must echo the exact record, scope and epoch, and must carry a finite
   `expiresAt`; an expiry at or before the database clock is refused.
5. Only then ask the projection port for the bounded lexical terms, again bound
   to the exact record, scope and epoch.
6. Re-sample `clock_timestamp()` after each host call and deny a grant that has
   expired in the meantime, before any evidence is applied.
7. Insert `memory_record`, `memory_retention_evidence` and `memory_index_entry`
   atomically at that exact epoch, with `created_at` taken from the database
   clock sample and the index entry expiry equal to the authorized retention
   expiry.
8. If the record id is already committed in this scope, the writer compares the
   stored record, evidence and entry against the supplied evidence. An exact
   match returns the committed row with `replay: true` and writes nothing; any
   differing shape is a `ConflictError`, never an overwrite. A record id owned by
   another scope is never adopted.

A failure anywhere in the transaction (including a mid-transaction index write)
rolls back the record and evidence too, so no partially published record is ever
visible to the private candidate query.

## Derivation bounds

Mirrored from the migration CHECK constraints and enforced before SQL:

- at most 512 lexemes, each 1..128 characters, no whitespace or control
  characters, total UTF-8 derivation ≤ 8192 bytes;
- `sourceDigest`/`evidenceDigest` lowercase hex SHA-256;
- `contentRef` and every `sourceRef` are bounded scheme-prefixed references;
- `kind`/`sensitivity`/retention labels are bounded lowercase identifiers;
- `confidence` is 0..1 when present, `expectedEpoch` is a non-negative int32.

Terms are sensitive derived data: they are stored only in the protected index,
never returned by the writer, never logged and never placed in an error.

## Not implemented

- Any HTTP route, capability announcement, contract-artifact change or
  deployment composition.
- Protected payload storage/retrieval, hydration wiring, restore/reapply of the
  tombstone manifest and session-wide event query.
- Epoch bump / tombstone append / index re-projection writers for correction and
  deletion (separate units).

## Verification

`tests/memory-writer.test.mjs` drives the writer against a migrated PostgreSQL
from `scripts/verify-postgres-fixture.sh` (live cases skip when
`YANTRA_FIXTURE_POSTGRES_URL` is unset) and covers: exact epoch publication of
record/evidence/entry with the authorized expiry; idempotent exact replay
with no new rows; candidate availability only after the commit; forged/mismatched
retention and projection evidence (record, owner, tenant, epoch, locator,
digest), a missing or malformed expiry, lexeme count/character/byte bounds and
caller-installed trust fields; denial without a retention grant (including that
no projection is requested); missing `memory:write`; mixed owner/tenant scope and
missing epoch provisioning; foreign identifier adoption refusal; lock/authority
ordering; a grant that expires while projection is awaited; retry
re-authorization instead of reused evidence; stale epoch, expired retention,
record and scope-wide revocation (denied before any host call); changed replay
conflict without overwrite; atomic rollback when the index insert fails;
concurrent identical publication converging to one row with one replay, and
concurrent conflicting publication settling with exactly one winner. Static
assertions pin that the module stays private, locks the epoch row, uses
serializable transactions and database time, never samples the host ports
concurrently up front, has no synthetic expiry fallback, and never reads the
locator column, logs or computes the stored vector.
