# Verified Artifact Snapshot Manifest

Status: implemented and tested as a standalone host-privileged primitive. No
physical backup, no purge, no restore admission and no runtime wiring is
included.

`yantra.storage.artifact_backup_manifest` implements the manifest half of the
approved backup requirement (dream_build.md §12.8):

> Backup snapshots DB and referenced immutable artifact manifest, verifies
> hashes and lineage. Restore in quarantine; merge current revocation/deletion
> tombstones and post-backup effect evidence ... DB references missing/corrupt
> bytes are unavailable, not success.

The primitive binds one verified SQLite snapshot to one canonical, versioned,
ordered manifest of every committed **active** artifact reference in that
snapshot, and proves the referenced immutable content by SHA-256 and size using
`ArtifactByteReader`.

## What it proves

1. The snapshot file passes the reviewed offline validation in
   `yantra.storage.sqlite_backup.verify_snapshot` (`integrity_check`,
   `foreign_key_check`, migration ledger, table set, event order and row
   identity), and its ledger is at least migration 4, the version that owns
   `artifact_metadata`.
2. Every `active` artifact row decodes through the artifact metadata module's
   canonical row decoder: the typed lineage, the exact normalized content
   reference, the digest, size, owner and registration time are re-derived and
   must match the stored immutable evidence digest. Tombstoned rows are
   excluded, never replayed.
3. The snapshot's SHA-256 is bound into the manifest, together with its size and
   schema version, and the file is re-hashed and its identity re-checked after
   the scan; a snapshot that changed while the manifest was built fails closed.
4. Every distinct content digest is read once through
   `ArtifactByteReader.read_verified`, which revalidates the trusted store root
   and re-hashes the exact bytes. Absent, truncated or mismatched bytes raise
   `ArtifactBackupManifestUnavailableError`; they never become a skipped entry.
5. Distinct owner/tenant references to the same content stay separate manifest
   entries while the shared blob is hashed once. Deduplication never collapses
   two scopes.
6. The manifest digest is a canonical JSON SHA-256 over the snapshot binding,
   the deduplicated content totals and every ordered entry. Verification
   re-derives the manifest from the snapshot and requires an exact match.

## Public surface

```python
from yantra.storage.artifact_backup_manifest import (
    ArtifactBackupLimits,
    create_artifact_backup_manifest,
    verify_artifact_backup_manifest,
)
from yantra.storage.artifact_bytes import ArtifactByteReader

with ArtifactByteReader.open("/var/lib/yantra/artifacts") as reader:
    manifest = create_artifact_backup_manifest(
        "/var/lib/yantra/yantra.db.snapshot",        # verified snapshot file
        reader=reader,                                # trusted store root
        limits=ArtifactBackupLimits(
            max_references=1_000,                     # bounded scan
            max_read_bytes=64 * 1024 * 1024,          # per-artifact read limit
            max_aggregate_bytes=2 * 1024 * 1024 * 1024,  # distinct content budget
        ),
    )

    report = verify_artifact_backup_manifest(
        "/var/lib/yantra/yantra.db.snapshot",
        manifest,
        reader=reader,
    )
```

`ArtifactBackupManifest` carries:

* `snapshot_sha256`, `snapshot_size_bytes`, `snapshot_schema_version`;
* `entries`: an ordered tuple of `ArtifactManifestEntry` — `owner_id`,
  `tenant_id`, `artifact_id`, `content_ref`, `digest`, `size_bytes`, `version`,
  `registered_at`, `evidence_digest`;
* `distinct_content_count` and `total_content_bytes`;
* `manifest_digest`.

It carries no payload bytes, no filesystem path and no lease or cleanup state.
The primitive is blocking; call it on a worker thread.

## Ordering

1. Resolve and validate the snapshot through the backup primitive.
2. Read active rows in `(owner_id, tenant_id, artifact_id)` order with a bound
   of `max_references + 1`, so an oversized snapshot is refused rather than
   truncated.
3. Decode every row and reject any evidence, reference, identity, time or size
   inconsistency.
4. Enforce the per-artifact read limit and the aggregate distinct-content byte
   budget before reading anything.
5. Re-hash every distinct content digest once and discard the bytes.
6. Re-hash the snapshot and compare its file identity with the pre-scan
   observation.
7. Compute the canonical manifest digest.

`verify_artifact_backup_manifest` first checks the supplied manifest against its
own digest, then repeats the whole derivation and compares the result field by
field.

## Refusal matrix

