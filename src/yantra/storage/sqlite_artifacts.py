"""Principal-bound artifact publication, metadata and read leases on the main writer.

Scope
-----
This module wires the reviewed artifact primitives
(:mod:`yantra.storage.artifact_bytes`, :mod:`yantra.storage.artifact_metadata`
and :mod:`yantra.storage.artifact_leases`) to the real single-writer SQLite
adapter:

* migration 4 adds the artifact metadata and read-lease tables to the adapter's
  checksummed ledger. The statements below are frozen; migrations 1-3 keep their
  committed checksums and are never rewritten;
* ``publish`` performs the approved artifact transaction protocol in one
  ordinary writer command: the payload bound is admitted together with the
  configured ordinary DB/WAL growth, the payload is hashed and staged, flushed
  and published by :class:`~yantra.storage.artifact_bytes.ArtifactByteStager`
  (which re-verifies existing bytes before treating them as a duplicate) on the
  writer thread, and only afterwards does the metadata transaction commit the
  owner/tenant-scoped row with the producer's immutable lineage. Filesystem
  staging runs before that transaction begins, so no SQL transaction is open
  around it and nothing is visible through metadata before the commit;
* tombstoning, lease acquisition and lease release are ordinary writer commands
  as well, so they serialise with every other write in this store and can never
  interleave with a publication commit;
* reads of committed metadata and leases use the bounded reader pool only.

Trust boundary
--------------
* The authenticated ``Principal`` is supplied by the host and is the only
  source of owner and tenant. No operation accepts an owner, tenant, path,
  connection, SQL string or callback.
* The trusted clock is bound once by the host at ``SQLiteStorage.open`` and is
  sampled *inside* each writer command, on the writer thread, immediately
  before the metadata or lease transaction starts. A caller cannot supply or
  age a registration, issue, release or tombstone time.
* The artifact root is host-provisioned and absolute. It is opened once as a
  private, same-volume, no-follow directory tree. No path is ever accepted per
  operation and no path, directory identity or content reference is returned
  through the public surface.
* Publication returns typed evidence only (artifact id, digest, size, version,
  registration time, evidence digest and replay/dedup flags). A typed receipt
  is not proof of bytes by itself, so this module always composes it with the
  actual staged publish.
* Exact replay reuses the originally committed canonical evidence: when an
  active row already exists, its stored registration time is used again instead
  of a fresh one, so re-publishing the same bytes and lineage is idempotent
  rather than a conflict. Different lineage, size or digest is a conflict.

What this module deliberately does not claim
--------------------------------------------
* It never unlinks, moves, truncates, sweeps or backs up bytes. A publication
  whose metadata commit fails leaves durable orphan bytes, exactly like a crash
  between publish and commit; only a later grace-aware sweep may collect them.
* A tombstone revokes metadata access immediately and is retained as pending
  cleanup evidence, but the physical bytes stay until a later purge proves
  eligibility.
* ``ArtifactByteReader`` and ``read_artifact_bytes`` are composed here only
  when the host binds an authority sampler and a protected reader (or the
  artifact root). A read additionally requires a live lease the writer issued
  for the exact active owner/tenant/version/digest; the lease is re-verified
  after the bytes and never authorizes the read. Hosts that bind neither still
  have metadata and lease reads but fail closed on read.
* Disaster recovery is unchanged: the pre-migration snapshot covers the
  database file only, and this module does not add an artifact manifest.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Protocol, TypeVar, cast
from uuid import UUID

from yantra.core.errors import StorageError
from yantra.core.identity import Principal
from yantra.core.lineage import Lineage
from yantra.storage.artifact_bytes import (
    ArtifactByteError,
    ArtifactByteInvalidRequestError,
    ArtifactByteReader,
    ArtifactByteReceipt,
    ArtifactByteStager,
    ArtifactByteSweeper,
)
from yantra.storage.artifact_cleanup import (
    ArtifactSweepReport,
    sweep_artifact_bytes,
)
from yantra.storage.artifact_leases import (
    ArtifactLease,
    ArtifactLeaseRequest,
    acquire_artifact_lease,
    get_artifact_lease,
    release_artifact_lease,
)
from yantra.storage.artifact_metadata import (
    ArtifactMetadataDenied,
    ArtifactMetadataNotFound,
    ArtifactMetadataRecord,
    ArtifactRegistrationReceipt,
    ArtifactRegistrationRequest,
    ArtifactTombstoneReason,
    ArtifactTombstoneReceipt,
    ArtifactTombstoneRequest,
    get_artifact_metadata,
    register_artifact_metadata,
    tombstone_artifact_metadata,
)
from yantra.storage.artifact_read import (
    ArtifactAuthoritySampler,
    ArtifactReadRequest,
    ArtifactReadResult,
    read_artifact_bytes,
)

_ResultT = TypeVar("_ResultT")

# Frozen artifact schema applied by migration 4. These statements are a
# byte-for-byte copy of the reviewed DDL in ``artifact_metadata`` (table and its
# two indexes) and ``artifact_leases`` (table and its two indexes) at this
# baseline. They are frozen here on purpose: migration 4 records a checksum over
# exactly this text, so it may never be edited after the migration ships, and a
# later change to either live module must not silently change what an existing
# database already applied.
MIGRATION_4_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS artifact_metadata (
        owner_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        artifact_id TEXT NOT NULL,
        content_ref TEXT NOT NULL,
        digest TEXT NOT NULL,
        size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
        state TEXT NOT NULL CHECK (state IN ('active', 'tombstoned')),
        version INTEGER NOT NULL CHECK (version >= 1),
        registered_at TEXT NOT NULL,
        lineage_source_kind TEXT NOT NULL,
        lineage_source_ref TEXT NOT NULL,
        lineage_source_version TEXT NOT NULL,
        lineage_account_id TEXT,
        classification TEXT NOT NULL,
        provider_policy_version INTEGER NOT NULL CHECK (provider_policy_version >= 1),
        purposes TEXT NOT NULL,
        destinations TEXT NOT NULL,
        lineage_expires_at TEXT,
        lineage_content_digest TEXT,
        deletion_dependency_ids TEXT NOT NULL,
        evidence_digest TEXT NOT NULL,
        tombstoned_at TEXT,
        tombstone_reason TEXT,
        PRIMARY KEY (owner_id, artifact_id),
        UNIQUE (owner_id, tenant_id, artifact_id),
        CHECK (
            (state = 'active' AND tombstoned_at IS NULL AND tombstone_reason IS NULL)
            OR (
                state = 'tombstoned'
                AND tombstoned_at IS NOT NULL
                AND tombstone_reason IS NOT NULL
            )
        )
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS artifact_metadata_content
        ON artifact_metadata (owner_id, digest, state)
    """,
    """
    CREATE INDEX IF NOT EXISTS artifact_metadata_cleanup
        ON artifact_metadata (state, tombstoned_at)
    """,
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


