# Artifact Byte Staging and Publication

Status: implemented and tested as a standalone primitive. No runtime path
stages artifacts yet; metadata commit, lineage, leases, orphan sweeping,
tombstones and backup manifests remain separate units.

This module implements the filesystem half of the approved artifact
transaction protocol (dream_build.md §12.1 and §12.8):

> write temp file under protected same-volume directory, validate digest and
> size, flush/fsync, atomic rename to content-addressed location, then commit
> metadata/reference with lineage and state. Never expose before metadata
> commit.

and the durability requirement that artifact bytes "live in protected
workspace storage with metadata in DB, atomic rename and orphan cleanup".

`yantra.storage.artifact_bytes` provides that primitive and nothing else: it
does not write metadata, expose a read or list API, lease, sweep, delete,
encrypt or back up.

## Content layout

The caller supplies one operator-chosen absolute root. The stager records its
`(st_dev, st_ino)` identity and creates two private children:

```
<root>/
  .staging/                           # private staging, mode 0700
    .stage-<uuid>.partial             # one write, mode 0600, never exposed
  artifacts/                          # published content, mode 0700
    <first two hex digits>/           # partition, mode 0700
      <64-character lowercase hex>    # immutable artifact bytes, mode 0600
```

Both directories are children of the root, so staging and publication are
always on the same device. The content-address partition and file name are
derived entirely from the validated digest; no caller-supplied path or prefix
is ever opened.

## Public surface

```python
from yantra.storage.artifact_bytes import (
    ArtifactBytePolicy,
    ArtifactByteStager,
    stage_artifact_bytes_async,
)

policy = ArtifactBytePolicy(max_artifact_bytes=8 * 1024 * 1024)
with ArtifactByteStager.open("/var/lib/yantra/artifacts", policy=policy) as stager:
    receipt = stager.stage(
        payload,
        expected_digest="<64 lowercase hex characters>",
        expected_size=len(payload),
    )
```

The call is blocking. Event-loop callers use the async wrapper, which runs it
on the default bounded thread pool:

```python
receipt = await stage_artifact_bytes_async(
    stager, payload, expected_digest=digest, expected_size=len(payload)
)
```

`ArtifactByteReceipt` is internal evidence for the later metadata commit:

| Field | Meaning |
|---|---|
| `digest` | the validated SHA-256 content address |
| `size_bytes` | the validated byte count |
| `content_ref` | portable `/`-separated reference (`artifacts/<prefix>/<digest>`) |
| `deduplicated` | true when proven identical bytes already existed |
| `file_fsynced` | the artifact file was flushed before the receipt |
| `directory_fsynced` | the entry and its parent store directories were flushed |

There is deliberately no `list`, `iter`, `scan` or `sweep` API. A caller can
address bytes only through an exact digest and size it already holds, so bytes
published before a metadata commit (orphans) cannot be discovered through this
module. `content_ref` is a reference, not a capability: resolving it is the job
of `yantra.storage.artifact_read`, which checks metadata, ownership and lineage
before asking for bytes.

## Verified reads

`ArtifactByteReader` is the read-only counterpart. `ArtifactByteReader.open`
validates the existing root and `artifacts` directory identity but **creates
nothing**: a missing store layout is `ArtifactByteUnavailableError`, not a
directory to be made. `read_verified(digest, expected_size, max_bytes)`:

* requires the exact 64-character lowercase digest, a declared size and a
  positive `max_bytes` limit no larger than the 1 GiB ceiling, and refuses a
  declared size above the limit before touching the filesystem;
* revalidates the root identity, the store directory and the partition
  relative to verified descriptors with `O_DIRECTORY | O_NOFOLLOW`, and
  requires the entry to be a regular file on the trusted device without
  group/world access;
* opens the entry with `O_NOFOLLOW`, compares `(st_dev, st_ino)` before and
  after the read, reads at most `min(expected_size, max_bytes)` bytes, and
  returns nothing unless the byte count equals the declared size and the
  SHA-256 equals the address;
* writes, flushes and unlinks nothing. A failed read leaves the store exactly
  as it was.

Read-side failures map to `ArtifactByteUnavailableError` (absent partition or
entry, size disagreement, digest disagreement, entry vanished mid-read), a
path rejection (symlink, non-regular entry, group/world access, cross-device
partition) or `ArtifactByteChangedError` (root or inode identity changed).
`yantra.storage.artifact_read` collapses all of them into one "not available"
result for callers.

## Publication protocol

