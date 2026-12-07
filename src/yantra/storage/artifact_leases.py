"""Bounded artifact read leases and privileged cleanup eligibility (§12.1, §12.8).

Scope
-----
This module implements the lease half of the artifact transaction protocol:

* acquisition takes an exact, owner- and tenant-scoped match against one active
  metadata row: the row must exist, belong to the authenticated principal, be
  active and carry the caller's ``expected_version``. The content digest and
  version are copied from that row, so a caller cannot lease a content address
  it did not resolve through committed metadata;
* a lease is bounded: the caller supplies a trusted ``issued_at`` and a
  positive lifetime no larger than :data:`MAX_ARTIFACT_LEASE_LIFETIME`;
  ``expires_at`` is derived here, never supplied by the caller. ``released_at``
  is a trusted clock value and may not precede the issue;
* release is compare-and-set and idempotent by lease id: a live lease flips to
  ``released`` once, and a later release of the same lease returns the same
  recorded evidence instead of extending it;
* a tombstone stops new leases immediately (the metadata row is no longer
  active), while a lease issued before the tombstone keeps protecting the
  content digest for cleanup purposes until it is released or expires. A lease
  never keeps *read* access alive: tombstoning revokes reads regardless of any
  lease, and this module has no read path;
* :func:`evaluate_artifact_cleanup_eligibility` is the privileged, store-wide
  calculation for old content. It runs in one ``BEGIN IMMEDIATE`` transaction,
  compares every reference and lease for one digest across all owners and
  tenants, and returns a bounded verdict plus a digest of the exact evidence it
  observed. It never unlinks, moves or truncates bytes, never returns another
  owner's identifiers or counts, and never treats an unreadable or partial
  observation as eligible.

Deduplicated content is the reason eligibility is store-wide: several owners
may register the same content address under different artifact ids, and a
tombstone for one owner's reference says nothing about the others. Removal is
only provable when *no* active reference and *no* live lease exists for the
digest anywhere in the store and every tombstone has respected the orphan
grace period.

Trust boundary
--------------
* The authenticated ``Principal`` is supplied by the host and is the only
  source of owner and tenant. Acquisition, release and lookup are filtered by
  both; a foreign lease is indistinguishable from a missing one.
* The content digest and version come from committed metadata, never from the
  request. The request carries only an artifact id, an expected version, a
  bounded lifetime and a trusted issue time.
* Timestamps must be timezone-aware UTC. Eligibility requires an explicit,
  bounded ``orphan_grace`` and an explicit trusted ``now``; there is no
  default grace and no ambient clock.
* Eligibility results contain only the digest, the observation time, the
  bounded blocker vocabulary and one evidence digest. Reference and lease rows
  from other principals are hashed into that evidence digest, not disclosed.

What this module deliberately does not claim
--------------------------------------------
* It does not unlink, move or truncate artifact bytes. "Eligible" is evidence
  for a later purge step, not an action.
* It does not authorize a stale proof. A verdict is bound to the instant and
  the evidence digest recorded with it; a purge must re-run eligibility under
  the same trusted authority and the same grace, and must refuse when the
  evidence digest changed. This module cannot hold a filesystem lock, so the
  store-level exclusion during the final recheck and unlink belongs to the
  purge unit.
* It does not alter the shared SQLite adapter, its migration ledger or the
  metadata table. Schema setup here is idempotent and additive; wiring it into
  the adapter's migration sequence remains upstream work.
* It does not evaluate lineage, classification or disclosure policy, and it
  does not decide retention. Declared deletion dependencies are treated as
  unproven until a trusted proof seam supplies evidence, so a dependent
  artifact never becomes eligible through this unit.
* It is blocking. Call it from a worker thread with an idle connection.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final, cast
from uuid import UUID, uuid4

from pydantic import JsonValue

from yantra.core.errors import RecordNotFoundError, StorageConflictError, StorageError
from yantra.core.identity import Principal
from yantra.core.lineage import MAX_DEPENDENCIES
from yantra.core.serialization import canonical_json_digest
from yantra.storage.artifact_metadata import (
    ArtifactMetadataState,
    get_artifact_metadata,
)

MAX_ARTIFACT_LEASE_LIFETIME: Final = timedelta(minutes=15)
MAX_ORPHAN_GRACE: Final = timedelta(days=30)
CLEANUP_EVIDENCE_SCHEMA_VERSION: Final = "artifact.cleanup/1"
_SHA256_HEX: Final = re.compile(r"[0-9a-f]{64}")

_LEASE_COLUMNS: Final = (
    "lease_id, owner_id, tenant_id, artifact_id, artifact_version, digest,"
    " issued_at, expires_at, state, released_at"
)

_REFERENCE_COLUMNS: Final = (
    "owner_id, tenant_id, artifact_id, state, version, tombstoned_at, deletion_dependency_ids"
)

_LEASE_SCHEMA: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS artifact_leases (
        lease_id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        artifact_id TEXT NOT NULL,
        artifact_version INTEGER NOT NULL CHECK (artifact_version >= 1),
        digest TEXT NOT NULL,
        issued_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('live', 'released')),
        released_at TEXT,
        CHECK (
            (state = 'live' AND released_at IS NULL)
            OR (state = 'released' AND released_at IS NOT NULL)
        )
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS artifact_leases_content
        ON artifact_leases (digest, state)
    """,
    """
    CREATE INDEX IF NOT EXISTS artifact_leases_scope
        ON artifact_leases (owner_id, artifact_id)
    """,
)