class ArtifactStoreUnavailableError(StorageError):
    """The host has not enabled artifact storage for this store.

    Ordinary session, message, event, transition and effect storage is
    unaffected; only artifact publication and lease/tombstone transitions fail
    closed until the host reopens with an artifact root and a trusted clock.
    """

    code = "artifact_store_unavailable"


# ---------------------------------------------------------------------------
# Host seams.
# ---------------------------------------------------------------------------


class ArtifactClockSource(Protocol):
    """Host-owned source of the trusted time for artifact transitions.

    ``now`` must be local and bounded: it reads process state only and performs
    no I/O, because the composition samples it on the writer thread inside one
    writer command. Implementations are supplied once at
    :meth:`yantra.storage.sqlite.SQLiteStorage.open` and are never accepted
    through a per-operation boundary.
    """

    def now(self) -> datetime:
        """Return the current host-trusted, timezone-aware UTC time."""
        ...


class ArtifactWriter(Protocol):
    """The subset of the SQLite engine the artifact composition needs."""

    @property
    def ordinary_demand_bytes(self) -> int:
        """Configured ordinary DB/WAL growth admitted per ordinary command."""
        ...

    async def submit_write(
        self,
        operation: Callable[[sqlite3.Connection], _ResultT],
        *,
        demand_bytes: int | None = None,
    ) -> _ResultT:
        """Run one ordinary writer command."""
        ...

    async def submit_read(self, operation: Callable[[sqlite3.Connection], _ResultT]) -> _ResultT:
        """Run one bounded reader command."""
        ...


