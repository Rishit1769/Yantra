# PostgreSQL protected-memory revocation

Status: implemented as a **private** module of the optional TypeScript/Prisma
service (`src/memory-revocation.ts`). It is not exported from `index.ts`, not a
route and not a capability. `keywordSearch` stays `false`, the default Prisma
store remains read-fail-closed, and no migration, OpenAPI artifact, HTTP handler,
Python storage or physical payload cleanup changes in this unit.

The same module hosts two deliberately distinct writers:

- `PostgresMemoryRecordRevoker` revokes **one exact record** under
  `MemoryDeletionAuthority`.
- `PostgresMemoryScopeRevoker` revokes an **entire verified owner/tenant scope**
  under the separate `MemoryScopeRetentionAuthority`.

## Purpose

Migrations `20261202060000_memory_protected_index` define the append-only
`memory_revocation` tombstone ledger and the single authoritative
`memory_index_epoch` row per `(owner, tenant)` scope (dream_build.md 12.7,
14.3-14.5). This module is the write side for **one exact record**: it appends a
permanent record tombstone, removes that record's derived lexical index entry and
retention evidence, and advances the scope epoch — all in one serializable
transaction, so retrieval cannot observe a half-revoked record.

It never deletes or rewrites the protected payload, the `memory_record` metadata
or its `content_ref`, and it never mutates another record or another scope.
Physical cleanup of the external protected payload, restore/reapply of the
tombstone manifest, correction and re-projection are separate units.

## Seam

```ts
new PostgresMemoryRecordRevoker({ client, authority })
  .revokeMemoryRecord(identity, { memoryId, expectedEpoch, requestRef })
    : Promise<RevokedMemoryRecord>
```

`identity` is the verified `WorkloadIdentity` with `memory:write`; owner and
tenant come only from it. The caller supplies exactly `memoryId` (target), the
CAS assertion `expectedEpoch` and an opaque idempotency `requestRef` (a bounded
scheme-prefixed reference). Unknown fields are rejected, so a caller cannot
supply a scope, a policy reason, a tombstone id or epoch evidence.

`MemoryDeletionAuthority.authorizeRevocation(identity, request)` is the
host-owned, independent deletion-policy port. It decides the bounded policy
`reason` (1..128 UTF-8 bytes, no control characters) and must echo the exact
`memoryId`, verified `ownerId`/`tenantId`, `sourceEpoch` (equal to the admitted
`expectedEpoch`) and `requestRef`. A `null` grant is a denial (`ForbiddenError`);
a malformed or mismatched grant is an integrity failure
(`PersistenceUnavailableError`). The port is bounded and local: it must not
re-enter this writer or make outbound requests, and it is consulted inside the
locked transaction.

`RevokedMemoryRecord` returns `memoryId`, `revokedEpoch` (the epoch the tombstone
was recorded at), `epoch` (the current scope epoch after the call), `revokedAt`
and `replay` — never the policy reason, the locator or the payload.

## Write flow (fail closed)

One serializable transaction per attempt, bounded to three retries for
serialization/unique conflicts:

1. Lock the exact scope row (`memory_index_epoch … FOR UPDATE`) and sample
   `clock_timestamp()` in the same statement. An absent row means revocation is
   not provisioned: there is no implicit epoch.
2. Ask the deletion authority for the current decision and validate that its
   grant is bound to the exact record, scope, admitted epoch and request
   reference.
3. Look up the permanent tombstone for this exact `(owner, tenant, memory)`.
   An existing tombstone with the same `requestRef` and reason is a replay that
   writes nothing; any different shape is a `ConflictError`. The ledger is
   immutable and is never overwritten.
4. A fresh revocation requires the locked epoch to equal `expectedEpoch`;
   otherwise it is stale (`ConflictError`).
5. Insert the tombstone at the locked epoch with `revoked_at` from the database
   clock sample, delete that record's `memory_index_entry` and
   `memory_retention_evidence` rows in the exact scope, and increment the scope
   epoch by one with reason `record_revoked`.
6. Concurrent duplicate revocations converge: the epoch row is updated by both
   attempts, so the serialization failure is retried and the retry replays the
   committed tombstone instead of appending a second one.

A failure anywhere in the transaction — including a mid-transaction epoch
update — rolls back the tombstone and the derived-row deletes too, so there is
no partially revoked record.

## Whole-scope retention revocation

`PostgresMemoryScopeRevoker` is the write side for an **entire verified scope**.
It is a separate seam and a separate port:

```ts
new PostgresMemoryScopeRevoker({ client, authority })
  .revokeMemoryScope(identity, { expectedEpoch, requestRef })
    : Promise<RevokedMemoryScope>
```

`identity` is the verified `WorkloadIdentity` with `memory:write`; owner and
tenant come only from it. The caller supplies a CAS assertion `expectedEpoch`
and an opaque idempotency `requestRef` and nothing else: there is no target id,
scope, reason or epoch evidence in the request, and unknown fields are rejected.

