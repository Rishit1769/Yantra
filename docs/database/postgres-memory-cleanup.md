# PostgreSQL protected-memory derived-row cleanup

Status: implemented as a **private** module (`src/memory-cleanup.ts`). It is
not exported from `index.ts`, not a route, not a capability and not scheduled.
There is no migration, no schema change, no Python change, no physical disk
erasure claim and no external protected-storage mutation. `keywordSearch`
stays `false` by default in `PERSISTENCE_CAPABILITIES`.

## Purpose

The record revocation transaction preserves the permanent tombstone, record
metadata and protected payload locator, appends the revocation ledger row and
advances the scope epoch. This unit adds one bounded cleanup transaction for an
**already-revoked** exact record: it deletes only that record's directly linked
derived rows so a delayed stale re-projection or residual lexical/retention
data can be removed without touching the audit trail or any other record.

The current schema links two derived child tables to `memory_record` by
composite `(memory_id, owner_id, tenant_id)` foreign key with `ON DELETE
CASCADE`:

- `memory_index_entry` — bounded lexical index rows for the record;
- `memory_retention_evidence` — retention/expiry evidence rows for the record.

Both are removed for the exact record/scope. The `memory_revocation` ledger has
no relation to `memory_record` and is treated as permanent audit evidence, so
it is never modified. `memory_index_epoch` is scope-level authority and is
locked only to preserve the shared lock order; it is never advanced here.
`memory_record` metadata, `source_refs` and `content_ref` are never deleted,
updated or read.

## Seam

```ts
new PostgresMemoryCleanup({ client, authority })
  .cleanupMemoryRecord(identity, { memoryId, requestRef }):
    Promise<CleanedMemoryRecord>
```

The caller carries a verified `WorkloadIdentity` with `memory:write`; owner and
tenant always come from that identity, never from the request. The admitted
request carries only the exact `memoryId` and a bounded `requestRef`
idempotency/correlation reference. Unknown fields are rejected.

`MemoryCleanupAuthority.authorizeCleanup(identity, request)` is host-owned. It
must return a grant echoing the exact `memoryId`, verified `ownerId`/`tenantId`,
the exact current record tombstone identity `revocationId`, its `revokedEpoch`
(`memory_revocation.source_epoch`) and the admitted `requestRef`. A `null`
grant is a `403 forbidden` denial; a malformed or mis-pointed grant is a generic
`503 persistence_unavailable` integrity failure. There is no default actor.

## Flow (fail closed, serializable)

1. Lock the exact scope `memory_index_epoch` row with `FOR UPDATE` (same lock
   order as the revocation writer) and sample `clock_timestamp()`.
2. Await the live host cleanup authority while holding that lock and validate
   the exact grant.
3. Verify the exact record still exists in the verified scope and that the
   exact current permanent record-scoped tombstone (`memory_id` matches the
   record) exists. The grant's `revocationId` and `revokedEpoch` must equal that
   tombstone; a non-revoked record, missing record, missing tombstone or
   mismatched tombstone fails closed before any delete.
4. Delete only `memory_index_entry` and `memory_retention_evidence` rows whose
   `(memory_id, owner_id, tenant_id)` equals the exact record/scope tuple.
5. Independently verify the postcondition with a fresh database read before
   commit: zero derived rows remain for that exact record/scope, the exact
   tombstone row still exists with unchanged id, epoch, reason, request
   reference and `revoked_at`, the record metadata row still exists, and the
   scope epoch is unchanged. A failed postcondition rolls back the transaction.
6. Return bounded evidence: `memoryId`, `revocationId`, `revokedEpoch`, `epoch`,
   `revokedAt`, `deletedIndexEntries`, `deletedRetentionEvidence` and `replay`.
   No content, locator, terms, source text, policy reason or credential is
   returned or logged.

## Idempotency and concurrency

No migration or receipt table is added. Idempotency is state-based: a repeated
call deletes zero rows and returns the same tombstone evidence with
`replay: true` (`replay` means no derived rows were deleted; a first call on a
record with no residual derived rows observes the same state). Concurrent
cleanups serialize on the scope epoch lock; a serialization conflict is retried
a bounded number of times so they converge on zero remaining derived rows.

Cleanup does not resurrect or republish anything. Any later stale or new
publication for the removed record is still closed by the preserved permanent
tombstone and the existing scope epoch fence; the focused race test covers
concurrent cleanups and a stale re-projection after cleanup. Cleanup also does
not promise to catch a publication committed after its own transaction; that
remains the existing tombstone/epoch fence's responsibility.

## What is still not implemented

- Any route, capability advertisement, background scheduling or default actor.
- Physical disk erasure, backup/crypto-erasure or protected external payload
  deletion.
- Scope-wide cleanup of other records or scopes.
- Reopening, restore release or re-projection.

## Verification

`tests/memory-cleanup.test.mjs` includes always-on static assertions (module
stays private, no logging/network/locator access, no record/tombstone/epoch
mutation, shared `FOR UPDATE` lock order, serializable transaction) and opt-in
PostgreSQL fixture tests (skipped without `YANTRA_FIXTURE_POSTGRES_URL`):
cleanup deletes all derived rows for one revoked record while preserving its
tombstone, epoch, metadata/locator policy and unrelated/foreign records; exact
state-based replay; deny-before-delete for null, foreign, mis-pointed and
malformed grants, wrong scope/scope rows, unknown fields, non-revoked records
and orphan tombstones; and concurrent cleanup convergence plus stale
re-projection denial by tombstone/epoch.