# ---------------------------------------------------------------------------
# Public value types.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ArtifactPublication:
    """Committed result of one publication.

    Carries only typed evidence: no filesystem path, directory identity or
    content reference. ``created`` is false for an exact replay and
    ``deduplicated`` records whether the byte store proved existing content
    instead of writing new bytes.
    """

    artifact_id: UUID
    owner_id: UUID
    tenant_id: UUID
    digest: str
    size_bytes: int
    version: int
    registered_at: datetime
    evidence_digest: str
    created: bool
    deduplicated: bool


# ---------------------------------------------------------------------------
# Internal helpers.
# ---------------------------------------------------------------------------


def _trusted_now(clock: ArtifactClockSource | None) -> datetime:
    """Sample the bound host clock and require timezone-aware UTC time."""
    if clock is None:
        raise ArtifactStoreUnavailableError("no host artifact clock is configured for this store")
    value = cast(object, clock.now())
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ArtifactStoreUnavailableError(
            "the host artifact clock did not return timezone-aware UTC time"
        )
    return value.astimezone(UTC)


def _payload_bound(payload: object) -> int:
    """Return the payload byte bound without copying the buffer."""
    if isinstance(payload, (bytes, bytearray)):
        return len(payload)
    if isinstance(payload, memoryview):
        return payload.nbytes
    raise TypeError("artifact payload must be bytes, bytearray or memoryview")


def _require_payload(payload: object) -> bytes:
    """Accept only an in-memory byte payload and return an immutable copy."""
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, bytearray):
        return bytes(payload)
    if isinstance(payload, memoryview):
        return payload.tobytes()
    raise TypeError("artifact payload must be bytes, bytearray or memoryview")


def _require_artifact_id(value: object) -> UUID:
    if not isinstance(value, UUID):
        raise TypeError("artifact_id must be a UUID")
    return value


def _require_lease_id(value: object) -> UUID:
    if not isinstance(value, UUID):
        raise TypeError("lease_id must be a UUID")
    return value


def _require_lifetime(value: object) -> timedelta:
    if not isinstance(value, timedelta):
        raise TypeError("lifetime must be a timedelta")
    return value


def _require_expected_version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 2**63 - 1:
        raise ValueError("expected_version must be a positive SQLite integer")
    return value


def _require_read_request(value: object) -> ArtifactReadRequest:
    if not isinstance(value, ArtifactReadRequest):
        raise TypeError("request must be an ArtifactReadRequest")
    return value


def _require_lineage(value: object) -> Lineage:
    if not isinstance(value, Lineage):
        raise TypeError("lineage must be a validated Lineage")
    return value


def _require_reason(value: object) -> ArtifactTombstoneReason:
    if not isinstance(value, ArtifactTombstoneReason):
        raise TypeError("reason must be an ArtifactTombstoneReason")
    return value


def _commit_publication(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    artifact_id: UUID,
    receipt: ArtifactByteReceipt,
    lineage: Lineage,
    clock: ArtifactClockSource | None,
) -> ArtifactPublication:
    """Commit one metadata row after the bytes are durable.

    An existing active row is reused as the source of the canonical
    registration time, so an exact replay of the same bytes and lineage is
    idempotent. A tombstoned, foreign-tenant or differently evidenced artifact
    is refused by the metadata primitive and nothing is written.
    """
    registered_at = _trusted_now(clock)
    try:
        existing = get_artifact_metadata(connection, principal=principal, artifact_id=artifact_id)
    except ArtifactMetadataNotFound:
        # Absent or tombstoned: registration decides, and a tombstone is never
        # revived. A fresh registration time is correct in both cases.
        existing = None
    if existing is not None:
        registered_at = existing.registered_at
    committed = register_artifact_metadata(
        connection,
        principal=principal,
        request=ArtifactRegistrationRequest(
            artifact_id=artifact_id,
            receipt=receipt,
            lineage=lineage,
            registered_at=registered_at,
        ),
    )
    return _publication(committed, deduplicated=receipt.deduplicated)


def _publication(
    committed: ArtifactRegistrationReceipt, *, deduplicated: bool
) -> ArtifactPublication:
    return ArtifactPublication(
        artifact_id=committed.artifact_id,
        owner_id=committed.owner_id,
        tenant_id=committed.tenant_id,
        digest=committed.digest,
        size_bytes=committed.size_bytes,
        version=committed.version,
        registered_at=committed.registered_at,
        evidence_digest=committed.evidence_digest,
        created=committed.created,
        deduplicated=deduplicated,
    )