`MemoryScopeRetentionAuthority.authorizeScopeRevocation(identity, request)` is a
distinct host-owned port from `MemoryDeletionAuthority`. A per-record deletion
grant cannot authorize a whole-scope revocation, and an authority exposing only
`authorizeRevocation` is rejected at construction. The grant must echo the exact
verified `ownerId`/`tenantId`, the epoch it decided under (`sourceEpoch` equal to
the admitted `expectedEpoch`) and the admitted `requestRef`, plus a bounded policy
`reason` (1..128 UTF-8 bytes, no control characters) recorded as evidence on the
tombstone. A `null` grant is a denial; a malformed or mis-pointed grant is an
integrity failure.

One serializable transaction per attempt, bounded to three retries:

1. Lock the exact `memory_index_epoch` row `FOR UPDATE` and sample
   `clock_timestamp()`.
2. Ask the scope authority and validate its grant against the exact scope, epoch
   and request reference.
3. Resolve an exact replay by `requestRef`: the committed scope tombstone must
   have `sourceEpoch === expectedEpoch + 1` and the same reason, otherwise it is a
   `ConflictError`.
4. Refuse a second revocation while the scope is already revoked at or above the
   current epoch (`ConflictError`). A later revocation requires a separately
   authorized reopening that advanced the epoch past the tombstone.
5. Require the locked epoch to equal `expectedEpoch` (otherwise stale), and refuse
   to advance past `2147483647`.
6. Insert the scope tombstone (`memory_id IS NULL`) at `epoch + 1`, then increment
   the scope epoch with reason `scope_revoked`, using the same database-clock
   sample.

Recording the tombstone at the **new** epoch fences stale re-projection at that
epoch. Individual record revocations also refuse to advance an actively revoked
scope. Only separately authorized reopening may append current consent evidence
and advance the epoch beyond the scope tombstone. The writer performs **no bulk row
deletion**; physical cleanup of derived rows and protected payload is a separate,
pending unit and the epoch/tombstone fences make them unavailable immediately.

## Retrieval fencing

Both readers apply the same tombstone predicate: a **record-scoped** tombstone
denies that `memory_id` permanently, at any epoch (so an epoch bump can never
resurrect a revoked record id, including after a later re-projection); a
**scope-wide** tombstone (`memory_id IS NULL`) denies entries at or below its
`source_epoch`. This predicate is the only reader change in this unit.

## Availability after revocation

The scope epoch advance invalidates every older-epoch derived row in that scope,
including rows of unrelated records in the same scope. Those records keep their
metadata and derived rows, but they are temporarily unavailable to candidate
selection and hydration until a separately reviewed re-projection unit
republishes them at the new epoch. This is the documented, fail-closed trade-off
of one authoritative per-scope epoch; other principals are unaffected.

## Not implemented

- Any HTTP route, capability announcement, contract-artifact change or
  deployment composition; `keywordSearch` stays `false`.
- Physical deletion of the protected external payload, bounded physical cleanup
  of derived rows, restore/reapply of the tombstone manifest, correction and
  index re-projection.
- Current external consent reopening after a scope revocation. A separate,
  explicitly authorized unit must append current consent evidence and advance the
  epoch past the scope tombstone before a revoked scope can be republished.
- A restore path that reapplies the scope tombstone manifest; the ledger is
  immutable but restore integration is not implemented here.

## Verification

`tests/memory-revocation.test.mjs` drives the writer against a migrated
PostgreSQL from `scripts/verify-postgres-fixture.sh` (live cases skip when
`YANTRA_FIXTURE_POSTGRES_URL` is unset) and covers: exact tombstone append with
derived-row removal and one epoch bump; immediate candidate and hydration
invalidation; exact idempotent replay; no record-id resurrection after the epoch
advance, including a simulated re-projection at the new epoch; null/foreign/
mismatched grants, stale CAS, caller-installed fields, missing `memory:write`,
unprovisioned mixed scope and a failing authority; scope binding with unrelated
principals fully available; atomic rollback when the epoch bump fails;
concurrent identical revocations converging on one tombstone and one bump; and a
revocation racing an in-flight hydration and a concurrent publication. Static
assertions pin that the module stays private, locks the epoch row, uses
serializable transactions and database time, increments the epoch once, never
deletes record metadata and never touches the locator column or logs.

`tests/memory-scope-revocation.test.mjs` covers the whole-scope writer: one
scope tombstone at the bumped epoch with no bulk deletion and preserved record
metadata; immediate candidate/hydration invalidation across the scope; exact
idempotent replay; a different request while revoked rejected; a stale
re-projection and a publication at the bumped epoch both denied; null/foreign/
mis-pointed grants, stale CAS, caller-installed fields, missing `memory:write`,
unprovisioned mixed scope, failing authority and the `2147483647` ceiling;
scope isolation with unrelated principals fully available; concurrent identical
revocations converging on one tombstone and one bump; atomic rollback when the
epoch bump fails; and a scope revocation racing an in-flight hydration. Static
assertions pin that the scope writer is private, uses a distinct authority,
records the tombstone at the new epoch and never bulk-deletes.
