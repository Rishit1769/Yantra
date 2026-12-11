# PostgreSQL memory restore reconciliation

Status: implemented as a **private** module of the optional TypeScript/Prisma
service (`src/memory-reconciliation.ts`). It is not exported from `index.ts`, not
a route and not a capability. `keywordSearch` stays `false`, the default Prisma
store remains read-fail-closed, and no migration, OpenAPI artifact, HTTP handler,
Python storage or physical payload cleanup changes in this unit.

## Purpose

A verified PostgreSQL restore is a *quarantined* point-in-time copy
(dream_build.md 12.7, 12.8, 14.5). Its `memory_revocation` ledger and
`memory_index_epoch` row are as old as the backup, so a record revoked after the
backup can still be present and a scope can be back at a since-revoked epoch.
This module applies the current authoritative memory ledger to one exact verified
owner/tenant scope before memory may be served.

It only touches the existing schema:

- append-only `memory_revocation` rows (record tombstones and scope tombstones);
- the single `memory_index_epoch` row for the exact scope.

It never deletes `memory_record` metadata, `memory_index_entry` rows,
`memory_retention_evidence` or protected payload, and it never removes a
quarantine marker, enables `keywordSearch` or exposes a release path.

## Seam

```ts
new PostgresMemoryRestoreReconciler({ client, authority, clock })
  .reconcileMemoryScope(identity, evidence)
    : Promise<MemoryReconciliationReport>
```

`identity` is the host-owned restore identity: `restoreId` (UUID), `backupDigest`
(lowercase SHA-256 of the verified backup) and `sourceSchemaVersion`.

`evidence` is one typed `RetainedMemoryScopeEvidence` bundle for one exact
`ownerId`/`tenantId` scope:

- `provenanceSha256` — must equal the restore identity's `backupDigest`;
- `currentEpoch` — the live authoritative scope epoch;
- `generatedAt` / `expiresAt` — canonical ISO-8601 UTC instants bounding
  validity;
- `recordTombstones` — `{ memoryId, sourceEpoch, reason, requestRef, revokedAt }`;
- `scopeTombstones` — `{ sourceEpoch, reason, requestRef, revokedAt }`.

No field lets a caller assert "safe to serve", nominate a capability, or supply
caller-computed trust. Unknown fields are rejected.

## Trust boundary

`MemoryRestoreAuthority.attest({ manifestDigest, identity, scope })` is the
host-owned, independent verifier. It must attest the canonical
`memoryRestoreManifestDigest(identity, evidence)` for the exact restore identity
and scope. An absent authority, a `null` verdict, an exception, or a verdict for
another digest, restore id, backup digest, owner or tenant is a refusal. A
well-formed SHA-256 string is never trust on its own.

`MemoryRestoreClock` is the host clock. Evidence generated after it or already
expired is refused. It is sampled after the scope lock is held, again after the
awaited host attestation, and once more at the last safe boundary immediately
before any write, so evidence cannot go stale while the host is deciding. A
tombstone revoked later than the evidence's own `generatedAt` is rejected during
normalization: a manifest cannot carry revocations that did not exist when it was
generated.

## Bounded working set

The reconciler bounds its working set to `MAX_MANIFEST_TOMBSTONES` tombstones.
The bound is checked on the caller's evidence arrays *before* iterating them (a
sparse array can carry an enormous `length` cheaply), and the restored ledger is
read with an over-limit sentinel (`take: MAX + 1`) so at most one extra row is
fetched. A manifest or restored ledger beyond the bound is refused with a typed
`PayloadTooLargeError`, never partially applied. If the complete current evidence
cannot fit the bound, the restore stays quarantined and the caller must split or
re-author the evidence.

The manifest digest is computed from exactly the normalized snapshot that was
validated, and the host authority attests that one digest; the disaster module
never rereads the caller's mutable input arrays after validation.

## Write flow (fail closed)

One serializable transaction per attempt, bounded to three retries for
serialization/unique conflicts:

1. Lock the exact `memory_index_epoch` row `FOR UPDATE` and sample
   `clock_timestamp()`; an absent row means the scope is not provisioned.
2. Sample the host clock and refuse future or expired evidence.
3. Require the host attestation over the exact normalized manifest digest,
   restore identity and scope.
4. Re-sample the host clock after the awaited attestation and refuse evidence
   that expired while the host was deciding.
5. Read the restored ledger (capped by the over-limit sentinel). The manifest
   must be a **complete superset** of every restored tombstone with the exact
   epoch, reason, request reference and revocation instant. A missing or
   different restored row means the bundle is stale, incomplete or conflicting
   and is refused.
6. Refuse an epoch regression (`previousEpoch > currentEpoch`).
7. Re-sample the host clock at the last safe boundary, then append only the
   tombstones absent from the restored ledger and set the scope epoch to
   `currentEpoch` with reason `restore_reconciled`.
8. Return minimal evidence: counts, the previous and current epoch, and whether
   anything changed. An identical replay writes nothing and reports
   `changed: false`.

A refusal or failure anywhere rolls the whole transaction back, leaving the
restored copy exactly as quarantined. Because a record tombstone is permanent
for its `memory_id` and a scope tombstone at epoch `E` denies entries at or below
`E`, the restored records become unavailable to candidate selection and
hydration immediately after commit.

## Retrieval after reconciliation

No reader change is required. `PostgresMemoryCandidateQuery` and
`PostgresMemoryHydration` already join the exact current `memory_index_epoch` and
apply the shared tombstone predicate, so old-epoch derived rows are excluded and
a record tombstone denies even a later re-projection at a higher epoch.

## Not implemented

- Release/unquarantine, capability announcement, a producer or deployment
  surface, and any HTTP route. This module cannot make a restored database serve
  memory.
- Physical cleanup of derived rows or protected payload. The ledger and epoch
  fences make old content unavailable now; byte/metadata cleanup remains a
  separate host sweep.
- Reopening a revoked scope with fresh external consent, and restaging of index
  entries at the reconciled epoch. Both are separate, explicitly authorized
  units.
- Backup manifest production, artifact-content restore and cross-language
  parity. The evidence bundle is host-produced; this module only verifies and
  applies it.

## Verification

`tests/memory-restore-reconciliation.test.mjs` drives the module against a
migrated PostgreSQL from `scripts/verify-postgres-fixture.sh` (live cases skip
when `YANTRA_FIXTURE_POSTGRES_URL` is unset) and covers: applying a current record
tombstone so restored old content cannot be served, selective fencing after a
re-projection, whole-scope evidence that denies old and re-projected entries and
blocks publication at the reconciled epoch, deterministic idempotent replay,
null/mismatched/foreign attestations, expired and future evidence, provenance
mismatch, epoch regression, duplicate keys and malformed fields, an incomplete or
conflicting restored ledger, atomic rollback when the epoch application fails,
evidence that goes stale during the awaited attestation (nothing written), an
over-bound manifest refused before any iteration or database access, a tombstone
revoked after the manifest was generated, a restored ledger one past the working
set refused without partial application, and preservation of an unrelated tenant.
Static assertions pin that the module is private, never logs or fetches, never
deletes rows, never mentions release or a capability, locks the epoch row, uses
serializable transactions and database time, and records scope tombstones
scope-wide.
