"""Focused tests for bounded artifact leases and cleanup eligibility.

Every fixture works in pytest's temporary directory with a real temporary
SQLite database. No production database, artifact store or host path outside
the test directory is used, and the module under test performs no filesystem
work.
"""

from __future__ import annotations

import dataclasses
import hashlib
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, Lineage, SourceKind
from yantra.storage.artifact_bytes import ArtifactByteReceipt
from yantra.storage.artifact_leases import (
    MAX_ARTIFACT_LEASE_LIFETIME,
    MAX_ORPHAN_GRACE,
    ArtifactCleanupBlock,
    ArtifactCleanupEligibility,
    ArtifactLease,
    ArtifactLeaseConflict,
    ArtifactLeaseError,
    ArtifactLeaseInitializationError,
    ArtifactLeaseIntegrityError,
    ArtifactLeaseNotFound,
    ArtifactLeaseRequest,
    ArtifactLeaseState,
    acquire_artifact_lease,
    ensure_artifact_lease_schema,
    evaluate_artifact_cleanup_eligibility,
    get_artifact_lease,
    release_artifact_lease,
)
from yantra.storage.artifact_metadata import (
    ArtifactMetadataNotFound,
    ArtifactRegistrationRequest,
    ArtifactTombstoneReason,
    ArtifactTombstoneRequest,
    ensure_artifact_metadata_schema,
    normalize_content_ref,
    register_artifact_metadata,
    tombstone_artifact_metadata,
)

SAMPLE = b"yantra artifact lease fixture bytes"
SAMPLE_DIGEST = hashlib.sha256(SAMPLE).hexdigest()

OWNER = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT = UUID("00000000-0000-4000-8000-0000000000a2")
OTHER_OWNER = UUID("00000000-0000-4000-8000-0000000000b1")
OTHER_TENANT = UUID("00000000-0000-4000-8000-0000000000b2")
ARTIFACT_A = UUID("00000000-0000-4000-8000-0000000000c1")
ARTIFACT_B = UUID("00000000-0000-4000-8000-0000000000c2")
INSTANCE = UUID("00000000-0000-4000-8000-0000000000d1")

REGISTERED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
TOMBSTONED_AT = datetime(2026, 1, 1, 12, 1, tzinfo=UTC)
LIFETIME = timedelta(minutes=10)
GRACE = timedelta(minutes=5)


