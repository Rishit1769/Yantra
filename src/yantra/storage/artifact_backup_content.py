"""Trusted copy of manifest-referenced artifact content into a backup store (dream_build.md §12.8).

Scope
-----
The manifest module proves *which* immutable content a verified snapshot
references; this module is the byte half of the same requirement:

* the exact :class:`~yantra.storage.artifact_backup_manifest.ArtifactBackupManifest`
  is re-derived from the verified snapshot through
  :func:`verify_artifact_backup_manifest` before anything is copied. A changed
  snapshot, changed metadata evidence or unavailable source content therefore
  refuses the copy before a single target byte is written;
* every distinct referenced digest is read once through the trusted source
  :class:`~yantra.storage.artifact_bytes.ArtifactByteReader` and staged exactly
  once through the trusted target
  :class:`~yantra.storage.artifact_bytes.ArtifactByteStager`, which re-checks
  size and SHA-256, flushes the file and the publication directories and never
  overwrites conflicting bytes;
* owners and tenants that share one content blob stay separate manifest
  entries while the blob is copied once;
* success is only reported after the target is verified *independently*: a
  second reader is opened on the target store, its root identity must equal the
  stager's, and the whole manifest is re-derived against the target (and the
  same unchanged snapshot). Any shortfall raises; no completed receipt exists;
* a partial failure leaves already staged immutable bytes in the target store
  but never returns a receipt, and nothing in this module treats those bytes as
  a complete backup. Re-running the copy is the supported recovery;
* only content referenced by the manifest is copied: tombstoned references and
  unreferenced source blobs are never enumerated or transferred.

Trust boundary
--------------
* This is a host-privileged backup operation. It accepts no ``Principal`` and
  performs no per-request authorization; it is only for the trusted
  backup/restore owner of the host.
* The source and target stores are already-open, already-validated objects.
  Neither a filesystem path nor a content reference is accepted from a caller,
  model or request payload, and the target is never derived from the manifest.
* Source and target must be two distinct stores: equal root identity is
  refused, and so is one root nested inside the other, so a target can never be
  written into the store being read.
* Error messages are bounded and contain no host path, digest or payload. The
  returned receipt carries identity and hash evidence only.
* This module does not encrypt anything. The approved protocol keeps backup
  confidentiality on OS ACLs and volume encryption (FileVault, BitLocker or a
  tested equivalent) plus separate key management; no cryptography backend is
  introduced here.

What this module deliberately does not claim
--------------------------------------------
* It does not create the SQLite snapshot and does not build the manifest; both
  are inputs produced by their own units.
* It does not prove the target volume survives media failure, and a completed
  receipt is not a restore admission. Restore reconciliation (quarantine,
  post-backup tombstone merge, effect evidence) remains separate.
* It does not take a read lease or exclude a concurrent writer or sweep. A
  purge that removes source bytes during the copy surfaces as an unavailable
  content error, not a partial success.
* It is blocking. Call it from a worker thread.
* No Windows or non-POSIX host is verified here; the underlying stager and
  reader fail closed where their required host operations are unavailable.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from yantra.core.errors import StorageError
from yantra.storage.artifact_backup_manifest import (
    ArtifactBackupLimits,
    ArtifactBackupManifest,
    ArtifactBackupManifestIntegrityError,
    ArtifactBackupManifestInvalidRequestError,
    ArtifactBackupManifestLimitExceededError,
    ArtifactBackupManifestReport,
    ArtifactBackupManifestUnavailableError,
    verify_artifact_backup_manifest,
)
from yantra.storage.artifact_bytes import (
    ArtifactByteConflictError,
    ArtifactByteError,
    ArtifactByteReader,
    ArtifactByteStager,
)

# ---------------------------------------------------------------------------
# Errors.
# ---------------------------------------------------------------------------


class ArtifactBackupContentError(StorageError):
    """Base class for trusted artifact backup content failures; no paths or payloads."""

    code = "artifact_backup_content_error"


class ArtifactBackupContentInvalidRequestError(ArtifactBackupContentError):
    """The caller supplied the wrong value type, non-isolated stores or a bad limit."""

    code = "artifact_backup_content_invalid_request"


class ArtifactBackupContentUnavailableError(ArtifactBackupContentError):
    """The snapshot or its referenced source content cannot be verified or read.

    This is the "unavailable, not success" outcome: an unreadable snapshot, an
    absent or corrupt source blob and a source blob that disappears mid-copy all
    share it. Nothing that raised it may be reported as a completed backup.
    """

    code = "artifact_backup_content_unavailable"


class ArtifactBackupContentIntegrityError(ArtifactBackupContentError):
    """Metadata, snapshot, manifest or target bytes no longer match their evidence."""

    code = "artifact_backup_content_integrity"


class ArtifactBackupContentLimitExceededError(ArtifactBackupContentError):
    """The copy would exceed an explicit reference, read-size or byte budget."""

    code = "artifact_backup_content_limit_exceeded"


class ArtifactBackupContentConflictError(ArtifactBackupContentError):
    """Different bytes already occupy a referenced content address in the target."""

    code = "artifact_backup_content_conflict"


class ArtifactBackupContentCopyError(ArtifactBackupContentError):
    """Writing or flushing the target copy failed.

    A copy error means no completed receipt exists. Bytes already staged in the
    target remain immutable content addresses and are never treated as a
    finished bundle.
    """

    code = "artifact_backup_content_copy"


# ---------------------------------------------------------------------------
# Value types.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ArtifactBackupContentVerification:
    """Result of re-deriving a manifest against the target store.

    ``manifest`` is the re-derived evidence, which must equal the supplied
    manifest exactly. Counts describe what the target actually proved.
    """

    manifest: ArtifactBackupManifest
    verified_entries: int
    verified_contents: int
    verified_bytes: int


@dataclass(frozen=True, slots=True)
class ArtifactBackupContentReceipt:
    """Proof that the manifest's immutable content was copied *and* re-verified.

    The receipt exists only when the target store independently re-derived the
    same manifest from the same unchanged snapshot. ``copied_contents`` counts
    blobs newly created in the target; ``deduplicated_contents`` counts blobs
    that already held identical bytes. Neither figure is a restore admission.
    """

    snapshot_sha256: str
    manifest_digest: str
    copied_contents: int
    deduplicated_contents: int
    verified_entries: int
    verified_contents: int
    verified_bytes: int

    @property
    def total_contents(self) -> int:
        return self.copied_contents + self.deduplicated_contents


# ---------------------------------------------------------------------------
# Public surface.
# ---------------------------------------------------------------------------

#: Error messages reused by every refusal; they never carry a digest or path.
_UNAVAILABLE_MANIFEST: Final = "the snapshot or referenced artifact content is not available"
_INTEGRITY_MANIFEST: Final = "the snapshot or artifact manifest does not match its evidence"
_LIMIT_MANIFEST: Final = "artifact content exceeds a bounded backup budget"
_INVALID_MANIFEST: Final = "the snapshot or artifact manifest request is invalid"


def copy_artifact_backup_content(
    snapshot: str | os.PathLike[str],
    manifest: ArtifactBackupManifest,
    *,
    source: ArtifactByteReader,
    target: ArtifactByteStager,
    limits: ArtifactBackupLimits | None = None,
) -> ArtifactBackupContentReceipt:
    """Copy every manifest-referenced blob from ``source`` into ``target``.

    The manifest is first re-derived from the snapshot through the trusted
    manifest verifier (which also proves the source content), then each distinct
    digest is read through the source reader and staged once, then a fresh
    reader on the target store independently re-derives the same manifest
    against the same unchanged snapshot. Any failure raises a typed error and
    no receipt is returned. Blocking; call from a worker thread.
    """
    source_reader = _require_reader(source)
    target_stager = _require_stager(target)
    supplied = _require_manifest(manifest)
    effective = _require_limits(limits)
    _require_isolated_stores(source_reader, target_stager)

    verification = _verify_against(snapshot, supplied, reader=source_reader, limits=effective)
    contents = _distinct_content(supplied)

    copied = 0
    deduplicated = 0
    for digest in sorted(contents):
        size = contents[digest]
        data = _read_source(source_reader, digest, size, effective)
        try:
            receipt = target_stager.stage(data, expected_digest=digest, expected_size=size)
        except ArtifactByteConflictError:
            raise ArtifactBackupContentConflictError(
                "different bytes already occupy a referenced content address in the target"
            ) from None
        except ArtifactByteError:
            raise ArtifactBackupContentCopyError(
                "the artifact content could not be copied into the target"
            ) from None
        finally:
            del data
        if receipt.deduplicated:
            deduplicated += 1
        else:
            copied += 1

    target_verification = _verify_target(snapshot, supplied, target_stager, effective)
    if target_verification.manifest != verification.manifest:
        raise ArtifactBackupContentIntegrityError(
            "the target store does not reproduce the verified manifest"
        )
    return ArtifactBackupContentReceipt(
        snapshot_sha256=verification.manifest.snapshot_sha256,
        manifest_digest=verification.manifest.manifest_digest,
        copied_contents=copied,
        deduplicated_contents=deduplicated,
        verified_entries=target_verification.verified_entries,
        verified_contents=target_verification.verified_contents,
        verified_bytes=target_verification.verified_bytes,
    )


def verify_artifact_backup_content(
    snapshot: str | os.PathLike[str],
    manifest: ArtifactBackupManifest,
    *,
    target: ArtifactByteReader,
    limits: ArtifactBackupLimits | None = None,
) -> ArtifactBackupContentVerification:
    """Independently prove one backup target against snapshot and manifest.

    The supplied manifest's own digest is checked, the snapshot is revalidated
    and re-hashed, every scoped artifact row is re-decoded, and every distinct
    blob is re-hashed inside the target store. A mismatch raises a typed error
    and returns nothing. Blocking.
    """
    target_reader = _require_reader(target)
    supplied = _require_manifest(manifest)
    effective = _require_limits(limits)
    report = _verify_against(snapshot, supplied, reader=target_reader, limits=effective)
    return ArtifactBackupContentVerification(
        manifest=report.manifest,
        verified_entries=report.verified_entries,
        verified_contents=report.verified_contents,
        verified_bytes=report.verified_bytes,
    )


# ---------------------------------------------------------------------------
# Internals.
# ---------------------------------------------------------------------------


def _verify_against(
    snapshot: str | os.PathLike[str],
    manifest: ArtifactBackupManifest,
    *,
    reader: ArtifactByteReader,
    limits: ArtifactBackupLimits,
) -> ArtifactBackupManifestReport:
    """Run the trusted manifest verifier and map its refusals to this module."""
    try:
        return verify_artifact_backup_manifest(snapshot, manifest, reader=reader, limits=limits)
    except ArtifactBackupManifestInvalidRequestError:
        raise ArtifactBackupContentInvalidRequestError(_INVALID_MANIFEST) from None
    except ArtifactBackupManifestLimitExceededError:
        raise ArtifactBackupContentLimitExceededError(_LIMIT_MANIFEST) from None
    except ArtifactBackupManifestUnavailableError:
        raise ArtifactBackupContentUnavailableError(_UNAVAILABLE_MANIFEST) from None
    except ArtifactBackupManifestIntegrityError:
        raise ArtifactBackupContentIntegrityError(_INTEGRITY_MANIFEST) from None


def _verify_target(
    snapshot: str | os.PathLike[str],
    manifest: ArtifactBackupManifest,
    stager: ArtifactByteStager,
    limits: ArtifactBackupLimits,
) -> ArtifactBackupContentVerification:
    """Open a fresh reader on the target root and re-derive the manifest."""
    try:
        reader = ArtifactByteReader.open(stager.directory)
    except ArtifactByteError:
        raise ArtifactBackupContentUnavailableError(
            "the target artifact store is not available for verification"
        ) from None
    try:
        if reader.identity != stager.identity:
            raise ArtifactBackupContentIntegrityError(
                "the target artifact store changed during the copy"
            )
        return verify_artifact_backup_content(snapshot, manifest, target=reader, limits=limits)
    finally:
        reader.close()


def _distinct_content(manifest: ArtifactBackupManifest) -> dict[str, int]:
    """Return the deduplicated digest-to-size map the manifest already proved."""
    contents: dict[str, int] = {}
    for entry in manifest.entries:
        previous = contents.get(entry.digest)
        if previous is not None and previous != entry.size_bytes:
            raise ArtifactBackupContentIntegrityError(
                "referenced artifact content has inconsistent sizes"
            )
        contents[entry.digest] = entry.size_bytes
    return contents


def _read_source(
    reader: ArtifactByteReader,
    digest: str,
    size: int,
    limits: ArtifactBackupLimits,
) -> bytes:
    """Read one verified source blob under the manifest's read bound."""
    try:
        return reader.read_verified(digest, expected_size=size, max_bytes=limits.max_read_bytes)
    except ArtifactByteError:
        raise ArtifactBackupContentUnavailableError(_UNAVAILABLE_MANIFEST) from None