def _tombstone(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    artifact_id: UUID,
    expected_version: int,
    reason: ArtifactTombstoneReason,
    clock: ArtifactClockSource | None,
) -> ArtifactTombstoneReceipt:
    return tombstone_artifact_metadata(
        connection,
        principal=principal,
        request=ArtifactTombstoneRequest(
            artifact_id=artifact_id,
            expected_version=expected_version,
            reason=reason,
            tombstoned_at=_trusted_now(clock),
        ),
    )


def _acquire_lease(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    artifact_id: UUID,
    expected_version: int,
    lifetime: timedelta,
    clock: ArtifactClockSource | None,
) -> ArtifactLease:
    return acquire_artifact_lease(
        connection,
        principal=principal,
        request=ArtifactLeaseRequest(
            artifact_id=artifact_id,
            expected_version=expected_version,
            lifetime=lifetime,
            issued_at=_trusted_now(clock),
        ),
    )


def _release_lease(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    lease_id: UUID,
    clock: ArtifactClockSource | None,
) -> ArtifactLease:
    return release_artifact_lease(
        connection,
        principal=principal,
        lease_id=lease_id,
        released_at=_trusted_now(clock),
    )


# ---------------------------------------------------------------------------
# Principal-bound store.
# ---------------------------------------------------------------------------