def principal(*, owner: UUID = OWNER, tenant: UUID = TENANT) -> Principal:
    return Principal(
        owner_id=owner,
        tenant_id=tenant,
        instance_id=INSTANCE,
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def lineage(*, owner: UUID = OWNER, **overrides: object) -> Lineage:
    values: dict[str, object] = {
        "owner_id": owner,
        "source_kind": SourceKind.LOCAL,
        "source_ref": "artifact-source",
        "source_version": "v1",
        "classification": Classification.USER_PRIVATE,
        "provider_policy_version": 1,
        "purposes": ("artifact.store",),
        "destinations": ("local",),
        "content_digest": None,
        "deletion_dependency_ids": (),
    }
    values.update(overrides)
    return Lineage.model_validate(values)


def receipt(payload: bytes = SAMPLE) -> ArtifactByteReceipt:
    digest = hashlib.sha256(payload).hexdigest()
    return ArtifactByteReceipt(
        digest=digest,
        size_bytes=len(payload),
        content_ref=normalize_content_ref(digest),
        deduplicated=False,
        file_fsynced=True,
        directory_fsynced=True,
    )


def connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    ensure_artifact_metadata_schema(connection)
    ensure_artifact_lease_schema(connection)
    return connection


def register(
    database: sqlite3.Connection,
    *,
    owner: UUID = OWNER,
    tenant: UUID = TENANT,
    artifact_id: UUID = ARTIFACT_A,
    payload: bytes = SAMPLE,
    dependencies: tuple[str, ...] = (),
    registered_at: datetime = REGISTERED_AT,
) -> str:
    byte_receipt = receipt(payload)
    register_artifact_metadata(
        database,
        principal=principal(owner=owner, tenant=tenant),
        request=ArtifactRegistrationRequest(
            artifact_id=artifact_id,
            receipt=byte_receipt,
            lineage=lineage(owner=owner, deletion_dependency_ids=dependencies),
            registered_at=registered_at,
        ),
    )
    return byte_receipt.digest


def lease_request(
    *,
    artifact_id: UUID = ARTIFACT_A,
    expected_version: int = 1,
    issued_at: datetime = REGISTERED_AT,
    lifetime: timedelta = LIFETIME,
) -> ArtifactLeaseRequest:
    return ArtifactLeaseRequest(
        artifact_id=artifact_id,
        expected_version=expected_version,
        lifetime=lifetime,
        issued_at=issued_at,
    )


def acquire(
    database: sqlite3.Connection,
    *,
    owner: UUID = OWNER,
    tenant: UUID = TENANT,
    artifact_id: UUID = ARTIFACT_A,
    issued_at: datetime = REGISTERED_AT,
    lifetime: timedelta = LIFETIME,
) -> ArtifactLease:
    return acquire_artifact_lease(
        database,
        principal=principal(owner=owner, tenant=tenant),
        request=lease_request(
            artifact_id=artifact_id,
            issued_at=issued_at,
            lifetime=lifetime,
        ),
    )


def tombstone(
    database: sqlite3.Connection,
    *,
    owner: UUID = OWNER,
    tenant: UUID = TENANT,
    artifact_id: UUID = ARTIFACT_A,
    expected_version: int = 1,
    at: datetime = TOMBSTONED_AT,
) -> None:
    tombstone_artifact_metadata(
        database,
        principal=principal(owner=owner, tenant=tenant),
        request=ArtifactTombstoneRequest(
            artifact_id=artifact_id,
            expected_version=expected_version,
            reason=ArtifactTombstoneReason.USER_DELETED,
            tombstoned_at=at,
        ),
    )


def evaluate(
    database: sqlite3.Connection,
    *,
    digest: str = SAMPLE_DIGEST,
    now: datetime,
    grace: timedelta = GRACE,
) -> ArtifactCleanupEligibility:
    return evaluate_artifact_cleanup_eligibility(
        database,
        digest=digest,
        orphan_grace=grace,
        now=now,
    )


def lease_count(database: sqlite3.Connection) -> int:
    row = database.execute("SELECT COUNT(*) FROM artifact_leases").fetchone()
    assert row is not None
    return int(str(row[0]))


@pytest.fixture
def database(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = connect(tmp_path / "artifact.db")
    try:
        yield connection
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Acquisition, lookup and release.
# ---------------------------------------------------------------------------


def test_lease_acquisition_and_release_roundtrip(database: sqlite3.Connection) -> None:
    _ = register(database)
    lease = acquire(database)

    assert lease.digest == SAMPLE_DIGEST
    assert lease.artifact_version == 1
    assert lease.owner_id == OWNER
    assert lease.tenant_id == TENANT
    assert lease.artifact_id == ARTIFACT_A
    assert lease.state is ArtifactLeaseState.LIVE
    assert lease.released_at is None
    assert lease.issued_at == REGISTERED_AT
    assert lease.expires_at == REGISTERED_AT + LIFETIME
    assert lease.is_live(REGISTERED_AT)
    assert not lease.is_live(lease.expires_at)
    assert "path" not in {field.name for field in dataclasses.fields(lease)}

    stored = get_artifact_lease(database, principal=principal(), lease_id=lease.lease_id)
    assert stored == lease

    released_at = REGISTERED_AT + timedelta(minutes=1)
    released = release_artifact_lease(
        database,
        principal=principal(),
        lease_id=lease.lease_id,
        released_at=released_at,
    )
    assert released.state is ArtifactLeaseState.RELEASED
    assert released.released_at == released_at
    assert not released.is_live(released_at)

    again = release_artifact_lease(
        database,
        principal=principal(),
        lease_id=lease.lease_id,
        released_at=released_at + timedelta(minutes=1),
    )
    assert again.state is ArtifactLeaseState.RELEASED
    assert again.released_at == released_at


def test_lease_acquisition_requires_an_exact_active_scope(
    database: sqlite3.Connection,
) -> None:
    _ = register(database)

    with pytest.raises(ArtifactMetadataNotFound) as caught:
        acquire(database, artifact_id=uuid4())
    assert caught.value.code == "record_not_found"

    with pytest.raises(ArtifactMetadataNotFound):
        acquire(database, owner=OTHER_OWNER)
    with pytest.raises(ArtifactMetadataNotFound):
        acquire(database, tenant=OTHER_TENANT)
    with pytest.raises(ArtifactLeaseConflict):
        acquire_artifact_lease(
            database,
            principal=principal(),
            request=lease_request(expected_version=2),
        )
    assert lease_count(database) == 0

    tombstone(database)
    with pytest.raises(ArtifactMetadataNotFound):
        acquire(database)


def test_lease_release_is_owner_and_tenant_scoped(database: sqlite3.Connection) -> None:
    _ = register(database)
    lease = acquire(database)
    released_at = REGISTERED_AT + timedelta(minutes=1)

    with pytest.raises(ArtifactLeaseNotFound):
        get_artifact_lease(
            database, principal=principal(owner=OTHER_OWNER), lease_id=lease.lease_id
        )
    with pytest.raises(ArtifactLeaseNotFound):
        get_artifact_lease(
            database, principal=principal(tenant=OTHER_TENANT), lease_id=lease.lease_id
        )
    with pytest.raises(ArtifactLeaseNotFound):
        release_artifact_lease(
            database,
            principal=principal(owner=OTHER_OWNER),
            lease_id=lease.lease_id,
            released_at=released_at,
        )
    with pytest.raises(ArtifactLeaseConflict):
        release_artifact_lease(
            database,
            principal=principal(),
            lease_id=lease.lease_id,
            released_at=REGISTERED_AT - timedelta(minutes=1),
        )
    assert get_artifact_lease(database, principal=principal(), lease_id=lease.lease_id).state is (
        ArtifactLeaseState.LIVE
    )


def test_lease_inputs_are_bounded_and_typed(database: sqlite3.Connection) -> None:
    _ = register(database)
    for lifetime in (
        timedelta(0),
        timedelta(seconds=-1),
        MAX_ARTIFACT_LEASE_LIFETIME + timedelta(seconds=1),
    ):
        with pytest.raises(ValueError):
            lease_request(lifetime=lifetime)
    with pytest.raises(ValueError):
        lease_request(issued_at=datetime(2026, 1, 1, 12, 0))
    with pytest.raises(ValueError):
        lease_request(issued_at=datetime(2026, 1, 1, 12, 0, tzinfo=timezone(timedelta(hours=2))))
    for version in (0, -1, True, "1"):
        with pytest.raises(ValueError):
            lease_request(expected_version=version)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        lease_request(artifact_id="artifact")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        release_artifact_lease(
            database,
            principal=principal(),
            lease_id=uuid4(),
            released_at=datetime(2026, 1, 1, 12, 0),
        )
    with pytest.raises(TypeError):
        acquire_artifact_lease(
            database,
            principal=object(),  # type: ignore[arg-type]
            request=lease_request(),
        )
    with pytest.raises(TypeError):
        acquire_artifact_lease(
            database,
            principal=principal(),
            request=object(),  # type: ignore[arg-type]
        )
    assert lease_count(database) == 0


# ---------------------------------------------------------------------------
# Tombstone interaction and expiry.
# ---------------------------------------------------------------------------


def test_tombstone_blocks_new_leases_but_an_existing_lease_protects_cleanup(
    database: sqlite3.Connection,
) -> None:
    _ = register(database)
    lease = acquire(database)
    tombstone(database)

    with pytest.raises(ArtifactMetadataNotFound):
        acquire(database)

    before_release = evaluate(database, now=TOMBSTONED_AT + GRACE)
    assert not before_release.eligible
    assert before_release.blockers == (ArtifactCleanupBlock.LIVE_LEASE,)

    release_artifact_lease(
        database,
        principal=principal(),
        lease_id=lease.lease_id,
        released_at=TOMBSTONED_AT + timedelta(minutes=2),
    )
    after_release = evaluate(database, now=TOMBSTONED_AT + GRACE)
    assert after_release.eligible
    assert after_release.blockers == ()


def test_expiry_stops_protection_without_a_release(database: sqlite3.Connection) -> None:
    _ = register(database)
    lease = acquire(database)
    tombstone(database)

    just_before = evaluate(database, now=lease.expires_at - timedelta(seconds=1))
    assert just_before.blockers == (ArtifactCleanupBlock.LIVE_LEASE,)

    at_expiry = evaluate(database, now=lease.expires_at)
    assert at_expiry.eligible
    assert at_expiry.blockers == ()

    stored = get_artifact_lease(database, principal=principal(), lease_id=lease.lease_id)
    assert stored.state is ArtifactLeaseState.LIVE


def test_tombstone_and_lease_race_resolves_in_either_order(
    database: sqlite3.Connection,
) -> None:
    _ = register(database)
    _ = acquire(database)
    tombstone(database)
    blocked = evaluate(database, now=TOMBSTONED_AT + GRACE)
    assert blocked.blockers == (ArtifactCleanupBlock.LIVE_LEASE,)

    _ = register(database, artifact_id=ARTIFACT_B)
    tombstone(database, artifact_id=ARTIFACT_B, at=TOMBSTONED_AT)
    with pytest.raises(ArtifactMetadataNotFound):
        acquire(database, artifact_id=ARTIFACT_B)


# ---------------------------------------------------------------------------
# Store-wide eligibility.
# ---------------------------------------------------------------------------


def test_active_reference_for_the_same_digest_across_owners_blocks(
    database: sqlite3.Connection,
) -> None:
    _ = register(database)
    _ = register(database, owner=OTHER_OWNER, tenant=OTHER_TENANT, artifact_id=ARTIFACT_B)
    tombstone(database)

    shared = evaluate(database, now=TOMBSTONED_AT + GRACE)
    assert not shared.eligible
    assert shared.blockers == (ArtifactCleanupBlock.ACTIVE_REFERENCE,)

    tombstone(database, owner=OTHER_OWNER, tenant=OTHER_TENANT, artifact_id=ARTIFACT_B)
    ended = evaluate(database, now=TOMBSTONED_AT + GRACE)
    assert ended.eligible


def test_live_lease_by_another_owner_blocks_until_released(
    database: sqlite3.Connection,
) -> None:
    _ = register(database)
    _ = register(database, owner=OTHER_OWNER, tenant=OTHER_TENANT, artifact_id=ARTIFACT_B)
    other_lease = acquire(
        database,
        owner=OTHER_OWNER,
        tenant=OTHER_TENANT,
        artifact_id=ARTIFACT_B,
    )
    tombstone(database)
    tombstone(database, owner=OTHER_OWNER, tenant=OTHER_TENANT, artifact_id=ARTIFACT_B)

    blocked = evaluate(database, now=TOMBSTONED_AT + GRACE)
    assert blocked.blockers == (ArtifactCleanupBlock.LIVE_LEASE,)

    release_artifact_lease(
        database,
        principal=principal(owner=OTHER_OWNER, tenant=OTHER_TENANT),
        lease_id=other_lease.lease_id,
        released_at=TOMBSTONED_AT + timedelta(minutes=2),
    )
    assert evaluate(database, now=TOMBSTONED_AT + GRACE).eligible


def test_every_tombstone_must_respect_the_orphan_grace(
    database: sqlite3.Connection,
) -> None:
    _ = register(database)
    _ = register(database, owner=OTHER_OWNER, tenant=OTHER_TENANT, artifact_id=ARTIFACT_B)
    tombstone(database, at=TOMBSTONED_AT)
    later = TOMBSTONED_AT + timedelta(minutes=4)
    tombstone(
        database,
        owner=OTHER_OWNER,
        tenant=OTHER_TENANT,
        artifact_id=ARTIFACT_B,
        at=later,
    )

    young = evaluate(database, now=later + timedelta(minutes=1))
    assert young.blockers == (ArtifactCleanupBlock.GRACE_NOT_ELAPSED,)

    mature = evaluate(database, now=later + GRACE)
    assert mature.eligible


def test_future_tombstone_time_cannot_prove_grace(database: sqlite3.Connection) -> None:
    _ = register(database)
    tombstone(database, at=datetime(2026, 1, 1, 12, 20, tzinfo=UTC))
    result = evaluate(database, now=datetime(2026, 1, 1, 12, 10, tzinfo=UTC))
    assert result.blockers == (ArtifactCleanupBlock.GRACE_NOT_ELAPSED,)


def test_absent_reference_is_never_eligible(database: sqlite3.Connection) -> None:
    absent = hashlib.sha256(b"never registered").hexdigest()
    result = evaluate(database, digest=absent, now=TOMBSTONED_AT + GRACE)
    assert not result.eligible
    assert result.blockers == (ArtifactCleanupBlock.NO_REFERENCE,)


def test_declared_dependencies_block_until_proven(database: sqlite3.Connection) -> None:
    _ = register(database, dependencies=("account.dep", "run.dep"))
    tombstone(database)
    result = evaluate(database, now=TOMBSTONED_AT + GRACE)
    assert not result.eligible
    assert result.blockers == (ArtifactCleanupBlock.DEPENDENCY_UNPROVEN,)


def test_multiple_blockers_are_reported_together(database: sqlite3.Connection) -> None:
    _ = register(database, dependencies=("account.dep",))
    _ = register(database, owner=OTHER_OWNER, tenant=OTHER_TENANT, artifact_id=ARTIFACT_B)
    acquire(database, owner=OTHER_OWNER, tenant=OTHER_TENANT, artifact_id=ARTIFACT_B)
    tombstone(database)
    result = evaluate(database, now=TOMBSTONED_AT + GRACE)
    assert result.blockers == (
        ArtifactCleanupBlock.ACTIVE_REFERENCE,
        ArtifactCleanupBlock.LIVE_LEASE,
        ArtifactCleanupBlock.DEPENDENCY_UNPROVEN,
    )


def test_eligibility_discloses_no_foreign_references_or_counts(
    database: sqlite3.Connection,
) -> None:
    _ = register(database)
    _ = register(database, owner=OTHER_OWNER, tenant=OTHER_TENANT, artifact_id=ARTIFACT_B)
    tombstone(database)

    result = evaluate(database, now=TOMBSTONED_AT + GRACE)
    field_names = {field.name for field in dataclasses.fields(result)}
    assert field_names == {"digest", "observed_at", "blockers", "evidence_digest"}
    rendered = repr(result)
    assert str(OTHER_OWNER) not in rendered
    assert str(OTHER_TENANT) not in rendered
    assert str(ARTIFACT_B) not in rendered
    assert "count" not in rendered


def test_a_stale_proof_is_not_authorization(database: sqlite3.Connection) -> None:
    _ = register(database)
    tombstone(database)
    first = evaluate(database, now=TOMBSTONED_AT + GRACE)
    assert first.eligible

    _ = register(
        database,
        owner=OTHER_OWNER,
        tenant=OTHER_TENANT,
        artifact_id=ARTIFACT_B,
    )
    second = evaluate(database, now=TOMBSTONED_AT + GRACE)
    assert not second.eligible
    assert second.blockers == (ArtifactCleanupBlock.ACTIVE_REFERENCE,)
    assert first.evidence_digest != second.evidence_digest


def test_eligibility_inputs_are_bounded_and_typed(database: sqlite3.Connection) -> None:
    for digest in ("A" * 64, "short", 42):
        with pytest.raises(ValueError):
            evaluate(database, digest=digest, now=TOMBSTONED_AT)  # type: ignore[arg-type]
    for grace in (timedelta(0), timedelta(seconds=-1), MAX_ORPHAN_GRACE + timedelta(seconds=1)):
        with pytest.raises(ValueError):
            evaluate(database, now=TOMBSTONED_AT, grace=grace)
    with pytest.raises(ValueError):
        evaluate(database, now=datetime(2026, 1, 1, 12, 0))
    with pytest.raises(ValueError):
        evaluate(
            database,
            now=datetime(2026, 1, 1, 12, 0, tzinfo=timezone(timedelta(hours=2))),
        )


# ---------------------------------------------------------------------------
# Transactions, schema and tamper detection.
# ---------------------------------------------------------------------------


def test_schema_setup_is_idempotent_and_requires_an_idle_connection(
    database: sqlite3.Connection,
) -> None:
    ensure_artifact_lease_schema(database)
    ensure_artifact_lease_schema(database)
    database.execute("BEGIN")
    try:
        with pytest.raises(ArtifactLeaseInitializationError):
            ensure_artifact_lease_schema(database)
        with pytest.raises(ArtifactLeaseError):
            evaluate(database, now=TOMBSTONED_AT)
    finally:
        database.execute("ROLLBACK")


def test_every_operation_requires_an_idle_connection(database: sqlite3.Connection) -> None:
    _ = register(database)
    database.execute("BEGIN")
    try:
        with pytest.raises(ArtifactLeaseError):
            acquire(database)
        with pytest.raises(ArtifactLeaseError):
            release_artifact_lease(
                database,
                principal=principal(),
                lease_id=uuid4(),
                released_at=TOMBSTONED_AT,
            )
    finally:
        database.execute("ROLLBACK")
    assert lease_count(database) == 0


def test_tampered_lease_evidence_is_never_a_verdict(database: sqlite3.Connection) -> None:
    _ = register(database)
    lease = acquire(database)
    tombstone(database)
    database.execute(
        "UPDATE artifact_leases SET expires_at = ? WHERE lease_id = ?",
        ("not-a-timestamp", str(lease.lease_id)),
    )

    with pytest.raises(ArtifactLeaseIntegrityError):
        get_artifact_lease(database, principal=principal(), lease_id=lease.lease_id)
    with pytest.raises(ArtifactLeaseIntegrityError):
        evaluate(database, now=TOMBSTONED_AT + GRACE)


def test_lease_expiry_before_issue_is_tamper_evidence(database: sqlite3.Connection) -> None:
    _ = register(database)
    lease = acquire(database)
    tombstone(database)
    database.execute(
        "UPDATE artifact_leases SET expires_at = issued_at WHERE lease_id = ?",
        (str(lease.lease_id),),
    )
    with pytest.raises(ArtifactLeaseIntegrityError):
        evaluate(database, now=TOMBSTONED_AT + GRACE)


def test_tampered_reference_evidence_is_never_a_verdict(database: sqlite3.Connection) -> None:
    _ = register(database)
    tombstone(database)
    database.execute(
        "UPDATE artifact_metadata SET deletion_dependency_ids = ?",
        ("[1]",),
    )
    with pytest.raises(ArtifactLeaseIntegrityError):
        evaluate(database, now=TOMBSTONED_AT + GRACE)
