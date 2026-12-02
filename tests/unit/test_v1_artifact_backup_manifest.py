"""Focused tests for the host-privileged verified artifact snapshot manifest.

Every fixture is a temporary SQLite database created through the real adapter,
a temporary private artifact store, and a snapshot produced by the verified
backup primitive. No production database, host-wide path or external effect is
used. The POSIX-only staging and directory-relative checks fail closed on other
hosts; this suite records no Windows parity evidence.
"""

from __future__ import annotations

import asyncio
import hashlib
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
from yantra.storage.artifact_backup_manifest import (
    DEFAULT_MAX_REFERENCES,
    MANIFEST_SCHEMA_VERSION,
    ArtifactBackupLimits,
    ArtifactBackupManifest,
    ArtifactBackupManifestIntegrityError,
    ArtifactBackupManifestInvalidRequestError,
    ArtifactBackupManifestLimitExceededError,
    ArtifactBackupManifestUnavailableError,
    ArtifactManifestEntry,
    create_artifact_backup_manifest,
    verify_artifact_backup_manifest,
)
from yantra.storage.artifact_bytes import (
    ArtifactByteReader,
    ArtifactByteReceipt,
    ArtifactByteStager,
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
from yantra.storage.sqlite_backup import backup_database, verify_snapshot

SAMPLE = b"yantra verified artifact manifest fixture bytes"
OTHER = b"yantra second artifact manifest fixture bytes"
SAMPLE_DIGEST = hashlib.sha256(SAMPLE).hexdigest()
OTHER_DIGEST = hashlib.sha256(OTHER).hexdigest()

OWNER = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT = UUID("00000000-0000-4000-8000-0000000000a2")
OTHER_OWNER = UUID("00000000-0000-4000-8000-0000000000b1")
OTHER_TENANT = UUID("00000000-0000-4000-8000-0000000000b2")
INSTANCE = UUID("00000000-0000-4000-8000-0000000000d1")

ARTIFACT_A = UUID("00000000-0000-4000-8000-0000000000c1")
ARTIFACT_B = UUID("00000000-0000-4000-8000-0000000000c2")
ARTIFACT_C = UUID("00000000-0000-4000-8000-0000000000c3")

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


class Fixture:
    def __init__(self, snapshot: Path, reader: ArtifactByteReader, root: Path) -> None:
        self.snapshot = snapshot
        self.reader = reader
        self.root = root

    def close(self) -> None:
        self.reader.close()


async def _create_adapter_database(path: Path, root: Path) -> None:
    storage = await SQLiteStorage.open(path, principal=principal(), artifact_root=root)
    await storage.close()


def _build(
    tmp_path: Path,
    specs: tuple[Spec, ...],
    *,
    tombstoned: tuple[UUID, ...] = (),
) -> Fixture:
    """Create a real v4 database, stage content, register metadata, snapshot."""
    root = tmp_path / "store"
    root.mkdir(mode=0o700)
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
    return Fixture(snapshot, ArtifactByteReader.open(root), root)


def _blob(root: Path, digest: str) -> Path:
    return root / "artifacts" / digest[:2] / digest


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Fixture]:
    fixture = _build(
        tmp_path,
        (
            Spec(ARTIFACT_A, SAMPLE),
            Spec(ARTIFACT_B, OTHER),
        ),
    )
    try:
        yield fixture
    finally:
        fixture.close()


def _digest_hex(value: str) -> bool:
    return len(value) == 64 and all(character in "0123456789abcdef" for character in value)


# ---------------------------------------------------------------------------
# Success path.
# ---------------------------------------------------------------------------


def test_manifest_binds_the_verified_snapshot_to_ordered_references(store: Fixture) -> None:
    manifest = create_artifact_backup_manifest(store.snapshot, reader=store.reader)
    report = verify_snapshot(store.snapshot)

    assert manifest.snapshot_sha256 == report.sha256
    assert manifest.snapshot_size_bytes == report.size_bytes
    assert manifest.snapshot_schema_version == report.schema_version
    assert [(entry.artifact_id, entry.digest) for entry in manifest.entries] == [
        (ARTIFACT_A, SAMPLE_DIGEST),
        (ARTIFACT_B, OTHER_DIGEST),
    ]
    assert manifest.distinct_content_count == 2
    assert manifest.total_content_bytes == len(SAMPLE) + len(OTHER)
    assert _digest_hex(manifest.manifest_digest)
    assert all(_digest_hex(entry.evidence_digest) for entry in manifest.entries)
    for entry in manifest.entries:
        assert entry.owner_id == OWNER
        assert entry.tenant_id == TENANT
        assert entry.registered_at == REGISTERED_AT
        assert entry.content_ref == f"artifacts/{entry.digest[:2]}/{entry.digest}"


