# SQLite Artifact Writer

Status: implemented and tested as the main-adapter composition for artifact
publication, metadata and read leases. Physical purge, orphan sweep and the
verified read path are not wired.

`yantra.storage.sqlite_artifacts.SQLiteArtifactStore` binds the reviewed
artifact primitives to the real single-writer SQLite adapter:

* `yantra.storage.artifact_bytes.ArtifactByteStager` stages, validates,
  flushes and publishes bytes at a private content address;
* `yantra.storage.artifact_metadata` commits owner/tenant-scoped metadata and
  tombstones;
* `yantra.storage.artifact_leases` issues and releases bounded read leases and
  computes cleanup eligibility.

It is reached as `SQLiteStorage.open(...).artifacts` for the authenticated
principal. Every mutating call is one ordinary writer command on the same FIFO
writer lane and disk-reserve gate as session, event, transition and effect
writes; every read uses the bounded reader pool.

## Migration 4

Migration 4 adds `artifact_metadata` and `artifact_leases` (with their
indexes) to the adapter's checksummed migration ledger. It is additive:

* `_MIGRATIONS[4] = (MIGRATION_4_STATEMENTS, _MIGRATION_4_CHECKSUM)`, so an
  existing database records version 4 and its checksum exactly as applied;
* `MIGRATION_4_STATEMENTS` is frozen in `sqlite_artifacts` as a byte-for-byte
  copy of the reviewed DDL. It may never be edited after shipping;
* migrations 1-3 keep their committed checksums and statement bodies
  untouched: `2debc76c…` (v1), `a986b583…` (v2), `0b10e589…` (v3);
* an existing v3 database is snapshotted to a verified
  `*.pre-migration-v3-*.bak` before v4 runs, and the snapshot still verifies as
  exactly v3 with no artifact tables;
* `SQLiteGuarantees.schema_version` reports the on-disk ledger version (now
  `4`). The shared persistence protocol version reported by
  `PersistenceCapabilities.schema_version` remains `1`: service-schema
  negotiation is unchanged, and only the local SQLite migration version moved.

`sqlite.py` requires both artifact tables in `_REQUIRED_TABLES`, so a database
that claims v4 but lacks them fails closed at open.

## Host enablement

`SQLiteStorage.open` gains two host-bound arguments:

| Argument | Meaning |
|---|---|
| `artifact_root` | absolute, existing, private directory on one volume; opened and validated once as a no-follow, same-device tree before the database is migrated |
| `artifact_clock` | host-owned `ArtifactClockSource`; sampled inside each artifact writer command, on the writer thread |

Both are bound once by the host and never accepted per operation. When either
is omitted the ordinary data surface still migrates and works, `artifacts`
reports `enabled is False`, and every mutating artifact operation raises
`ArtifactStoreUnavailableError`. A bad or missing root fails `open` before any
migration runs; the stager is closed again if startup is then refused. An
explicit root without a clock also fails every publish before the payload bound
is copied or any staging runs, so no blob is created.

When an emergency reserve is configured, `open` also requires the artifact root
to be on the database volume: the reserve admits bytes by free space on that
volume, and a blob on another volume would not be covered by the measurement.
Without a reserve the value is never consulted.

The store exposes no owner, tenant, path, connection, SQL string or callback
parameter. The authenticated `Principal` is the only source of owner and
tenant. No operation returns a filesystem path, directory identity or content
reference; publication returns typed evidence only.

## Public surface

```python
published = await storage.artifacts.publish(
    payload, artifact_id=artifact_id, lineage=lineage
)
record = await storage.artifacts.get_artifact(artifact_id)
tombstone = await storage.artifacts.tombstone(
    artifact_id=artifact_id,
    expected_version=1,
    reason=ArtifactTombstoneReason.USER_DELETED,
)
lease = await storage.artifacts.acquire_lease(
    artifact_id=artifact_id, expected_version=1, lifetime=timedelta(minutes=5)
)
released = await storage.artifacts.release_lease(lease_id=lease.lease_id)
```

`publish` derives the digest and size from the payload, so a caller cannot
declare evidence that disagrees with the bytes. `ArtifactPublication` carries
`artifact_id`, `owner_id`, `tenant_id`, `digest`, `size_bytes`, `version`,
`registered_at`, `evidence_digest`, `created` and `deduplicated`.

## Publication order

1. `publish` derives the payload byte bound without copying, then takes one
   immutable copy. No digest, staging or metadata work happens before admission.
2. One ordinary writer command is admitted for the payload bound plus
   `ordinary_demand_bytes` (the configured ordinary DB/WAL growth). If a
   measured reserve admits it, the command runs on the writer thread; otherwise
   it is refused before any filesystem work.
3. Inside that command the copy is hashed, and
   `ArtifactByteStager.stage` re-proves any existing content-addressed bytes
   (same device, regular, private, declared size, matching digest, flushed), or
   writes bounded chunks to a private staging file, validates the digest and
   size, fsyncs the file, publishes with one create-only hard link, and flushes
   the partition, store and root directories.
4. Still inside the same command, `_commit_publication` samples the trusted
   clock and calls `register_artifact_metadata`, whose `BEGIN IMMEDIATE`
   transaction is the only place ownership and lineage become visible.
   Filesystem staging runs before that transaction starts, so no SQL transaction
   is open around it.

A typed receipt is never treated as proof of bytes by itself: the module always
composes it with the actual staged publish, and metadata is the visibility gate.
If the process stops between staging and commit, durable bytes are orphans and
no metadata row exists, so nothing is disclosed. A publication whose commit
fails leaves the same durable orphans. An explicit root without a trusted clock
is refused before the bound is derived, so it creates no blob.