class SQLiteArtifactStore:
    """Owner/tenant-bound artifact publication, metadata and leases.

    Every mutating operation runs as one ordinary writer command, so it is
    admitted by the same disk-reserve gate as any other write and serialises
    with every other write in the store. Every read runs on the bounded reader
    pool. The byte stager is bound once by the host; the trusted clock is
    sampled inside each writer command.
    """

    def __init__(
        self,
        engine: ArtifactWriter,
        principal: Principal,
        *,
        stager: ArtifactByteStager | None,
        clock: ArtifactClockSource | None,
        reader: ArtifactByteReader | None = None,
        authority_sampler: ArtifactAuthoritySampler | None = None,
        sweeper: ArtifactByteSweeper | None = None,
    ) -> None:
        self._engine = engine
        self._principal = principal
        self._stager = stager
        self._clock = clock
        self._reader = reader
        self._authority_sampler = authority_sampler
        self._sweeper = sweeper

    def bind_verified_read(
        self,
        *,
        reader: ArtifactByteReader | None = None,
        authority_sampler: ArtifactAuthoritySampler | None = None,
    ) -> SQLiteArtifactStore:
        """Return a copy with the host-trusted verified-read seams bound.

        This is a trusted host-composition entry point: the reader must be an
        already-open reader over the same protected store, and the sampler must
        be the host's live authority source. Neither is ever accepted from a
        request or model surface, and neither widens what a read may request.
        The bound reader stays host-owned; when it is omitted the read opens
        the verified root that was host-bound with the stager.
        """
        return SQLiteArtifactStore(
            self._engine,
            self._principal,
            stager=self._stager,
            clock=self._clock,
            reader=self._reader if reader is None else reader,
            authority_sampler=(
                self._authority_sampler if authority_sampler is None else authority_sampler
            ),
            sweeper=self._sweeper,
        )

    def bind_sweep(self, *, sweeper: ArtifactByteSweeper) -> SQLiteArtifactStore:
        """Return a copy with the host-trusted cleanup primitive bound.

        This is a trusted host-composition entry point. The sweeper must be
        opened over the same protected artifact root the host bound with the
        stager; ``sweep`` refuses a mismatched root. No sweep input accepts a
        path, principal, digest, callback or database handle.
        """
        return SQLiteArtifactStore(
            self._engine,
            self._principal,
            stager=self._stager,
            clock=self._clock,
            reader=self._reader,
            authority_sampler=self._authority_sampler,
            sweeper=sweeper,
        )

    @property
    def principal(self) -> Principal:
        """Return the immutable principal this store was bound to."""
        return self._principal

    @property
    def enabled(self) -> bool:
        """Whether the host bound both an artifact root and a trusted clock."""
        return self._stager is not None and self._clock is not None

    async def publish(
        self,
        payload: bytes | bytearray | memoryview,
        *,
        artifact_id: UUID,
        lineage: Lineage,
    ) -> ArtifactPublication:
        """Publish bytes and commit their owner-scoped metadata.

        The payload bound is derived before the immutable copy, and the digest
        and size are derived from the copy inside the writer command, so a
        caller cannot declare evidence that disagrees with the bytes. Staging,
        hashing and the subsequent metadata registration are one ordinary
        writer command, admitted for the payload plus the configured ordinary
        DB/WAL growth. Filesystem staging runs before the metadata transaction
        begins, so no SQL transaction is open around it. If the process stops
        between staging and commit, the bytes are durable orphans and no
        metadata row exists, so nothing is disclosed.
        """
        target = _require_artifact_id(artifact_id)
        source = _require_lineage(lineage)
        stager = self._stager
        if stager is None:
            raise ArtifactStoreUnavailableError(
                "no host artifact root is configured for this store"
            )
        if self._clock is None:
            # Refuse before the bound, copy or any staging: an explicit root
            # without a trusted clock must create no blob.
            raise ArtifactStoreUnavailableError(
                "no host artifact clock is configured for this store"
            )
        if source.owner_id != self._principal.owner_id:
            raise ArtifactMetadataDenied(
                "authenticated principal does not own the artifact lineage"
            )
        bound = _payload_bound(payload)
        if bound > stager.policy.max_artifact_bytes:
            raise ArtifactByteInvalidRequestError("artifact payload exceeds the store size limit")
        data = _require_payload(payload)
        if len(data) != bound:
            raise ValueError("artifact payload changed while it was being bound")
        # Admit the blob and the database/WAL growth it causes as one command.
        demand = self._engine.ordinary_demand_bytes + bound

        def operation(connection: sqlite3.Connection) -> ArtifactPublication:
            digest = hashlib.sha256(data).hexdigest()
            receipt = stager.stage(
                data,
                expected_digest=digest,
                expected_size=bound,
            )
            return _commit_publication(
                connection,
                principal=self._principal,
                artifact_id=target,
                receipt=receipt,
                lineage=source,
                clock=self._clock,
            )

        return await self._engine.submit_write(operation, demand_bytes=demand)

    async def tombstone(
        self,
        *,
        artifact_id: UUID,
        expected_version: int,
        reason: ArtifactTombstoneReason,
    ) -> ArtifactTombstoneReceipt:
        """Revoke one artifact immediately through the shared writer.

        Bytes are not touched. The retained row is the pending-cleanup
        evidence that a later purge consumes.
        """
        target = _require_artifact_id(artifact_id)
        version = _require_expected_version(expected_version)
        cause = _require_reason(reason)
        return await self._engine.submit_write(
            lambda connection: _tombstone(
                connection,
                principal=self._principal,
                artifact_id=target,
                expected_version=version,
                reason=cause,
                clock=self._clock,
            )
        )

    async def acquire_lease(
        self,
        *,
        artifact_id: UUID,
        expected_version: int,
        lifetime: timedelta,
    ) -> ArtifactLease:
        """Issue one bounded read lease against an exact active version."""
        target = _require_artifact_id(artifact_id)
        version = _require_expected_version(expected_version)
        span = _require_lifetime(lifetime)
        return await self._engine.submit_write(
            lambda connection: _acquire_lease(
                connection,
                principal=self._principal,
                artifact_id=target,
                expected_version=version,
                lifetime=span,
                clock=self._clock,
            )
        )

    async def release_lease(self, *, lease_id: UUID) -> ArtifactLease:
        """Release one owned lease through the shared writer."""
        target = _require_lease_id(lease_id)
        return await self._engine.submit_write(
            lambda connection: _release_lease(
                connection,
                principal=self._principal,
                lease_id=target,
                clock=self._clock,
            )
        )

    async def read(
        self,
        *,
        request: ArtifactReadRequest,
        lease_id: UUID,
    ) -> ArtifactReadResult:
        """Return one artifact's verified bytes under a live in-flight lease.

        Runs on one bounded reader-pool connection in autocommit mode, which is
        what makes the post-read metadata and lease rechecks see fresh
        committed state. The request carries only the artifact id, an explicit
        byte limit and pinned access terms; the lease id names a lease the
        writer already issued against the exact active owner/tenant/version and
        digest. The lease protects the bytes for this call and is re-verified
        after the read, but it never authorizes the read: a tombstoned,
        revoked, expired or foreign artifact fails closed exactly as it does
        without a lease.

        Fails closed with ``ArtifactStoreUnavailableError`` when the host did
        not bind an authority sampler or any protected root/reader.
        """
        resolved = _require_read_request(request)
        target = _require_lease_id(lease_id)
        sampler = self._authority_sampler
        if sampler is None:
            raise ArtifactStoreUnavailableError(
                "no host artifact authority sampler is configured for this store"
            )
        bound_reader = self._reader
        if bound_reader is None and self._stager is None:
            raise ArtifactStoreUnavailableError(
                "no host artifact root is configured for this store"
            )

        def operation(connection: sqlite3.Connection) -> ArtifactReadResult:
            reader = bound_reader
            owned: ArtifactByteReader | None = None
            if reader is None:
                stager = self._stager
                if stager is None:  # pragma: no cover - guarded before submit
                    raise ArtifactStoreUnavailableError(
                        "no host artifact root is configured for this store"
                    )
                try:
                    owned = ArtifactByteReader.open(stager.directory)
                except ArtifactByteError:
                    raise ArtifactStoreUnavailableError(
                        "the host artifact root is not readable"
                    ) from None
                reader = owned
            try:
                if self._stager is not None and reader.identity != self._stager.identity:
                    raise ArtifactStoreUnavailableError(
                        "the reader does not match the host artifact root"
                    )
                return read_artifact_bytes(
                    connection,
                    principal=self._principal,
                    reader=reader,
                    sampler=sampler,
                    request=resolved,
                    lease_id=target,
                )
            finally:
                if owned is not None:
                    owned.close()

        return await self._engine.submit_read(operation)

    async def sweep(
        self,
        *,
        orphan_grace: timedelta,
        limit: int,
    ) -> ArtifactSweepReport:
        """Run one bounded physical cleanup pass on the shared writer lane.

        The trusted clock is sampled inside the writer command. Bytes are
        removed only after a store-wide eligibility recheck under an exclusive
        transaction that also excludes every compliant publication, tombstone
        and lease write; tombstones themselves stay durable. The result carries
        aggregate counts only, never paths, digests or another owner's data.
        """
        sweeper = self._sweeper
        if sweeper is None:
            raise ArtifactStoreUnavailableError(
                "no host artifact sweeper is configured for this store"
            )
        if self._clock is None:
            raise ArtifactStoreUnavailableError(
                "no host artifact clock is configured for this store"
            )
        # Recheck the exact directory device/inode the host bound with the
        # stager, not merely the path string: a root replaced at the same path
        # (a new inode) is refused, and a missing writer root fails closed.
        stager = self._stager
        if stager is None:
            raise ArtifactStoreUnavailableError(
                "no host artifact root is configured for this store"
            )
        if sweeper.identity != stager.identity:
            raise ArtifactStoreUnavailableError(
                "the artifact sweeper root identity differs from the configured artifact root"
            )

        def operation(connection: sqlite3.Connection) -> ArtifactSweepReport:
            return sweep_artifact_bytes(
                connection,
                sweeper=sweeper,
                orphan_grace=orphan_grace,
                now=_trusted_now(self._clock),
                limit=limit,
            )

        return await self._engine.submit_write(operation)

    async def get_artifact(self, artifact_id: UUID) -> ArtifactMetadataRecord:
        """Return one active, scoped metadata record from the reader pool."""
        target = _require_artifact_id(artifact_id)
        return await self._engine.submit_read(
            lambda connection: get_artifact_metadata(
                connection, principal=self._principal, artifact_id=target
            )
        )

    async def get_lease(self, lease_id: UUID) -> ArtifactLease:
        """Return one scoped lease record from the reader pool."""
        target = _require_lease_id(lease_id)
        return await self._engine.submit_read(
            lambda connection: get_artifact_lease(
                connection, principal=self._principal, lease_id=target
            )
        )


__all__ = [
    "ArtifactClockSource",
    "ArtifactPublication",
    "ArtifactStoreUnavailableError",
    "ArtifactWriter",
    "MIGRATION_4_STATEMENTS",
    "SQLiteArtifactStore",
]