# ---------------------------------------------------------------------------
# Errors.
# ---------------------------------------------------------------------------


class ArtifactLeaseError(StorageError):
    """Base class for artifact lease and cleanup-eligibility failures."""

    code = "artifact_lease_error"


class ArtifactLeaseInitializationError(ArtifactLeaseError):
    """Lease schema setup failed or the connection is already in a transaction."""

    code = "artifact_lease_initialization_error"


class ArtifactLeaseNotFound(RecordNotFoundError, ArtifactLeaseError):
    """The lease, or its artifact, is absent, foreign, tombstoned or expired-out."""

    code = "record_not_found"


class ArtifactLeaseConflict(StorageConflictError, ArtifactLeaseError):
    """Committed state conflicts with the request; nothing was changed."""

    code = "artifact_lease_conflict"


class ArtifactLeaseIntegrityError(ArtifactLeaseError):
    """Stored lease or cleanup evidence is not decodable; never treated as a verdict."""

    code = "artifact_lease_integrity"


# ---------------------------------------------------------------------------
# Value types.
# ---------------------------------------------------------------------------


class ArtifactLeaseState(StrEnum):
    """Lifecycle of one read lease."""

    LIVE = "live"
    RELEASED = "released"


class ArtifactCleanupBlock(StrEnum):
    """Bounded reasons that old content may not be removed yet."""

    NO_REFERENCE = "no_reference"
    ACTIVE_REFERENCE = "active_reference"
    LIVE_LEASE = "live_lease"
    GRACE_NOT_ELAPSED = "grace_not_elapsed"
    DEPENDENCY_UNPROVEN = "dependency_unproven"


@dataclass(frozen=True, slots=True)
class ArtifactLeaseRequest:
    """One bounded lease request against an exact active metadata version.

    ``lifetime`` is bounded and positive; ``issued_at`` is the trusted host
    clock. ``expires_at`` is derived by the acquisition path so a caller cannot
    extend the lease after the fact.
    """

    artifact_id: UUID
    expected_version: int
    lifetime: timedelta
    issued_at: datetime

    def __post_init__(self) -> None:
        _require_artifact_id(self.artifact_id)
        _require_version(self.expected_version)
        _require_lifetime(self.lifetime)
        _require_utc("issued_at", self.issued_at)
        _lease_expiry(self.issued_at, self.lifetime)


@dataclass(frozen=True, slots=True)
class ArtifactLease:
    """Committed lease evidence; carries no filesystem path and no authority by itself."""

    lease_id: UUID
    owner_id: UUID
    tenant_id: UUID
    artifact_id: UUID
    artifact_version: int
    digest: str
    issued_at: datetime
    expires_at: datetime
    state: ArtifactLeaseState
    released_at: datetime | None

    def is_live(self, now: datetime) -> bool:
        """Return whether this lease still protects its digest at ``now``."""
        return self.state is ArtifactLeaseState.LIVE and now < self.expires_at