### Exact replay

When an active row already exists, `_commit_publication` reuses its committed
`registered_at` instead of a fresh sample, so publishing the same bytes and the
same canonical lineage is idempotent (`created=False`, unchanged
`evidence_digest`, unchanged version). Different lineage, digest or size is an
`ArtifactMetadataConflict`; a tombstoned artifact can never be revived.

## Tombstones and leases

`tombstone`, `acquire_lease` and `release_lease` are ordinary writer commands,
so they serialise with publication and with every other write:

* a tombstone performs a compare-and-set on `expected_version`, increments the
  version, and is retained as committed pending-cleanup evidence; bytes are not
  touched;
* revocation is immediate: `get_artifact` and post-tombstone lease acquisition
  are `record_not_found`;
* a lease issued before the tombstone keeps protecting the digest for cleanup
  until it is released or expires, but never preserves read access;
* release is idempotent by lease id and returns the recorded evidence unchanged;
* every metadata and lease lookup is filtered by owner and tenant, so a foreign
  or other-tenant row is indistinguishable from a missing one.

## Disk pressure and failure behaviour

Artifact writes use `submit_write` (the ordinary lane), not `submit_effect_write`
and not the reserved settlement lane. They are therefore admitted or rejected by
the same WAL soft-limit and reserve-gate checks as any other ordinary write; a
refused command never runs its transaction and no payload is staged.
`publish` requests `ordinary_demand_bytes + payload_bound`, so a measured
reserve admits the blob and the database/WAL growth it causes together. A
payload whose sum exceeds the policy's `max_demand_bytes` is refused as
`demand_out_of_bounds` rather than staged. A later purge or read-lease path that
needs a measured reserve must add its own demand and is out of scope here.

SQLite failures are translated by the writer exactly like other commands:
`StorageConflictError` for constraint conflicts, `SQLiteBusyError`,
`SQLiteFullError` and `SQLiteCorruptError` for their conditions. Artifact-typed
errors pass through unchanged.

## Later coordination

The same composition must own later lifecycle steps:

* **Reads.** `ArtifactByteReader` / `read_artifact_bytes` are not wired. A
  verified read must acquire a lease through `storage.artifacts.acquire_lease`
  before returning bytes and release it through the same store, so a tombstone
  after the read cannot recall returned bytes. It must not open its own
  transaction or accept a caller path.
* **Purge.** A purge must evaluate `evaluate_artifact_cleanup_eligibility`
  under the same trusted clock, then hold the store-level writer exclusion — a
  command on the shared writer, or an equivalent exclusive lease — across the
  final check and the unlink. It must journal pending cleanup before unlinking
  and must never unlink from a reader thread.
* **Orphan sweep.** Publication-before-commit orphans need a separate
  grace-aware sweep with its own staged-byte evidence; they are never eligible
  through metadata/lease eligibility.

This unit never unlinks, moves, truncates, sweeps or backs up bytes, and adds no
artifact manifest to the pre-migration snapshot (which still covers only the
database file).

## Verification in this repository

`tests/unit/test_v1_sqlite_artifact_writer.py` covers, on a temporary database
and private artifact root only:

* a fresh database recording the frozen v1-v4 ledger, with migrations 1-3
  unchanged, and no snapshot on reopen;
* a v3 database upgraded additively with a verified `pre-migration-v3` snapshot
  that has no artifact tables;
* publication committing owner/tenant scope and typed evidence while bytes are
  visible on disk;
* staged-but-uncommitted invisibility: a failed metadata commit leaves bytes but
  no readable artifact, and a later publish reuses them;
* exact replay reusing the original registration time across a clock advance,
  and a changed-lineage conflict;
* missing content restaged with `deduplicated=False`, and changed content
  refused with `ArtifactByteConflictError`;
* owner and tenant isolation across metadata, leases and release;
* an active lease retained across a tombstone, immediate revocation, no
  revival, and idempotent release, all persisted across a reopen;
* fail-closed enablement for no root/clock and for a root without a clock, while
  the data surface still migrates to v4;
* a deterministic scripted reserve where the ordinary DB/WAL demand alone
  admits, but that demand plus a 2 MiB payload is refused: no blob, staging
  entry or metadata row appears, while a small payload still publishes and
  replays afterwards.

Run with:

```bash
uv run pytest tests/unit/test_v1_sqlite_artifact_writer.py
uv run pytest tests/unit/test_v1_sqlite_storage.py tests/unit/test_v1_sqlite_transitions.py \
  tests/unit/test_v1_sqlite_effect_writer.py tests/unit/test_v1_sqlite_migration_backup.py \
  tests/unit/test_v1_sqlite_backup.py
uv run ruff check src/yantra/storage/sqlite.py src/yantra/storage/sqlite_artifacts.py \
  tests/unit/test_v1_sqlite_artifact_writer.py
uv run pyright src/yantra/storage/sqlite.py src/yantra/storage/sqlite_artifacts.py \
  tests/unit/test_v1_sqlite_artifact_writer.py
```

## Platform

Byte staging requires directory-relative, no-follow operations, create-only
hard linking and descriptor fsync. A host without them fails closed with
`ArtifactByteUnsupportedError` at `open`. Verification so far is macOS only; no
Windows parity evidence is claimed.

## Remaining work

* wire the verified read path and its in-flight lease;
* the purge step with writer exclusion, journaling and a fresh verdict;
* a trusted deletion-dependency proof;
* orphan sweep, retention and backup manifests;
* runtime registration after a real artifact-producing tool call;
* Windows verification and a rolling schema upgrade of the frozen v4 body (none
  is planned; v4 is immutable).