# ---------------------------------------------------------------------------
# Validation helpers.
# ---------------------------------------------------------------------------


def _require_reader(value: object) -> ArtifactByteReader:
    if not isinstance(value, ArtifactByteReader):
        raise ArtifactBackupContentInvalidRequestError(
            "source and target readers must be open ArtifactByteReader instances"
        )
    return value


def _require_stager(value: object) -> ArtifactByteStager:
    if not isinstance(value, ArtifactByteStager):
        raise ArtifactBackupContentInvalidRequestError(
            "the copy target must be an open ArtifactByteStager"
        )
    return value


def _require_manifest(value: object) -> ArtifactBackupManifest:
    if not isinstance(value, ArtifactBackupManifest):
        raise ArtifactBackupContentInvalidRequestError("manifest must be an ArtifactBackupManifest")
    return value


def _require_limits(value: object) -> ArtifactBackupLimits:
    if value is None:
        return ArtifactBackupLimits()
    if not isinstance(value, ArtifactBackupLimits):
        raise ArtifactBackupContentInvalidRequestError("limits must be ArtifactBackupLimits")
    return value


def _require_isolated_stores(source: ArtifactByteReader, target: ArtifactByteStager) -> None:
    """Refuse a target that is the source store or nested inside it (or vice versa)."""
    if source.identity == target.identity:
        raise ArtifactBackupContentInvalidRequestError(
            "the source and target artifact stores must be different stores"
        )
    source_root = _resolved_root(source.directory)
    target_root = _resolved_root(target.directory)
    if (
        source_root == target_root
        or source_root in target_root.parents
        or target_root in source_root.parents
    ):
        raise ArtifactBackupContentInvalidRequestError(
            "the source and target artifact stores must be isolated from each other"
        )


def _resolved_root(value: str) -> Path:
    try:
        return Path(value).resolve()
    except OSError:
        raise ArtifactBackupContentInvalidRequestError(
            "an artifact store root could not be resolved"
        ) from None


__all__ = [
    "ArtifactBackupContentConflictError",
    "ArtifactBackupContentCopyError",
    "ArtifactBackupContentError",
    "ArtifactBackupContentIntegrityError",
    "ArtifactBackupContentInvalidRequestError",
    "ArtifactBackupContentLimitExceededError",
    "ArtifactBackupContentReceipt",
    "ArtifactBackupContentUnavailableError",
    "ArtifactBackupContentVerification",
    "copy_artifact_backup_content",
    "verify_artifact_backup_content",
]