@dataclass(frozen=True, slots=True)
class ArtifactCleanupEligibility:
    """One bounded verdict over the complete store-wide evidence for a digest.

    ``blockers`` is empty exactly when the digest is eligible. ``evidence_digest``
    binds the verdict to the exact observations made at ``observed_at``; a purge
    must recompute it under the same authority before removing anything.
    """

    digest: str
    observed_at: datetime
    blockers: tuple[ArtifactCleanupBlock, ...]
    evidence_digest: str

    @property
    def eligible(self) -> bool:
        return not self.blockers


@dataclass(frozen=True, slots=True)
class _CleanupReference:
    """One metadata reference observed during eligibility; never returned to callers."""

    owner_id: UUID
    tenant_id: UUID
    artifact_id: UUID
    state: ArtifactMetadataState
    version: int
    tombstoned_at: datetime | None
    dependencies: tuple[str, ...]


# ---------------------------------------------------------------------------
# Validation.
# ---------------------------------------------------------------------------


def _require_artifact_id(value: object) -> UUID:
    if not isinstance(value, UUID):
        raise ValueError("artifact_id must be a UUID")
    return value


def _require_lease_id(value: object) -> UUID:
    if not isinstance(value, UUID):
        raise ValueError("lease_id must be a UUID")
    return value


def _require_version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 2**63 - 1:
        raise ValueError("expected_version must be a positive SQLite integer")
    return value


def _require_lifetime(value: object) -> timedelta:
    if (
        not isinstance(value, timedelta)
        or value <= timedelta(0)
        or value > MAX_ARTIFACT_LEASE_LIFETIME
    ):
        raise ValueError(
            "lifetime must be positive and at most"
            f" {MAX_ARTIFACT_LEASE_LIFETIME.total_seconds():g} seconds"
        )
    return value


def _require_grace(value: object) -> timedelta:
    if not isinstance(value, timedelta) or value <= timedelta(0) or value > MAX_ORPHAN_GRACE:
        raise ValueError(
            "orphan_grace must be positive and at most"
            f" {MAX_ORPHAN_GRACE.total_seconds():g} seconds"
        )
    return value


def _require_digest(value: object) -> str:
    if not isinstance(value, str) or _SHA256_HEX.fullmatch(value) is None:
        raise ValueError("digest must be 64 lowercase hexadecimal characters")
    return value