def test_manifest_carries_no_artifact_bytes(store: Fixture) -> None:
    manifest = create_artifact_backup_manifest(store.snapshot, reader=store.reader)
    rendered = repr(manifest).encode("utf-8")

    assert SAMPLE not in rendered
    assert OTHER not in rendered
    assert not hasattr(manifest.entries[0], "data")
    assert MANIFEST_SCHEMA_VERSION == "artifact.backup.manifest/1"


def test_verification_succeeds_for_the_exact_manifest_and_content(store: Fixture) -> None:
    manifest = create_artifact_backup_manifest(store.snapshot, reader=store.reader)
    report = verify_artifact_backup_manifest(store.snapshot, manifest, reader=store.reader)

    assert report.manifest == manifest
    assert report.verified_entries == 2
    assert report.verified_contents == 2
    assert report.verified_bytes == len(SAMPLE) + len(OTHER)


def test_shared_content_is_read_once_while_scopes_stay_separate(tmp_path: Path) -> None:
    fixture = _build(
        tmp_path,
        (
            Spec(ARTIFACT_A, SAMPLE),
            Spec(ARTIFACT_B, SAMPLE, owner=OTHER_OWNER, tenant=OTHER_TENANT),
        ),
    )
    try:
        with mock.patch.object(
            fixture.reader, "read_verified", wraps=fixture.reader.read_verified
        ) as spy:
            manifest = create_artifact_backup_manifest(fixture.snapshot, reader=fixture.reader)
        assert spy.call_count == 1
        assert manifest.distinct_content_count == 1
        assert manifest.total_content_bytes == len(SAMPLE)
        assert [(entry.owner_id, entry.artifact_id) for entry in manifest.entries] == [
            (OWNER, ARTIFACT_A),
            (OTHER_OWNER, ARTIFACT_B),
        ]
        assert {entry.digest for entry in manifest.entries} == {SAMPLE_DIGEST}
    finally:
        fixture.close()


def test_tombstoned_references_are_excluded(tmp_path: Path) -> None:
    fixture = _build(
        tmp_path,
        (
            Spec(ARTIFACT_A, SAMPLE),
            Spec(ARTIFACT_B, OTHER),
        ),
        tombstoned=(ARTIFACT_B,),
    )
    try:
        manifest = create_artifact_backup_manifest(fixture.snapshot, reader=fixture.reader)
    finally:
        fixture.close()

    assert [entry.artifact_id for entry in manifest.entries] == [ARTIFACT_A]
    assert manifest.total_content_bytes == len(SAMPLE)


# ---------------------------------------------------------------------------
# Unavailable content and snapshot.
# ---------------------------------------------------------------------------


def test_absent_bytes_fail_the_manifest(store: Fixture) -> None:
    _blob(store.root, SAMPLE_DIGEST).unlink()

    with pytest.raises(ArtifactBackupManifestUnavailableError):
        create_artifact_backup_manifest(store.snapshot, reader=store.reader)


def test_corrupt_bytes_fail_the_manifest(store: Fixture) -> None:
    blob = _blob(store.root, SAMPLE_DIGEST)
    blob.write_bytes(b"x" * len(SAMPLE))

    with pytest.raises(ArtifactBackupManifestUnavailableError):
        create_artifact_backup_manifest(store.snapshot, reader=store.reader)


def test_missing_or_non_sqlite_snapshot_is_unavailable(tmp_path: Path, store: Fixture) -> None:
    with pytest.raises(ArtifactBackupManifestUnavailableError):
        create_artifact_backup_manifest(tmp_path / "absent.db", reader=store.reader)

    text = tmp_path / "not-a-database.db"
    text.write_text("not sqlite", encoding="utf-8")
    with pytest.raises(ArtifactBackupManifestUnavailableError):
        create_artifact_backup_manifest(text, reader=store.reader)


# ---------------------------------------------------------------------------
# Integrity failures.
# ---------------------------------------------------------------------------


def test_tampered_metadata_evidence_is_refused(store: Fixture) -> None:
    connection = sqlite3.connect(store.snapshot)
    try:
        connection.execute("UPDATE artifact_metadata SET size_bytes = size_bytes + 1")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(ArtifactBackupManifestIntegrityError):
        create_artifact_backup_manifest(store.snapshot, reader=store.reader)


def test_malformed_content_reference_is_refused(store: Fixture) -> None:
    connection = sqlite3.connect(store.snapshot)
    try:
        connection.execute("UPDATE artifact_metadata SET content_ref = 'artifacts/zz/other'")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(ArtifactBackupManifestIntegrityError):
        create_artifact_backup_manifest(store.snapshot, reader=store.reader)