| Situation | Result | Content read? |
|---|---|---|
| snapshot absent, not SQLite, or fails ledger/integrity/foreign-key validation | `ArtifactBackupManifestUnavailableError` | no |
| snapshot ledger older than migration 4 | `ArtifactBackupManifestUnavailableError` | no |
| snapshot `artifact_metadata` cannot be queried | `ArtifactBackupManifestUnavailableError` | no |
| more active references than `max_references` | `ArtifactBackupManifestLimitExceededError` | no |
| one artifact larger than `max_read_bytes` | `ArtifactBackupManifestLimitExceededError` | no |
| distinct content larger than `max_aggregate_bytes` | `ArtifactBackupManifestLimitExceededError` | no |
| row no longer matches its evidence digest, malformed content reference, non-UTC registration time, inconsistent owner or size | `ArtifactBackupManifestIntegrityError` | no |
| non-active row returned by the query | `ArtifactBackupManifestIntegrityError` | no |
| two references disagree on the size of one digest | `ArtifactBackupManifestIntegrityError` | no |
| absent, truncated or digest-mismatched content | `ArtifactBackupManifestUnavailableError` | attempted, never accepted |
| snapshot changed during the scan | `ArtifactBackupManifestIntegrityError` | read, then discarded |
| supplied manifest's canonical digest or any field disagrees with the re-derivation | `ArtifactBackupManifestIntegrityError` | re-derived |
| wrong value type or out-of-bound limit | `ArtifactBackupManifestInvalidRequestError` | no |

Error messages contain no host path, digest or payload.

## Bounds

* `max_references` defaults to 1,000 with a 5,000 ceiling. The canonical
  manifest encoding is also size-bounded; exceeding it raises the limit error
  rather than collapsing integrity evidence.
* `max_read_bytes` defaults to the artifact byte ceiling (1 GiB per artifact).
* `max_aggregate_bytes` defaults to 8 GiB of **distinct** content; the ceiling
  is 1 TiB. `max_read_bytes` may not exceed the aggregate budget.

## Assumptions recorded for review

* **Host-privileged and store-wide.** The primitive accepts no `Principal` and
  performs no per-request authorization. It is intended only for the trusted
  backup/restore owner of the local store; scope identity is preserved in every
  entry so a later restore can rebind content to its owner/tenant.
* **Canonical decoder reuse.** Active rows are decoded with the artifact
  metadata module's own row decoder rather than a second implementation of the
  evidence digest. That private seam is reused deliberately so the manifest and
  the access path can never disagree about what valid evidence is. The module
  itself is unchanged in this unit.
* **Active rows only.** A tombstoned reference is intentionally not in the
  manifest. Reconciling post-backup tombstones and invalidating old claims
  belongs to the restore admission path, not here.
* **No lease.** A concurrent tombstone or purge cannot invalidate the snapshot's
  evidence, but a purge that removes bytes before a later restore surfaces as
  unavailable content. Writer exclusion and a fresh cleanup verdict remain
  separate units.

## What this does not claim

* It does not create the SQLite backup, copy or encrypt artifact bytes, purge
  tombstones, or admit a restore.
* It does not produce the Prisma/PostgreSQL service artifact manifest.
* It does not prove that the store root is unchanged after the manifest is
  produced; verification re-reads both the snapshot and the store.

## Platform and limits

* Verified on macOS arm64 (APFS) with CPython 3.12.15.
* Content verification depends on `ArtifactByteReader`, which fails closed on
  hosts without directory-relative no-follow opens. No Windows parity is
  claimed and Linux has no dedicated run in this repository.
* Snapshot files are ordinary SQLite and are not encrypted; OS ACLs and volume
  encryption remain host responsibilities.
* The whole byte content of one artifact is held in worker memory during its
  verification, bounded by `max_read_bytes`.

## Verification in this repository

`tests/unit/test_v1_artifact_backup_manifest.py` covers, on temporary databases
and stores only:

* a manifest over a real adapter-created v4 snapshot and real staged content,
  with ordered entries, snapshot binding, canonical hashes and no payload in the
  manifest;
* exact verification returning the same manifest and counts;
* shared content read once while two owner/tenant references remain separate
  entries;
* tombstoned references excluded;
* absent and corrupt bytes, an absent snapshot and a non-SQLite file all
  unavailable;
* tampered metadata evidence, a malformed content reference and a naive
  registration time refused as integrity errors;
* a snapshot changed after the manifest was built failing verification;
* a forged entry and a forged manifest digest both refused before content is
  re-read;
* reference-count, per-artifact and aggregate byte bounds enforced;
* invalid reader, manifest and limit values refused.

Run with:

```bash
uv run pytest tests/unit/test_v1_artifact_backup_manifest.py
uv run ruff check src/yantra/storage/artifact_backup_manifest.py \
  tests/unit/test_v1_artifact_backup_manifest.py
uv run ruff format --check src/yantra/storage/artifact_backup_manifest.py \
  tests/unit/test_v1_artifact_backup_manifest.py
uv run pyright src/yantra/storage/artifact_backup_manifest.py
```

## Remaining work

* physical backup of the referenced content set and encrypted backup storage;
* restore admission: quarantine, post-backup tombstone/effect reconciliation and
  claim invalidation;
* purge eligibility and writer exclusion when content is removed;
* wiring into the runtime backup lifecycle and the optional service manifest;
* dedicated Linux and Windows verification.
