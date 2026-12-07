"""Focused tests for the trusted artifact backup content copy.

Every fixture is a temporary SQLite database created through the real adapter,
a temporary private source artifact store, a temporary private target store and
a snapshot produced by the verified backup primitive. No production database,
host-wide path or external effect is used. The POSIX-only staging and
directory-relative checks fail closed on other hosts; this suite records no
Windows parity evidence.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from unittest import mock
from uuid import UUID

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, Lineage, SourceKind
from yantra.storage.artifact_backup_content import (
    ArtifactBackupContentConflictError,
    ArtifactBackupContentCopyError,
    ArtifactBackupContentIntegrityError,
    ArtifactBackupContentInvalidRequestError,
    ArtifactBackupContentLimitExceededError,
    ArtifactBackupContentReceipt,
    ArtifactBackupContentUnavailableError,
    copy_artifact_backup_content,
    verify_artifact_backup_content,
)
from yantra.storage.artifact_backup_manifest import (
    ArtifactBackupLimits,
    create_artifact_backup_manifest,
)
from yantra.storage.artifact_bytes import (
    ArtifactByteIOError,
    ArtifactByteReader,
    ArtifactByteReceipt,
    ArtifactByteStager,
    ArtifactByteUnavailableError,
)
from yantra.storage.artifact_metadata import (
    ArtifactRegistrationRequest,
    ArtifactTombstoneReason,
    ArtifactTombstoneRequest,
    ensure_artifact_metadata_schema,
    register_artifact_metadata,
    tombstone_artifact_metadata,
)
from yantra.storage.sqlite import SQLiteStorage
from yantra.storage.sqlite_backup import backup_database

SAMPLE = b"yantra trusted backup content fixture bytes"
OTHER = b"yantra second trusted backup content fixture bytes"
ORPHAN = b"yantra unreferenced staging orphan bytes"
SAMPLE_DIGEST = hashlib.sha256(SAMPLE).hexdigest()
OTHER_DIGEST = hashlib.sha256(OTHER).hexdigest()
ORPHAN_DIGEST = hashlib.sha256(ORPHAN).hexdigest()

OWNER = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT = UUID("00000000-0000-4000-8000-0000000000a2")
OTHER_OWNER = UUID("00000000-0000-4000-8000-0000000000b1")
OTHER_TENANT = UUID("00000000-0000-4000-8000-0000000000b2")
INSTANCE = UUID("00000000-0000-4000-8000-0000000000d1")

ARTIFACT_A = UUID("00000000-0000-4000-8000-0000000000c1")
ARTIFACT_B = UUID("00000000-0000-4000-8000-0000000000c2")

REGISTERED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
TOMBSTONED_AT = datetime(2026, 1, 1, 12, 5, tzinfo=UTC)


def principal(*, owner: UUID = OWNER, tenant: UUID = TENANT) -> Principal:
    return Principal(
        owner_id=owner,
        tenant_id=tenant,
        instance_id=INSTANCE,
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def lineage(*, owner: UUID = OWNER) -> Lineage:
    return Lineage(
        owner_id=owner,
        source_kind=SourceKind.LOCAL,
        source_ref="artifact-source",
        source_version="v1",
        classification=Classification.USER_PRIVATE,
        provider_policy_version=1,
        purposes=("artifact.store",),
        destinations=("local",),
        content_digest=None,
        deletion_dependency_ids=(),
    )


@dataclass(frozen=True)
class Spec:
    artifact_id: UUID
    payload: bytes
    owner: UUID = OWNER
    tenant: UUID = TENANT

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.payload).hexdigest()


@dataclass(frozen=True)
class Source:
    snapshot: Path
    root: Path


async def _create_adapter_database(path: Path, root: Path) -> None:
    storage = await SQLiteStorage.open(path, principal=principal(), artifact_root=root)
    await storage.close()


def _stage(root: Path, payload: bytes) -> ArtifactByteReceipt:
    with ArtifactByteStager.open(root) as stager:
        return stager.stage(
            payload,
            expected_digest=hashlib.sha256(payload).hexdigest(),
            expected_size=len(payload),
        )


def _prepare(
    tmp_path: Path,
    specs: tuple[Spec, ...],
    *,
    tombstoned: tuple[UUID, ...] = (),
    orphan: bytes | None = None,
) -> Source:
    """Create a real v4 database, stage content, register metadata, snapshot."""
    root = tmp_path / "source"
    root.mkdir(mode=0o700, parents=True)
    database = tmp_path / "yantra.db"
    asyncio.run(_create_adapter_database(database, root))

    receipts: dict[str, ArtifactByteReceipt] = {}
    with ArtifactByteStager.open(root) as stager:
        for spec in specs:
            if spec.digest in receipts:
                continue
            receipts[spec.digest] = stager.stage(
                spec.payload,
                expected_digest=spec.digest,
                expected_size=len(spec.payload),
            )
        if orphan is not None:
            stager.stage(
                orphan,
                expected_digest=hashlib.sha256(orphan).hexdigest(),
                expected_size=len(orphan),
            )

    connection = sqlite3.connect(database, timeout=5.0, isolation_level=None)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        ensure_artifact_metadata_schema(connection)
        for spec in specs:
            register_artifact_metadata(
                connection,
                principal=principal(owner=spec.owner, tenant=spec.tenant),
                request=ArtifactRegistrationRequest(
                    artifact_id=spec.artifact_id,
                    receipt=receipts[spec.digest],
                    lineage=lineage(owner=spec.owner),
                    registered_at=REGISTERED_AT,
                ),
            )
        for artifact_id in tombstoned:
            spec = next(item for item in specs if item.artifact_id == artifact_id)
            tombstone_artifact_metadata(
                connection,
                principal=principal(owner=spec.owner, tenant=spec.tenant),
                request=ArtifactTombstoneRequest(
                    artifact_id=artifact_id,
                    expected_version=1,
                    reason=ArtifactTombstoneReason.USER_DELETED,
                    tombstoned_at=TOMBSTONED_AT,
                ),
            )
    finally:
        connection.close()

    snapshot = tmp_path / "snapshot.db"
    backup_database(database, snapshot)
    return Source(snapshot=snapshot, root=root)


def _target_root(tmp_path: Path) -> Path:
    root = tmp_path / "backup"
    root.mkdir(mode=0o700)
    return root


def _blob(root: Path, digest: str) -> Path:
    return root / "artifacts" / digest[:2] / digest


def _blob_count(root: Path) -> int:
    artifacts = root / "artifacts"
    if not artifacts.exists():
        return 0
    return sum(1 for path in artifacts.rglob("*") if path.is_file())


@pytest.fixture
def source(tmp_path: Path) -> Iterator[Source]:
    built = _prepare(
        tmp_path,
        (
            Spec(ARTIFACT_A, SAMPLE),
            Spec(ARTIFACT_B, OTHER),
        ),
    )
    yield built


# --------------------------------------------------------------------------- #
# Success path.
# --------------------------------------------------------------------------- #


def test_exact_copy_verifies_after_the_source_disappears(tmp_path: Path, source: Source) -> None:
    target_root = _target_root(tmp_path)
    with ArtifactByteReader.open(source.root) as reader:
        manifest = create_artifact_backup_manifest(source.snapshot, reader=reader)
        with ArtifactByteStager.open(target_root) as stager:
            receipt = copy_artifact_backup_content(
                source.snapshot, manifest, source=reader, target=stager
            )

    assert isinstance(receipt, ArtifactBackupContentReceipt)
    assert receipt.snapshot_sha256 == manifest.snapshot_sha256
    assert receipt.manifest_digest == manifest.manifest_digest
    assert receipt.copied_contents == 2
    assert receipt.deduplicated_contents == 0
    assert receipt.total_contents == 2
    assert receipt.verified_entries == 2
    assert receipt.verified_contents == 2
    assert receipt.verified_bytes == len(SAMPLE) + len(OTHER)
    assert _blob(target_root, SAMPLE_DIGEST).read_bytes() == SAMPLE
    assert _blob(target_root, OTHER_DIGEST).read_bytes() == OTHER

    os.rename(source.root, tmp_path / "source-gone")
    with ArtifactByteReader.open(target_root) as target_reader:
        verification = verify_artifact_backup_content(
            source.snapshot, manifest, target=target_reader
        )
    assert verification.manifest == manifest
    assert verification.verified_entries == 2
    assert verification.verified_contents == 2
    assert verification.verified_bytes == len(SAMPLE) + len(OTHER)


def test_shared_content_is_copied_once_while_scopes_stay_separate(tmp_path: Path) -> None:
    built = _prepare(
        tmp_path,
        (
            Spec(ARTIFACT_A, SAMPLE),
            Spec(ARTIFACT_B, SAMPLE, owner=OTHER_OWNER, tenant=OTHER_TENANT),
        ),
    )
    target_root = _target_root(tmp_path)
    with ArtifactByteReader.open(built.root) as reader:
        manifest = create_artifact_backup_manifest(built.snapshot, reader=reader)
        with ArtifactByteStager.open(target_root) as stager:
            with mock.patch.object(stager, "stage", wraps=stager.stage) as spy:
                receipt = copy_artifact_backup_content(
                    built.snapshot, manifest, source=reader, target=stager
                )
        assert spy.call_count == 1

    assert receipt.copied_contents == 1
    assert receipt.verified_entries == 2
    assert _blob_count(target_root) == 1
    assert _blob(target_root, SAMPLE_DIGEST).read_bytes() == SAMPLE


def test_tombstoned_and_unreferenced_source_content_are_not_copied(tmp_path: Path) -> None:
    built = _prepare(
        tmp_path,
        (
            Spec(ARTIFACT_A, SAMPLE),
            Spec(ARTIFACT_B, OTHER),
        ),
        tombstoned=(ARTIFACT_B,),
        orphan=ORPHAN,
    )
    target_root = _target_root(tmp_path)
    with ArtifactByteReader.open(built.root) as reader:
        manifest = create_artifact_backup_manifest(built.snapshot, reader=reader)
        with ArtifactByteStager.open(target_root) as stager:
            receipt = copy_artifact_backup_content(
                built.snapshot, manifest, source=reader, target=stager
            )

    assert [entry.artifact_id for entry in manifest.entries] == [ARTIFACT_A]
    assert receipt.verified_entries == 1
    assert _blob(target_root, SAMPLE_DIGEST).read_bytes() == SAMPLE
    assert not _blob(target_root, OTHER_DIGEST).exists()
    assert not _blob(target_root, ORPHAN_DIGEST).exists()

    target_reader = ArtifactByteReader.open(target_root)
    try:
        with pytest.raises(ArtifactByteUnavailableError):
            target_reader.read_verified(OTHER_DIGEST, expected_size=len(OTHER), max_bytes=1_048_576)
    finally:
        target_reader.close()


def test_identical_target_bytes_are_deduplicated_not_overwritten(
    tmp_path: Path, source: Source
) -> None:
    target_root = _target_root(tmp_path)
    _stage(target_root, SAMPLE)
    with ArtifactByteReader.open(source.root) as reader:
        manifest = create_artifact_backup_manifest(source.snapshot, reader=reader)
        with ArtifactByteStager.open(target_root) as stager:
            receipt = copy_artifact_backup_content(
                source.snapshot, manifest, source=reader, target=stager
            )

    assert receipt.deduplicated_contents == 1
    assert receipt.copied_contents == 1
    assert _blob(target_root, SAMPLE_DIGEST).read_bytes() == SAMPLE
    assert _blob(target_root, OTHER_DIGEST).read_bytes() == OTHER


# --------------------------------------------------------------------------- #
# Refusals before a completed receipt.
# --------------------------------------------------------------------------- #


def test_conflicting_target_bytes_are_refused(tmp_path: Path, source: Source) -> None:
    target_root = _target_root(tmp_path)
    partition = target_root / "artifacts" / SAMPLE_DIGEST[:2]
    partition.mkdir(mode=0o700, parents=True, exist_ok=True)
    conflicting = _blob(target_root, SAMPLE_DIGEST)
    conflicting.write_bytes(b"x" * len(SAMPLE))
    conflicting.chmod(0o600)

    with ArtifactByteReader.open(source.root) as reader:
        manifest = create_artifact_backup_manifest(source.snapshot, reader=reader)
        with ArtifactByteStager.open(target_root) as stager:
            with pytest.raises(ArtifactBackupContentConflictError):
                copy_artifact_backup_content(
                    source.snapshot, manifest, source=reader, target=stager
                )
            with pytest.raises(ArtifactBackupContentConflictError):
                copy_artifact_backup_content(
                    source.snapshot, manifest, source=reader, target=stager
                )

    assert conflicting.read_bytes() == b"x" * len(SAMPLE)


def test_missing_and_corrupt_source_bytes_are_unavailable(tmp_path: Path, source: Source) -> None:
    target_root = _target_root(tmp_path)
    with ArtifactByteReader.open(source.root) as reader:
        manifest = create_artifact_backup_manifest(source.snapshot, reader=reader)
        _blob(source.root, SAMPLE_DIGEST).unlink()
        with ArtifactByteStager.open(target_root) as stager:
            with pytest.raises(ArtifactBackupContentUnavailableError):
                copy_artifact_backup_content(
                    source.snapshot, manifest, source=reader, target=stager
                )
    assert _blob_count(target_root) == 0

    built = _prepare(tmp_path / "corrupt", (Spec(ARTIFACT_A, SAMPLE),))

    corrupt_target = tmp_path / "corrupt-backup"
    corrupt_target.mkdir(mode=0o700)
    with ArtifactByteReader.open(built.root) as reader:
        manifest = create_artifact_backup_manifest(built.snapshot, reader=reader)
        _blob(built.root, SAMPLE_DIGEST).write_bytes(b"x" * len(SAMPLE))
        with ArtifactByteStager.open(corrupt_target) as stager:
            with pytest.raises(ArtifactBackupContentUnavailableError):
                copy_artifact_backup_content(built.snapshot, manifest, source=reader, target=stager)
    assert _blob_count(corrupt_target) == 0


def test_manifest_budget_is_enforced_before_copy(tmp_path: Path, source: Source) -> None:
    target_root = _target_root(tmp_path)
    limits = ArtifactBackupLimits(
        max_references=10,
        max_read_bytes=max(len(SAMPLE), len(OTHER)),
        max_aggregate_bytes=max(len(SAMPLE), len(OTHER)) + 8,
    )
    with ArtifactByteReader.open(source.root) as reader:
        manifest = create_artifact_backup_manifest(source.snapshot, reader=reader)
        with ArtifactByteStager.open(target_root) as stager:
            with pytest.raises(ArtifactBackupContentLimitExceededError):
                copy_artifact_backup_content(
                    source.snapshot, manifest, source=reader, target=stager, limits=limits
                )
    assert _blob_count(target_root) == 0


def test_failing_copy_leaves_no_completed_receipt(tmp_path: Path, source: Source) -> None:
    target_root = _target_root(tmp_path)
    with ArtifactByteReader.open(source.root) as reader:
        manifest = create_artifact_backup_manifest(source.snapshot, reader=reader)
        with ArtifactByteStager.open(target_root) as stager:
            original = stager.stage
            calls = {"count": 0}

            def flaky(
                payload: bytes, *, expected_digest: str, expected_size: int
            ) -> ArtifactByteReceipt:
                calls["count"] += 1
                if calls["count"] == 2:
                    raise ArtifactByteIOError("simulated copy failure")
                return original(
                    payload,
                    expected_digest=expected_digest,
                    expected_size=expected_size,
                )

            with mock.patch.object(stager, "stage", side_effect=flaky):
                with pytest.raises(ArtifactBackupContentCopyError):
                    copy_artifact_backup_content(
                        source.snapshot, manifest, source=reader, target=stager
                    )

    assert calls["count"] == 2
    assert _blob_count(target_root) == 1
    with ArtifactByteReader.open(target_root) as target_reader:
        with pytest.raises(ArtifactBackupContentUnavailableError):
            verify_artifact_backup_content(source.snapshot, manifest, target=target_reader)


def test_tampered_manifest_is_refused_before_copy(tmp_path: Path, source: Source) -> None:
    target_root = _target_root(tmp_path)
    with ArtifactByteReader.open(source.root) as reader:
        manifest = create_artifact_backup_manifest(source.snapshot, reader=reader)
        forged_entry = replace(manifest.entries[0], digest="0" * 64)
        forged = replace(manifest, entries=(forged_entry, *manifest.entries[1:]))
        with ArtifactByteStager.open(target_root) as stager:
            with pytest.raises(ArtifactBackupContentIntegrityError):
                copy_artifact_backup_content(source.snapshot, forged, source=reader, target=stager)
    assert _blob_count(target_root) == 0


def test_changed_snapshot_fails_target_verification(tmp_path: Path, source: Source) -> None:
    target_root = _target_root(tmp_path)
    with ArtifactByteReader.open(source.root) as reader:
        manifest = create_artifact_backup_manifest(source.snapshot, reader=reader)
        with ArtifactByteStager.open(target_root) as stager:
            copy_artifact_backup_content(source.snapshot, manifest, source=reader, target=stager)

    connection = sqlite3.connect(source.snapshot)
    try:
        connection.execute("PRAGMA user_version = 7")
        connection.commit()
    finally:
        connection.close()

    with ArtifactByteReader.open(target_root) as target_reader:
        with pytest.raises(ArtifactBackupContentIntegrityError):
            verify_artifact_backup_content(source.snapshot, manifest, target=target_reader)


def test_removed_target_bytes_fail_verification(tmp_path: Path, source: Source) -> None:
    target_root = _target_root(tmp_path)
    with ArtifactByteReader.open(source.root) as reader:
        manifest = create_artifact_backup_manifest(source.snapshot, reader=reader)
        with ArtifactByteStager.open(target_root) as stager:
            copy_artifact_backup_content(source.snapshot, manifest, source=reader, target=stager)
    _blob(target_root, OTHER_DIGEST).unlink()

    with ArtifactByteReader.open(target_root) as target_reader:
        with pytest.raises(ArtifactBackupContentUnavailableError):
            verify_artifact_backup_content(source.snapshot, manifest, target=target_reader)


# --------------------------------------------------------------------------- #
# Store isolation and request validation.
# --------------------------------------------------------------------------- #


def test_identical_and_nested_stores_are_refused(tmp_path: Path, source: Source) -> None:
    with ArtifactByteReader.open(source.root) as reader:
        manifest = create_artifact_backup_manifest(source.snapshot, reader=reader)
        with ArtifactByteStager.open(source.root) as same_store:
            with pytest.raises(ArtifactBackupContentInvalidRequestError):
                copy_artifact_backup_content(
                    source.snapshot, manifest, source=reader, target=same_store
                )

        nested = source.root / "nested-backup"
        nested.mkdir(mode=0o700)
        with ArtifactByteStager.open(nested) as nested_store:
            with pytest.raises(ArtifactBackupContentInvalidRequestError):
                copy_artifact_backup_content(
                    source.snapshot, manifest, source=reader, target=nested_store
                )

    assert _blob_count(source.root) == 2


def test_invalid_request_values_are_refused(tmp_path: Path, source: Source) -> None:
    target_root = _target_root(tmp_path)
    with ArtifactByteReader.open(source.root) as reader:
        manifest = create_artifact_backup_manifest(source.snapshot, reader=reader)
        with ArtifactByteStager.open(target_root) as stager:
            with pytest.raises(ArtifactBackupContentInvalidRequestError):
                copy_artifact_backup_content(
                    source.snapshot,
                    manifest,
                    source=cast("ArtifactByteReader", stager),
                    target=stager,
                )
            with pytest.raises(ArtifactBackupContentInvalidRequestError):
                copy_artifact_backup_content(
                    source.snapshot,
                    manifest,
                    source=reader,
                    target=cast("ArtifactByteStager", reader),
                )
            with pytest.raises(ArtifactBackupContentInvalidRequestError):
                copy_artifact_backup_content(
                    source.snapshot,
                    cast("object", object()),  # type: ignore[arg-type]
                    source=reader,
                    target=stager,
                )
            with pytest.raises(ArtifactBackupContentInvalidRequestError):
                copy_artifact_backup_content(
                    source.snapshot,
                    manifest,
                    source=reader,
                    target=stager,
                    limits=cast("ArtifactBackupLimits", object()),
                )
            with pytest.raises(ArtifactBackupContentInvalidRequestError):
                verify_artifact_backup_content(
                    source.snapshot,
                    manifest,
                    target=cast("ArtifactByteReader", stager),
                )
    assert _blob_count(target_root) == 0


def test_receipt_carries_no_payload(tmp_path: Path, source: Source) -> None:
    target_root = _target_root(tmp_path)
    with ArtifactByteReader.open(source.root) as reader:
        manifest = create_artifact_backup_manifest(source.snapshot, reader=reader)
        with ArtifactByteStager.open(target_root) as stager:
            receipt = copy_artifact_backup_content(
                source.snapshot, manifest, source=reader, target=stager
            )

    rendered = repr(receipt).encode("utf-8")
    assert SAMPLE not in rendered
    assert OTHER not in rendered
    assert receipt.snapshot_sha256 == manifest.snapshot_sha256
    assert receipt.manifest_digest == manifest.manifest_digest
