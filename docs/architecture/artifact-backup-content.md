# Trusted Artifact Backup Content Copy

Status: implemented and tested as a standalone host-privileged primitive. No
snapshot creation, no manifest creation, no encryption backend, no purge and no
restore admission is included.

`yantra.storage.artifact_backup_content` implements the byte half of the
approved backup requirement (dream_build.md §12.8):

> Backup snapshots DB and referenced immutable artifact manifest, verifies
> hashes and lineage. Restore in quarantine; merge current revocation/deletion
> tombstones and post-backup effect evidence ... DB references missing/corrupt
> bytes are unavailable, not success.

It copies exactly the immutable content that a verified
`ArtifactBackupManifest` references from one trusted source store into one
trusted target store, using the existing exact `ArtifactByteReader` and
`ArtifactByteStager`, and reports success only after the target independently
reproduces the same manifest against the same unchanged snapshot.

## What it proves

1. The supplied manifest is re-derived from the verified snapshot through
   `verify_artifact_backup_manifest` *before* any target byte is written. A
   changed snapshot, changed metadata evidence, an invalid manifest digest or
   absent/corrupt source content refuses the copy first.
2. The manifest's own budgets (`max_references`, `max_read_bytes`,
   `max_aggregate_bytes`) are enforced before the copy, so an oversized
   reference set is refused rather than partially transferred.
3. Every distinct referenced digest is read once through the trusted source
   reader (`ArtifactByteReader.read_verified`: root revalidation, entry type,
   device, permissions, size and full SHA-256) and staged once through the
   trusted target stager (`ArtifactByteStager.stage`: size/hash validation,
   file `fsync`, create-only hard link publication and partition/store/root
   directory `fsync`).
4. Duplicate references to one content hash stay separate manifest entries
   while the blob is copied once; owners and tenants are never collapsed.
5. Only manifest-referenced content is copied. Tombstoned references are not in
   the manifest and unreferenced source blobs are never enumerated, so neither
   reaches the target.
6. Existing identical target bytes are proven and reused (`deduplicated`),
   while different bytes at the same content address are a conflict and are
   never overwritten.
7. Success requires independent verification: a fresh `ArtifactByteReader` is
   opened on the target root, its `DirectoryIdentity` must equal the stager's,
   and the whole manifest is re-derived against the target *and* the same
   snapshot. The frozen receipt is returned only when that derivation equals
   the supplied manifest.
8. A failure at any point raises a typed error and returns no receipt. Bytes
   already staged remain valid immutable content addresses, but they are never
   interpreted as a completed bundle; re-running the copy is the supported
   recovery.

## Public surface

```python
from yantra.storage.artifact_backup_content import (
    copy_artifact_backup_content,
    verify_artifact_backup_content,
)
from yantra.storage.artifact_backup_manifest import (
    ArtifactBackupLimits,
    create_artifact_backup_manifest,
)
from yantra.storage.artifact_bytes import ArtifactByteReader, ArtifactByteStager

with ArtifactByteReader.open("/var/lib/yantra/artifacts") as source:
    manifest = create_artifact_backup_manifest("/var/lib/yantra/yantra.db.snapshot", reader=source)
    with ArtifactByteStager.open("/Volumes/backup/yantra-artifacts") as target:
        receipt = copy_artifact_backup_content(
            "/var/lib/yantra/yantra.db.snapshot",
            manifest,
            source=source,                       # trusted, already-open store
            target=target,                       # trusted, already-open store
            limits=ArtifactBackupLimits(),        # same budgets as the manifest
        )

    # Later, and independently of the source store:
    with ArtifactByteReader.open("/Volumes/backup/yantra-artifacts") as target:
        verified = verify_artifact_backup_content(
            "/var/lib/yantra/yantra.db.snapshot", manifest, target=target
        )
```

`copy_artifact_backup_content` accepts an already verified snapshot path, an
exact `ArtifactBackupManifest`, and two already-open trusted stores. It accepts
no `Principal`, no destination path, no content reference and no model- or
request-supplied value.

`ArtifactBackupContentReceipt` carries:

* `snapshot_sha256` and `manifest_digest` (the evidence it verified against);
* `copied_contents` (blobs newly created) and `deduplicated_contents` (blobs
  already present with identical bytes), plus `total_contents`;
* `verified_entries`, `verified_contents` and `verified_bytes` from the
  independent target derivation.

It carries no payload bytes, no filesystem path and no lease or cleanup state.
The primitive is blocking; call it on a worker thread.

## Ordering

1. Validate argument types and limits.
2. Refuse a target whose root identity equals the source, or whose resolved
   root is the source root or nested inside it (and vice versa).
3. Re-derive the manifest from the snapshot against the source store; this
   enforces evidence, lineage and every budget.
4. Collapse the manifest to its distinct digest-to-size map (sizes already
   proven consistent).
5. For each digest in sorted order: read once through the source reader under
   `max_read_bytes`, stage once through the target stager, drop the payload
   reference, and count it as copied or deduplicated.
6. Open a fresh reader on the target root, require the stager's root identity,
   re-derive the manifest against the target and require an exact match with
   the supplied manifest.
7. Return the frozen receipt.