```mermaid
flowchart TD
  Open["Open stager: validate root, record identity"] --> Reval["Revalidate root, staging and store dirs"]
  Reval --> Present{"Entry at digest?"}
  Present -->|"yes"| Prove["Read back, hash, check type/size/device/mode"]
  Prove -->|"matches"| Dedupe["fsync file and dir; receipt deduplicated"]
  Prove -->|"different bytes"| Conflict["Reject; never overwrite"]
  Present -->|"no"| Stage["Create O_EXCL staging file (0600)"]
  Stage --> Write["Write bounded chunks, hash while writing"]
  Write --> Validate{"Written size and digest match?"}
  Validate -->|"no"| Cleanup["Unlink staging; raise"]
  Validate -->|"yes"| Fsync["fsync staged file"]
  Fsync --> Link["Atomic hard link into content address"]
  Link -->|"EEXIST"| Race["Prove the concurrent winner's bytes"]
  Race -->|"matches"| Dedupe
  Race -->|"different"| Conflict
  Link -->|"created"| Finish["Unlink staging, fsync partition and staging dirs"]
  Finish --> Receipt["Receipt: created"]
```

Ordering guarantees:

1. Bytes are written under a hidden staging name that is never referenced by
   metadata.
2. Size and digest are validated against the declared values while writing.
3. The staged file is flushed with `fsync` before any content-addressed name
   exists.
4. Publication is one `os.link`, which is create-only. It fails rather than
   replacing an existing entry, so a different object can never be overwritten
   and no partially written file is ever visible under the content address.
5. The partition directory entry is flushed before the receipt is returned; the
   staging directory flush after unlinking is attempted and reported only as
   best effort (the receipt has no field for it).

## Deduplication proof

An existing entry at the content address is never trusted by name alone. Before
a duplicate receipt is returned, the stager:

* refuses a symlink or any non-regular entry instead of following it;
* requires the entry to be on the trusted device and not group- or
  world-writable;
* requires the stored size to equal the declared size;
* opens the file with `O_NOFOLLOW`, re-checks its device/inode identity, reads
  it in bounded chunks and hashes all of it, and requires that hash to equal
  the content address;
* flushes the existing file and its partition directory.

The same proof runs when a concurrent writer wins the hard-link race
(`EEXIST`): identical bytes produce a duplicate receipt, different bytes raise
`ArtifactByteConflictError` and the winner's bytes are left untouched.

## Security controls

* **Stable root identity.** The root is re-`lstat`ed and reopened with
  `O_DIRECTORY | O_NOFOLLOW` before every operation; its `(st_dev, st_ino)` must
  still match the recorded identity. A replaced or symlinked root fails closed.
* **Trusted dir-relative, no-follow access.** Staging, store and partition
  directories are opened relative to a verified parent descriptor with
  `O_DIRECTORY | O_NOFOLLOW` and re-checked by `fstat`, so a symlink swapped in
  at any component is rejected rather than followed.
* **Private permissions.** The staging and store directories, and every
  partition, are created `0700` and must not be group- or world-writable; the
  root must also be private on POSIX. Artifact and staging files are created
  `0600` with `O_CREAT | O_EXCL | O_NOFOLLOW`.
* **Digest-only addressing.** The digest must be exactly 64 lowercase
  hexadecimal characters. The partition and file name are derived from it, so
  absolute paths, `..`, prefixes and separators cannot enter filesystem calls.
* **Create-only publication.** Hard-link publication fails if the target
  exists. There is no rename-over or delete-then-write path.
* **Failure cleanup.** Every failure path unlinks the staging file created by
  that call. Publication happens only after validation and flush, so a failure
  never leaves a partial content-addressed entry.
* **Opaque errors.** Messages are bounded and contain no absolute host path,
  payload, digest fragment or credential.

## Failure behaviour

| Condition | Error | Filesystem outcome |
|---|---|---|
| payload length differs from declared size | `ArtifactByteSizeMismatchError` | nothing written |
| declared size outside policy | `ArtifactByteInvalidRequestError` | nothing written |
| malformed digest | `ArtifactByteInvalidRequestError` | nothing written |
| staged bytes hash to another digest | `ArtifactByteDigestMismatchError` | staging removed |
| short write, `ENOSPC`, `EDQUOT` | `ArtifactByteIOError` / `ArtifactByteInsufficientSpaceError` | staging removed |
| file or directory flush fails | `ArtifactByteIOError` | staging removed; a published entry is left valid but unreported |
| concurrent identical bytes | success | duplicate receipt, staging removed |
| concurrent or pre-existing different bytes | `ArtifactByteConflictError` | existing bytes untouched, staging removed |
| symlink, directory or special file at the content address | `ArtifactBytePathRejectedError` | entry untouched, staging removed |
| root or directory identity changed | `ArtifactByteChangedError` | nothing published |
| host lacks required primitives | `ArtifactByteUnsupportedError` | nothing written |
| stager already closed | `ArtifactByteStateError` | nothing written |