def test_naive_registration_time_is_refused(store: Fixture) -> None:
    connection = sqlite3.connect(store.snapshot)
    try:
        connection.execute("UPDATE artifact_metadata SET registered_at = '2026-01-01T12:00:00'")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(ArtifactBackupManifestIntegrityError):
        create_artifact_backup_manifest(store.snapshot, reader=store.reader)


def test_changed_snapshot_fails_verification(store: Fixture) -> None:
    manifest = create_artifact_backup_manifest(store.snapshot, reader=store.reader)
    connection = sqlite3.connect(store.snapshot)
    try:
        connection.execute("PRAGMA user_version = 7")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(ArtifactBackupManifestIntegrityError):
        verify_artifact_backup_manifest(store.snapshot, manifest, reader=store.reader)


def test_tampered_manifest_is_refused_before_reading(store: Fixture) -> None:
    manifest = create_artifact_backup_manifest(store.snapshot, reader=store.reader)
    forged_entry = replace(manifest.entries[0], digest="0" * 64)
    forged = replace(
        manifest,
        entries=(forged_entry, *manifest.entries[1:]),
    )

    with pytest.raises(ArtifactBackupManifestIntegrityError):
        verify_artifact_backup_manifest(store.snapshot, forged, reader=store.reader)

    corrupted_digest = replace(manifest, manifest_digest="0" * 64)
    with pytest.raises(ArtifactBackupManifestIntegrityError):
        verify_artifact_backup_manifest(store.snapshot, corrupted_digest, reader=store.reader)


# ---------------------------------------------------------------------------
# Bounds and request validation.
# ---------------------------------------------------------------------------


def test_reference_count_bound_refuses_a_larger_snapshot(store: Fixture) -> None:
    limits = ArtifactBackupLimits(max_references=1, max_read_bytes=1024, max_aggregate_bytes=4096)

    with pytest.raises(ArtifactBackupManifestLimitExceededError):
        create_artifact_backup_manifest(store.snapshot, reader=store.reader, limits=limits)


def test_per_artifact_read_limit_is_enforced(store: Fixture) -> None:
    limits = ArtifactBackupLimits(
        max_references=DEFAULT_MAX_REFERENCES,
        max_read_bytes=1,
        max_aggregate_bytes=4096,
    )

    with pytest.raises(ArtifactBackupManifestLimitExceededError):
        create_artifact_backup_manifest(store.snapshot, reader=store.reader, limits=limits)


def test_aggregate_budget_is_enforced_over_distinct_content(store: Fixture) -> None:
    ceiling = max(len(SAMPLE), len(OTHER)) + 8
    limits = ArtifactBackupLimits(
        max_references=DEFAULT_MAX_REFERENCES,
        max_read_bytes=ceiling,
        max_aggregate_bytes=ceiling,
    )

    with pytest.raises(ArtifactBackupManifestLimitExceededError):
        create_artifact_backup_manifest(store.snapshot, reader=store.reader, limits=limits)


def test_invalid_requests_are_refused(store: Fixture) -> None:
    with pytest.raises(ArtifactBackupManifestInvalidRequestError):
        ArtifactBackupLimits(max_references=0)
    with pytest.raises(ArtifactBackupManifestInvalidRequestError):
        ArtifactBackupLimits(max_read_bytes=0)
    with pytest.raises(ArtifactBackupManifestInvalidRequestError):
        ArtifactBackupLimits(max_read_bytes=4096, max_aggregate_bytes=1024)
    with pytest.raises(ArtifactBackupManifestInvalidRequestError):
        create_artifact_backup_manifest(
            store.snapshot,
            reader=cast("ArtifactByteReader", object()),
        )
    with pytest.raises(ArtifactBackupManifestInvalidRequestError):
        verify_artifact_backup_manifest(
            store.snapshot,
            cast("ArtifactBackupManifest", object()),
            reader=store.reader,
        )


def test_entry_type_is_the_published_identity_shape() -> None:
    entry = ArtifactManifestEntry(
        owner_id=OWNER,
        tenant_id=TENANT,
        artifact_id=ARTIFACT_C,
        content_ref=f"artifacts/{SAMPLE_DIGEST[:2]}/{SAMPLE_DIGEST}",
        digest=SAMPLE_DIGEST,
        size_bytes=len(SAMPLE),
        version=1,
        registered_at=REGISTERED_AT,
        evidence_digest="0" * 64,
    )
    assert entry.artifact_id == ARTIFACT_C
    assert entry.content_ref.endswith(SAMPLE_DIGEST)