def _require_utc(name: str, value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError(f"{name} must be timezone-aware UTC")
    return value


def _require_principal(value: object) -> Principal:
    if not isinstance(value, Principal):
        raise TypeError("principal must be the authenticated Principal")
    return value


def _require_request(value: object) -> ArtifactLeaseRequest:
    if not isinstance(value, ArtifactLeaseRequest):
        raise TypeError("request must be an ArtifactLeaseRequest")
    return value


def _lease_expiry(issued_at: datetime, lifetime: timedelta) -> datetime:
    try:
        return issued_at + lifetime
    except OverflowError:
        raise ValueError("lease expiry is outside the supported range") from None


# ---------------------------------------------------------------------------
# Public surface.
# ---------------------------------------------------------------------------


def ensure_artifact_lease_schema(connection: sqlite3.Connection) -> None:
    """Create the lease table and indexes; idempotent.

    Requires an idle connection. Connection PRAGMAs, journal mode and the main
    migration ledger remain owned by the storage adapter.
    """
    if connection.in_transaction:
        raise ArtifactLeaseInitializationError(
            "artifact lease schema setup requires an idle connection"
        )
    try:
        for statement in _LEASE_SCHEMA:
            connection.execute(statement)
    except sqlite3.Error:
        raise ArtifactLeaseInitializationError("artifact lease schema setup failed") from None


def acquire_artifact_lease(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    request: ArtifactLeaseRequest,
) -> ArtifactLease:
    """Commit one bounded lease against an exact, active, scoped metadata row.

    The row must be active for the authenticated owner and tenant and carry the
    requested ``expected_version``; otherwise the metadata not-found/integrity
    family or ``ArtifactLeaseConflict`` is raised and no lease is written. The
    digest and version are copied from the row, never from the request.
    Blocking; call via a worker thread.
    """
    authenticated = _require_principal(principal)
    resolved = _require_request(request)
    lease_id = uuid4()
    expires_at = _lease_expiry(resolved.issued_at, resolved.lifetime)
    try:
        with _immediate_transaction(connection, "acquiring artifact lease"):
            record = get_artifact_metadata(
                connection,
                principal=authenticated,
                artifact_id=resolved.artifact_id,
            )
            if record.version != resolved.expected_version:
                raise ArtifactLeaseConflict(
                    "artifact metadata version changed before the lease was acquired"
                )
            connection.execute(
                "INSERT INTO artifact_leases (lease_id, owner_id, tenant_id, artifact_id,"
                " artifact_version, digest, issued_at, expires_at, state)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'live')",
                (
                    str(lease_id),
                    str(authenticated.owner_id),
                    str(authenticated.tenant_id),
                    str(resolved.artifact_id),
                    record.version,
                    record.digest,
                    _utc_text(resolved.issued_at),
                    _utc_text(expires_at),
                ),
            )
            return ArtifactLease(
                lease_id=lease_id,
                owner_id=authenticated.owner_id,
                tenant_id=authenticated.tenant_id,
                artifact_id=resolved.artifact_id,
                artifact_version=record.version,
                digest=record.digest,
                issued_at=resolved.issued_at,
                expires_at=expires_at,
                state=ArtifactLeaseState.LIVE,
                released_at=None,
            )
    except sqlite3.IntegrityError:
        raise ArtifactLeaseConflict("artifact lease acquisition conflicted") from None
    except sqlite3.OperationalError:
        raise ArtifactLeaseError("artifact lease write is unavailable") from None
    except sqlite3.Error:
        raise ArtifactLeaseError("artifact lease acquisition failed") from None


def release_artifact_lease(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    lease_id: UUID,
    released_at: datetime,
) -> ArtifactLease:
    """Release one owned lease; idempotent by lease id.

    A foreign or absent lease is indistinguishable from a missing one. A lease
    that is already released returns its recorded evidence unchanged; a release
    time before the issue is refused. Blocking.
    """
    authenticated = _require_principal(principal)
    target = _require_lease_id(lease_id)
    when = _require_utc("released_at", released_at)
    try:
        with _immediate_transaction(connection, "releasing artifact lease"):
            lease = _get_scoped_lease(connection, principal=authenticated, lease_id=target)
            if lease.state is ArtifactLeaseState.RELEASED:
                return lease
            if when < lease.issued_at:
                raise ArtifactLeaseConflict("release time precedes the lease issue")
            updated = connection.execute(
                "UPDATE artifact_leases SET state = 'released', released_at = ?"
                " WHERE owner_id = ? AND tenant_id = ? AND lease_id = ? AND state = 'live'",
                (
                    _utc_text(when),
                    str(authenticated.owner_id),
                    str(authenticated.tenant_id),
                    str(target),
                ),
            )
            if updated.rowcount != 1:
                raise ArtifactLeaseConflict("artifact lease changed before the release")
            return replace(lease, state=ArtifactLeaseState.RELEASED, released_at=when)
    except sqlite3.OperationalError:
        raise ArtifactLeaseError("artifact lease write is unavailable") from None
    except sqlite3.Error:
        raise ArtifactLeaseError("artifact lease release failed") from None


def get_artifact_lease(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    lease_id: UUID,
) -> ArtifactLease:
    """Return one lease scoped to the authenticated owner and tenant.

    A missing lease, another owner's lease and another tenant's lease all raise
    ``ArtifactLeaseNotFound``. Undecodable stored evidence raises
    ``ArtifactLeaseIntegrityError``.
    """
    authenticated = _require_principal(principal)
    target = _require_lease_id(lease_id)
    try:
        return _get_scoped_lease(connection, principal=authenticated, lease_id=target)
    except sqlite3.Error:
        raise ArtifactLeaseError("artifact lease read failed") from None


def evaluate_artifact_cleanup_eligibility(
    connection: sqlite3.Connection,
    *,
    digest: str,
    orphan_grace: timedelta,
    now: datetime,
) -> ArtifactCleanupEligibility:
    """Compute one privileged, store-wide cleanup verdict for a content digest.

    Runs in one ``BEGIN IMMEDIATE`` transaction so no metadata, tombstone or
    lease write can interleave with the observation. The digest is eligible
    only when it has at least one reference, no active reference anywhere, no
    live lease anywhere, every tombstone is at least ``orphan_grace`` old, and
    no reference declares an unproven deletion dependency. Returns a bounded
    verdict plus an evidence digest; never removes bytes and never discloses
    another principal's references or counts.

    A sweep that already holds a stronger writer transaction should call
    :func:`evaluate_artifact_cleanup_eligibility_in_transaction` instead, so
    the same evidence is rechecked inside that exclusive boundary.
    """
    canonical = _require_digest(digest)
    grace = _require_grace(orphan_grace)
    observed_at = _require_utc("now", now)
    try:
        with _immediate_transaction(connection, "evaluating artifact cleanup eligibility"):
            return evaluate_artifact_cleanup_eligibility_in_transaction(
                connection,
                digest=canonical,
                orphan_grace=grace,
                now=observed_at,
            )
    except sqlite3.OperationalError:
        raise ArtifactLeaseError("artifact cleanup eligibility is unavailable") from None
    except sqlite3.Error:
        raise ArtifactLeaseError("artifact cleanup eligibility failed") from None


def evaluate_artifact_cleanup_eligibility_in_transaction(
    connection: sqlite3.Connection,
    *,
    digest: str,
    orphan_grace: timedelta,
    now: datetime,
) -> ArtifactCleanupEligibility:
    """Recompute the cleanup verdict inside a caller-held writer transaction.

    The caller must already hold an exclusive write boundary that prevents a
    compliant publication, tombstone or lease write from committing. This
    function performs no writes and starts no transaction of its own; it is the
    exact same evidence calculation as
    :func:`evaluate_artifact_cleanup_eligibility`. Undecodable stored evidence
    raises :class:`ArtifactLeaseIntegrityError` so cleanup defers rather than
    treating a corrupt row as absent.
    """
    canonical = _require_digest(digest)
    grace = _require_grace(orphan_grace)
    observed_at = _require_utc("now", now)
    try:
        references = _fetch_reference_rows(connection, canonical)
        leases = _fetch_lease_rows(connection, canonical)
        blockers = _blockers(references, leases, now=observed_at, grace=grace)
        return ArtifactCleanupEligibility(
            digest=canonical,
            observed_at=observed_at,
            blockers=blockers,
            evidence_digest=_evidence_digest(
                digest=canonical,
                observed_at=observed_at,
                grace=grace,
                references=references,
                leases=leases,
                blockers=blockers,
            ),
        )
    except sqlite3.Error:
        raise ArtifactLeaseError("artifact cleanup eligibility failed") from None


def artifact_digest_has_live_lease(
    connection: sqlite3.Connection,
    *,
    digest: str,
    now: datetime,
) -> bool:
    """Return whether any owner or tenant holds a live lease for ``digest``.

    Store-wide and privileged: this is a yes/no observation for orphan
    cleanup, so no owner, tenant, lease id or count is exposed. Undecodable
    stored lease evidence raises :class:`ArtifactLeaseIntegrityError`, which a
    sweep must treat as a blocker or defer.
    """
    canonical = _require_digest(digest)
    observed_at = _require_utc("now", now)
    try:
        leases = _fetch_lease_rows(connection, canonical)
    except sqlite3.Error:
        raise ArtifactLeaseError("artifact lease evidence is unavailable") from None
    return any(lease.is_live(observed_at) for lease in leases)


# ---------------------------------------------------------------------------
# Internals.
# ---------------------------------------------------------------------------


def _utc_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("stored artifact lease timestamp is not timezone-aware")
    return parsed.astimezone(UTC)


def _decode_terms(value: object) -> tuple[str, ...]:
    raw = json.loads(str(value))
    if not isinstance(raw, list):
        raise ValueError("stored deletion dependencies are not a list")
    items: list[str] = []
    for item in cast("list[object]", raw):
        if not isinstance(item, str):
            raise ValueError("stored deletion dependency is not text")
        items.append(item)
    if len(items) > MAX_DEPENDENCIES:
        raise ValueError("stored deletion dependencies are outside their bound")
    return tuple(items)


def _fetch_lease_row(
    connection: sqlite3.Connection,
    principal: Principal,
    lease_id: UUID,
) -> tuple[object, ...] | None:
    cursor = connection.execute(
        f"SELECT {_LEASE_COLUMNS} FROM artifact_leases"
        " WHERE owner_id = ? AND tenant_id = ? AND lease_id = ?",
        (str(principal.owner_id), str(principal.tenant_id), str(lease_id)),
    )
    row = cursor.fetchone()
    return None if row is None else tuple(cast("tuple[object, ...]", row))


def _get_scoped_lease(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    lease_id: UUID,
) -> ArtifactLease:
    row = _fetch_lease_row(connection, principal, lease_id)
    if row is None:
        raise ArtifactLeaseNotFound("artifact lease is not available")
    return _decode_lease_row(row)


def _decode_lease_row(row: tuple[object, ...]) -> ArtifactLease:
    (
        lease_id,
        owner_id,
        tenant_id,
        artifact_id,
        artifact_version,
        digest,
        issued_at,
        expires_at,
        state,
        released_at,
    ) = row
    try:
        lease = ArtifactLease(
            lease_id=UUID(str(lease_id)),
            owner_id=UUID(str(owner_id)),
            tenant_id=UUID(str(tenant_id)),
            artifact_id=UUID(str(artifact_id)),
            artifact_version=int(str(artifact_version)),
            digest=str(digest),
            issued_at=_parse_utc(str(issued_at)),
            expires_at=_parse_utc(str(expires_at)),
            state=ArtifactLeaseState(str(state)),
            released_at=None if released_at is None else _parse_utc(str(released_at)),
        )
        if _SHA256_HEX.fullmatch(lease.digest) is None:
            raise ValueError("stored lease digest is not canonical")
        if lease.artifact_version < 1:
            raise ValueError("stored lease version is outside its bound")
        if lease.expires_at <= lease.issued_at:
            raise ValueError("stored lease expiry does not follow its issue")
        if lease.expires_at - lease.issued_at > MAX_ARTIFACT_LEASE_LIFETIME:
            raise ValueError("stored lease lifetime is outside its bound")
        if lease.state is ArtifactLeaseState.LIVE:
            if lease.released_at is not None:
                raise ValueError("live lease carries a release time")
        elif lease.released_at is None or lease.released_at < lease.issued_at:
            raise ValueError("released lease does not carry a valid release time")
    except (ValueError, TypeError):
        raise ArtifactLeaseIntegrityError("stored artifact lease is not decodable") from None
    return lease


def _fetch_reference_rows(
    connection: sqlite3.Connection,
    digest: str,
) -> tuple[_CleanupReference, ...]:
    cursor = connection.execute(
        f"SELECT {_REFERENCE_COLUMNS} FROM artifact_metadata"
        " WHERE digest = ? ORDER BY owner_id, artifact_id",
        (digest,),
    )
    return tuple(
        _decode_reference_row(tuple(cast("tuple[object, ...]", row))) for row in cursor.fetchall()
    )


def _decode_reference_row(row: tuple[object, ...]) -> _CleanupReference:
    owner_id, tenant_id, artifact_id, state, version, tombstoned_at, dependencies = row
    try:
        reference = _CleanupReference(
            owner_id=UUID(str(owner_id)),
            tenant_id=UUID(str(tenant_id)),
            artifact_id=UUID(str(artifact_id)),
            state=ArtifactMetadataState(str(state)),
            version=int(str(version)),
            tombstoned_at=None if tombstoned_at is None else _parse_utc(str(tombstoned_at)),
            dependencies=_decode_terms(dependencies),
        )
        if reference.version < 1:
            raise ValueError("stored reference version is outside its bound")
        if reference.state is ArtifactMetadataState.ACTIVE:
            if reference.tombstoned_at is not None:
                raise ValueError("active reference carries a tombstone time")
        elif reference.tombstoned_at is None:
            raise ValueError("tombstoned reference lacks a tombstone time")
    except (ValueError, TypeError):
        raise ArtifactLeaseIntegrityError(
            "stored artifact cleanup evidence is not decodable"
        ) from None
    return reference


def _fetch_lease_rows(
    connection: sqlite3.Connection,
    digest: str,
) -> tuple[ArtifactLease, ...]:
    cursor = connection.execute(
        f"SELECT {_LEASE_COLUMNS} FROM artifact_leases WHERE digest = ? ORDER BY lease_id",
        (digest,),
    )
    return tuple(
        _decode_lease_row(tuple(cast("tuple[object, ...]", row))) for row in cursor.fetchall()
    )


def _blockers(
    references: tuple[_CleanupReference, ...],
    leases: tuple[ArtifactLease, ...],
    *,
    now: datetime,
    grace: timedelta,
) -> tuple[ArtifactCleanupBlock, ...]:
    found: set[ArtifactCleanupBlock] = set()
    if not references:
        found.add(ArtifactCleanupBlock.NO_REFERENCE)
    for reference in references:
        if reference.state is ArtifactMetadataState.ACTIVE:
            found.add(ArtifactCleanupBlock.ACTIVE_REFERENCE)
        else:
            tombstoned_at = reference.tombstoned_at
            if tombstoned_at is None:
                raise ArtifactLeaseIntegrityError(
                    "stored artifact cleanup evidence is not decodable"
                )
            if now - tombstoned_at < grace:
                found.add(ArtifactCleanupBlock.GRACE_NOT_ELAPSED)
        if reference.dependencies:
            found.add(ArtifactCleanupBlock.DEPENDENCY_UNPROVEN)
    for lease in leases:
        if lease.is_live(now):
            found.add(ArtifactCleanupBlock.LIVE_LEASE)
    return tuple(blocker for blocker in ArtifactCleanupBlock if blocker in found)


def _evidence_digest(
    *,
    digest: str,
    observed_at: datetime,
    grace: timedelta,
    references: tuple[_CleanupReference, ...],
    leases: tuple[ArtifactLease, ...],
    blockers: tuple[ArtifactCleanupBlock, ...],
) -> str:
    """Hash the complete observation so a verdict cannot be assembled partially."""
    document: dict[str, JsonValue] = {
        "digest": digest,
        "observed_at": _utc_text(observed_at),
        "orphan_grace_microseconds": grace // timedelta(microseconds=1),
        "blockers": [blocker.value for blocker in blockers],
        "references": [
            {
                "owner_id": str(reference.owner_id),
                "tenant_id": str(reference.tenant_id),
                "artifact_id": str(reference.artifact_id),
                "version": reference.version,
                "state": reference.state.value,
                "tombstoned_at": (
                    None if reference.tombstoned_at is None else _utc_text(reference.tombstoned_at)
                ),
                "deletion_dependencies": list(reference.dependencies),
            }
            for reference in references
        ],
        "leases": [
            {
                "lease_id": str(lease.lease_id),
                "owner_id": str(lease.owner_id),
                "tenant_id": str(lease.tenant_id),
                "artifact_id": str(lease.artifact_id),
                "artifact_version": lease.artifact_version,
                "issued_at": _utc_text(lease.issued_at),
                "expires_at": _utc_text(lease.expires_at),
                "state": lease.state.value,
                "released_at": (
                    None if lease.released_at is None else _utc_text(lease.released_at)
                ),
            }
            for lease in leases
        ],
    }
    return canonical_json_digest(document, schema_version=CLEANUP_EVIDENCE_SCHEMA_VERSION)


def _rollback_quietly(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass


@contextmanager
def _immediate_transaction(
    connection: sqlite3.Connection, context: str
) -> Generator[None, None, None]:
    """One bounded transaction; any failure rolls back every change."""
    if connection.in_transaction:
        raise ArtifactLeaseError(f"{context} requires an idle connection")
    try:
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        raise ArtifactLeaseConflict("artifact lease write lock is unavailable") from None
    try:
        yield
    except BaseException:
        _rollback_quietly(connection)
        raise
    else:
        try:
            connection.execute("COMMIT")
        except BaseException:
            _rollback_quietly(connection)
            raise


__all__ = [
    "ArtifactCleanupBlock",
    "ArtifactCleanupEligibility",
    "ArtifactLease",
    "ArtifactLeaseConflict",
    "ArtifactLeaseError",
    "ArtifactLeaseInitializationError",
    "ArtifactLeaseIntegrityError",
    "ArtifactLeaseNotFound",
    "ArtifactLeaseRequest",
    "ArtifactLeaseState",
    "CLEANUP_EVIDENCE_SCHEMA_VERSION",
    "MAX_ARTIFACT_LEASE_LIFETIME",
    "MAX_ORPHAN_GRACE",
    "acquire_artifact_lease",
    "ensure_artifact_lease_schema",
    "artifact_digest_has_live_lease",
    "evaluate_artifact_cleanup_eligibility",
    "evaluate_artifact_cleanup_eligibility_in_transaction",
    "get_artifact_lease",
    "release_artifact_lease",
]