A directory flush failure after the hard link is deliberately not repaired by
deleting the entry: the bytes are valid and may be shared with a concurrent
writer. The call fails, so no metadata commit follows, and the entry is treated
as an orphan by the later sweep.

## Integration contract

This primitive is the "publish bytes first" half of the protocol. The caller
must still:

* commit the metadata row that references `content_ref` with `digest` and
  `size_bytes`, lineage and state, in a transaction;
* treat a crash after publication and before the metadata commit as an orphan,
  collected only by a sweep after a grace period and with no live lease;
* treat a metadata reference whose bytes are missing, truncated or
  digest-mismatched as unavailable, never as success;
* revoke access at tombstone time and remove physical bytes only after
  references and leases end;
* include referenced immutable artifact hashes in backup manifests and verify
  them on restore.

Nothing in this module decides whether bytes may be read, or when unpublished
bytes may be removed.

## Platform and filesystem limits

* Verified on macOS arm64 (APFS) with CPython 3.12.15.
* Linux shares the stdlib path but has no dedicated run here.
* Windows and other hosts without `dir_fd`, `O_NOFOLLOW`, create-only hard
  links or descriptor `fsync` are rejected with `ArtifactByteUnsupportedError`;
  nothing is simulated. No Windows parity is claimed.
* Only local filesystems are supported. Hard links and directory `fsync`
  semantics on network or shared volumes are not verified; such a host fails
  closed when the primitives report unsupported or an operation errors.
* Bytes are stored unencrypted. OS ACLs and volume encryption
  (FileVault/BitLocker) remain host responsibilities, as the specification
  requires where the threat model demands it.
* The stager serialises calls with an internal lock. It is safe to share across
  threads but performs no concurrent staging.
* An artifact is bounded by `max_artifact_bytes` (default 64 MiB, hard ceiling
  1 GiB); the whole payload is held in memory for hashing.

## Verification in this repository

`tests/unit/test_v1_artifact_bytes.py` covers, on a temporary store only:

* a new artifact staged, flushed and readable byte-for-byte at the derived
  content address, with `0600`/`0700` modes, one link and an empty staging
  directory;
* deduplication across a fresh stager instance, proving existing bytes and
  leaving the inode unchanged;
* the empty artifact;
* size and digest mismatches, including early rejection before staging;
* invalid digest forms (empty, short, uppercase, `..`, separator, non-hex);
* a scripted short write and `ENOSPC`, and a scripted file `fsync` failure,
  both leaving no staging file and no published entry;
* a deterministic concurrent identical publication (duplicate receipt) and a
  concurrent different publication (conflict, winner preserved);
* pre-existing different bytes and wrong-size bytes refused without overwrite;
* symlinked content address, symlinked root and symlinked private directories
  rejected without following, and a directory at the content address rejected;
* relative and group- or world-writable roots (including group-write-only and
  other-write-only modes) rejected, and a group-writable private directory
  rejected;
* closed-stager refusal;
* recorded `fsync` calls covering both the artifact file and a directory;
* the async wrapper offloading a successful stage.

The suite is 32 focused cases. Run with:

```bash
uv run pytest tests/unit/test_v1_artifact_bytes.py
uv run ruff check src/yantra/storage/artifact_bytes.py tests/unit/test_v1_artifact_bytes.py
uv run ruff format --check src/yantra/storage/artifact_bytes.py tests/unit/test_v1_artifact_bytes.py
uv run pyright src/yantra/storage/artifact_bytes.py
```

## Remaining work

* metadata transaction, lineage and state commit that references the receipt;
* lease-aware access: verified reads exist in `yantra.storage.artifact_read`,
  but in-flight lease tracking that defers physical cleanup is not wired;
* staging lease, crash detection and orphan sweep with a grace period;
* tombstone, revocation and deferred physical deletion;
* artifact manifest and hash verification in backup/restore;
* retention and size quotas beyond the per-artifact staging bound;
* runtime wiring and dedicated Windows and Linux verification.

Deduplication verifies the submitted payload digest and the existing bytes. Pre-existing files with group or world access are refused.