`verify_artifact_backup_content` checks the manifest's own digest, revalidates
and re-hashes the snapshot, re-decodes every scoped artifact row and re-hashes
every distinct blob inside the target store, then compares the re-derivation
with the supplied manifest.

## Refusal matrix

| Situation | Result | Bytes written? |
|---|---|---|
| wrong value type (source/target/manifest/limits) | `ArtifactBackupContentInvalidRequestError` | no |
| target is the source store, or one root is nested in the other | `ArtifactBackupContentInvalidRequestError` | no |
| snapshot absent, not SQLite, ledger older than 4, unreadable artifact metadata, absent/corrupt source content | `ArtifactBackupContentUnavailableError` | no |
| reference count, per-artifact read or aggregate byte budget exceeded | `ArtifactBackupContentLimitExceededError` | no |
| manifest digest invalid, metadata evidence mismatch, malformed reference, inconsistent size, changed snapshot | `ArtifactBackupContentIntegrityError` | no |
| different bytes occupy a referenced target content address | `ArtifactBackupContentConflictError` | no (existing bytes untouched) |
| write, link, flush or closed-stager failure while staging | `ArtifactBackupContentCopyError` | partial immutable bytes only; no receipt |
| target blob removed or changed before/after the copy | `ArtifactBackupContentUnavailableError` | existing bytes unchanged |
| target store changed so its root identity differs from the stager | `ArtifactBackupContentIntegrityError` | no receipt |

Error messages contain no host path, digest or payload.

## Bounds and assumptions recorded for review

* **Host-privileged and store-wide.** No `Principal` and no per-request
  authorization. Intended only for the trusted backup/restore owner of the
  local store; owner/tenant identity stays in every manifest entry so a later
  restore can rebind content.
* **Trusted inputs only.** The snapshot is produced and verified by the backup
  primitive, the manifest by the manifest unit, and both stores are already
  validated open objects. This module never derives a destination from the
  manifest or a caller string.
* **Store isolation by configured trust.** Equal root identity and nested roots
  are refused because writing a target inside the store being read would mix
  source and backup content on one trust surface.
* **Conservative partial-failure reading.** Staged immutable bytes survive a
  failed copy (they are safe content-address entries) but no receipt exists and
  no verification is implied. Callers must not treat such a target as a
  complete backup; re-running the copy is idempotent by construction.
* **No lease or writer exclusion.** A concurrent tombstone or purge that
  removes source bytes surfaces as `ArtifactBackupContentUnavailableError`.
  Sweep exclusion and a fresh cleanup verdict remain separate units.
* **Plaintext copy.** Bytes are copied unchanged. Confidentiality relies on OS
  ACLs and volume encryption per the approved protocol; adding a cryptography
  backend would require a separate architectural decision.

## What this does not claim

* It does not create the SQLite snapshot or the manifest (`backup_database`,
  `create_artifact_backup_manifest`).
* It does not encrypt the target, manage keys or prove media durability of the
  backup volume.
* It does not admit a restore. Quarantine, post-backup tombstone/effect
  reconciliation and claim invalidation remain the restore path.
* It does not purge torn or orphaned target bytes; they stay valid immutable
  content addresses until a sweep unit collects them.
* It does not serve the optional Prisma/PostgreSQL service.

## Platform and limits

* Verified on macOS arm64 (APFS) with the repository Python 3.12 toolchain.
* The copy inherits `ArtifactByteStager` and `ArtifactByteReader` host
  requirements (directory-relative no-follow opens, create-only hard links,
  descriptor `fsync`). Hosts without them fail closed. No Windows parity is
  claimed and Linux has no dedicated run in this repository.
* One artifact's bytes are held in worker memory between read and stage,
  bounded by `max_read_bytes`; distinct blobs are handled one at a time.

## Verification in this repository

`tests/unit/test_v1_artifact_backup_content.py` covers, on temporary databases,
persisted stores and snapshots only:

* an exact copy into a real protected target that still verifies after the
  source store is renamed away;
* shared content staged once while owner/tenant references stay separate;
* tombstoned references and unreferenced source blobs neither copied nor
  readable from the target;
* existing identical target bytes deduplicated rather than rewritten;
* conflicting target bytes refused with the conflicting file untouched;
* absent and corrupt source content refused before any target byte exists;
* the manifest aggregate budget enforced before the copy;
* a mid-copy failure returning no receipt and leaving a target that fails
  independent verification;
* a forged manifest refused before the copy;
* a snapshot changed after the copy failing target verification;
* target bytes removed after the copy failing verification;
* identical and nested stores refused;
* invalid source/target/manifest/limits values refused;
* the receipt carrying no payload.

Run with:

```bash
uv run pytest tests/unit/test_v1_artifact_backup_content.py
uv run ruff check src/yantra/storage/artifact_backup_content.py \
  tests/unit/test_v1_artifact_backup_content.py
uv run ruff format --check src/yantra/storage/artifact_backup_content.py \
  tests/unit/test_v1_artifact_backup_content.py
uv run pyright src/yantra/storage/artifact_backup_content.py
```

## Remaining work

* wiring the copy into the host backup lifecycle next to snapshot and manifest
  creation;
* encrypted backup storage and key management (separate decision);
* restore admission: quarantine, tombstone/effect reconciliation, claim
  invalidation;
* target sweep for torn or superseded backup content;
* dedicated Linux and Windows verification.
