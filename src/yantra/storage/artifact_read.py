"""Authorized, verified reads of protected artifact bytes (§3.4, §12.1, §12.8).

Scope
-----
This module is the read seam between committed artifact metadata and the
private byte store. One call:

* resolves the artifact through the authenticated principal and requires an
  active, owner- and tenant-scoped metadata row (``get_artifact_metadata``), so
  a missing row, a foreign row, another tenant and a tombstone all stay in the
  shared ``record_not_found`` category;
* when a lease id is supplied, requires one exact live lease issued by the
  artifact writer against the same owner, tenant, artifact version and digest.
  The lease is re-read after the bytes in a fresh snapshot and must still be
  live and unchanged. It is not an authority of its own: it never authorizes a
  read and never defeats a tombstone, a revoked lineage, an epoch change or its
  own expiry;
* takes a fresh, caller-supplied trusted authority sample *before* touching
  bytes: the live configuration epoch, the live provider policy version, the
  trusted current time and one proof per declared deletion dependency. The
  requested purpose, destination, disclosure surface and pinned snapshot are
  fixed in :class:`ArtifactAccessTerms` and are never re-sampled, so the
  sampler cannot widen the request;
* evaluates the stored lineage with the existing
  :func:`yantra.core.lineage.authorize_lineage_access` helper against those
  immutable terms and the fresh sample; a denial returns no bytes;
* asks :class:`yantra.storage.artifact_bytes.ArtifactByteReader` for the exact
  content address, which revalidates the trusted root and store directory,
  opens the partition and entry with directory-relative no-follow operations,
  bounds the read by the caller's explicit ``max_bytes`` limit and the recorded
  size, and returns bytes only after the full SHA-256 matches;
* takes a *second* fresh authority sample and compares it with the first: a
  changed live epoch, a changed provider policy version, a regressed trusted
  clock, missing dependency evidence or a revoked dependency all discard the
  bytes;
* re-reads the metadata row on an idle connection and re-evaluates access with
  the second sample, so a tombstone or tampering committed by another
  connection during the read cannot return a newly unauthorized result.

Trust boundary
--------------
* ``Principal`` is supplied by the host and is the only source of owner and
  tenant. The request carries an artifact id, a bounded read limit and the
  immutable access terms; it cannot carry an owner, tenant, path or scope
  override.
* A content reference or digest is never a capability. The caller cannot choose
  a content reference: the address comes from the committed metadata row, is
  re-derived and re-validated by the metadata module, and is resolved only
  relative to the verified store descriptor.
* ``max_bytes`` is required and bounded by the byte store's absolute ceiling;
  there is no unbounded or default-unbounded read.
* The sampler is a host-trusted, local, bounded seam. It receives only the
  committed dependency identifiers and may return only the live epoch, the
  live policy version, the trusted time and dependency proofs. Every returned
  value is re-validated here; a sampler that raises, returns a foreign type or
  returns incomplete or duplicate dependency evidence fails closed.
* Errors are typed and bounded. Messages contain no host path, payload, digest
  or credential; byte-layer failure detail is deliberately collapsed into one
  "not available" outcome.

What this module deliberately does not claim
--------------------------------------------
* It does not itself take or release a lease. The composed SQLite surface
  issues one existing lease through the writer and passes its id here, so
  revocation is enforced before and after the byte read; a tombstone or
  dependency revocation committed after the final sample and metadata recheck
  but before the caller uses the returned bytes is a residual in-flight window
  that a later purge/lease lifecycle unit must close. Bytes that were already
  returned cannot be recalled.
* It does not write, move, unlink, sweep, encrypt or back up artifact bytes, and
  it does not integrate the main SQLite writer, migration ledger or connection
  pool. The connection is caller-owned and must be idle with autocommit
  semantics; an open transaction or a deferred-autocommit connection could
  retain a stale read snapshot and is refused before any byte is touched.
* It does not decide retention. A declared deletion dependency is *proved*
  through the sampler so an unproven or revoked dependency fails closed; this
  module still does not order physical cleanup, which belongs to the cleanup
  unit.
* It is blocking. Call it from a worker thread.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final, Protocol, cast, runtime_checkable
from uuid import UUID

from yantra.core.errors import RecordNotFoundError, StorageError
from yantra.core.identity import Principal
from yantra.core.lineage import (
    MAX_DEPENDENCIES,
    AccessDecision,
    ConfigEpoch,
    DenialReason,
    DisclosureSurface,
    Lineage,
    authorize_lineage_access,
)
from yantra.storage.artifact_bytes import (
    MAX_ARTIFACT_BYTES,
    ArtifactByteError,
    ArtifactByteReader,
)
from yantra.storage.artifact_leases import (
    ArtifactLease,
    ArtifactLeaseError,
    ArtifactLeaseState,
    get_artifact_lease,
)
from yantra.storage.artifact_metadata import (
    ArtifactMetadataError,
    ArtifactMetadataRecord,
    ArtifactMetadataState,
    get_artifact_metadata,
)

MAX_READ_TERM_LENGTH: Final = 64
_DEPENDENCY_ID: Final = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]{0,127}")


# ---------------------------------------------------------------------------
# Errors.
# ---------------------------------------------------------------------------


class ArtifactReadError(StorageError):
    """Base class for authorized artifact read failures; no paths or payloads."""

    code = "artifact_read_error"


class ArtifactReadDenied(ArtifactReadError):
    """The stored lineage does not authorize this read.

    ``reasons`` carries the bounded denial vocabulary from
    ``yantra.core.lineage.DenialReason``; it never carries payload or path.
    """

    code = "artifact_read_denied"

    def __init__(self, message: str, *, reasons: tuple[DenialReason, ...] = ()) -> None:
        self.reasons = reasons
        super().__init__(message)


class ArtifactReadUnavailable(RecordNotFoundError, ArtifactReadError):
    """Committed bytes are absent, unreadable, truncated or do not match.

    This is the "unavailable, not success" outcome required by the artifact
    transaction protocol. It shares the not-found category so a caller can
    handle "no readable artifact" in one branch; the more specific byte-layer
    reason is intentionally not disclosed.
    """

    code = "artifact_read_unavailable"


class ArtifactReadLimitExceeded(ArtifactReadError):
    """The recorded artifact size exceeds the caller's explicit read limit."""

    code = "artifact_read_limit_exceeded"


class ArtifactReadAuthorityUnavailable(ArtifactReadError):
    """Fresh trusted authority or required dependency evidence cannot be proven.

    Raised before any byte is read: the sampler failed, returned an untyped or
    incomplete sample, or reported a declared deletion dependency as revoked.
    Nothing is assumed to be absent from the lineage.
    """

    code = "artifact_read_authority_unavailable"


class ArtifactReadSnapshotError(ArtifactReadError):
    """The caller connection could retain a stale SQLite read snapshot.

    An open transaction or deferred-autocommit connection could serve the
    post-read metadata check from a snapshot that predates a committed
    tombstone. The read is refused before any byte is touched.
    """

    code = "artifact_read_snapshot_error"


class ArtifactReadRevoked(ArtifactReadError):
    """Access was revoked or could not be revalidated after the bytes were read."""

    code = "artifact_read_revoked"


class ArtifactReadLeaseUnavailable(ArtifactReadError):
    """The required in-flight read lease is absent, foreign, stale or mismatched.

    A lease protects bytes for one in-flight read against cleanup; it never
    authorizes a read and never defeats a tombstone, a revoked lineage or an
    epoch change. This error is raised before any byte is read.
    """

    code = "artifact_read_lease_unavailable"


# ---------------------------------------------------------------------------
# Value types.
# ---------------------------------------------------------------------------


class DeletionDependencyState(StrEnum):
    """Bounded state of one declared deletion dependency."""

    ACTIVE = "active"
    REVOKED = "revoked"


@dataclass(frozen=True, slots=True)
class DeletionDependencyProof:
    """Trusted evidence that one declared deletion dependency still exists.

    ``dependency_id`` must be an identifier already declared by the committed
    lineage; the sampler cannot add, widen or rename dependencies.
    """

    dependency_id: str
    state: DeletionDependencyState

    def __post_init__(self) -> None:
        _require_dependency_id(self.dependency_id)
        _require_dependency_state(self.state)


@dataclass(frozen=True, slots=True)
class ArtifactAccessTerms:
    """Immutable requested authority terms, pinned for the whole read.

    ``snapshot`` is the configuration epoch pinned when the run or request was
    admitted. Purpose, destination and surface are the caller's request. None of
    these are re-sampled: the trusted sampler may only contribute *live*
    authority and time, so it can never widen what was requested.
    """

    purpose: str
    destination: str
    surface: DisclosureSurface
    snapshot: ConfigEpoch

    def __post_init__(self) -> None:
        _require_term("purpose", self.purpose)
        _require_term("destination", self.destination)
        _require_surface(self.surface)
        _require_epoch("snapshot", self.snapshot)


@dataclass(frozen=True, slots=True)
class ArtifactAuthoritySample:
    """One fresh, trusted authority/time observation taken by the host.

    ``current`` is the live configuration epoch, ``current_provider_policy_version``
    the live provider policy version and ``now`` the trusted time at the instant
    of sampling. ``dependencies`` must contain exactly one proof per dependency
    id the sampler was asked about; a missing, extra or duplicate id is invalid.
    """

    current: ConfigEpoch
    current_provider_policy_version: int
    now: datetime
    dependencies: tuple[DeletionDependencyProof, ...] = ()

    def __post_init__(self) -> None:
        _require_epoch("current", self.current)
        _require_policy_version(self.current_provider_policy_version)
        _require_utc("now", self.now)
        _require_dependency_proofs(self.dependencies)


@runtime_checkable
class ArtifactAuthoritySampler(Protocol):
    """Host-trusted, local, bounded source of fresh authority and time.

    Implementations must read live host state at call time, must not consult
    model output, request payloads or network peers, and must not return a
    cached epoch without also re-reading it. ``sample`` is blocking and is
    called twice per read: before and after the byte read.
    """

    def sample(self, *, dependency_ids: tuple[str, ...]) -> ArtifactAuthoritySample: ...


@dataclass(frozen=True, slots=True)
class ArtifactReadRequest:
    """One bounded, authorized read of one artifact id.

    ``artifact_id`` is an opaque identifier, not a capability: the metadata row
    it resolves to must be active and scoped to the authenticated principal.
    ``max_bytes`` is mandatory so a caller must state the largest result it will
    accept.
    """

    artifact_id: UUID
    max_bytes: int
    access: ArtifactAccessTerms

    def __post_init__(self) -> None:
        _require_artifact_id(self.artifact_id)
        _require_limit(self.max_bytes)
        _require_access_terms(self.access)


@dataclass(frozen=True, slots=True)
class ArtifactReadResult:
    """Bytes that were authorized, bounded and re-verified during this call.

    ``data`` always equals the exact bytes at ``content_ref`` whose SHA-256 is
    ``digest`` and whose length is ``size_bytes`` at read time. The result
    carries no filesystem path and grants no later access by itself.
    """

    artifact_id: UUID
    owner_id: UUID
    tenant_id: UUID
    digest: str
    size_bytes: int
    content_ref: str
    version: int
    evidence_digest: str
    lineage: Lineage
    data: bytes


# ---------------------------------------------------------------------------
# Request validation.
#
# Value-type fields are annotated with their intended types, but a caller can
# still bypass annotations (``dataclasses.replace``, a dict payload, an
# untyped adapter). These helpers take ``object`` so the runtime checks below
# stay meaningful rather than being optimized away as unreachable.
# ---------------------------------------------------------------------------


def _require_term(name: str, value: object) -> None:
    if not isinstance(value, str) or not 0 < len(value) <= MAX_READ_TERM_LENGTH:
        raise ValueError(f"{name} must be a bounded non-empty term")


def _require_surface(value: object) -> None:
    if not isinstance(value, DisclosureSurface):
        raise ValueError("surface must be a DisclosureSurface")


def _require_epoch(name: str, value: object) -> None:
    if not isinstance(value, ConfigEpoch):
        raise ValueError(f"{name} must be a ConfigEpoch")


def _require_policy_version(value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("current_provider_policy_version must be a positive integer")


def _require_utc(name: str, value: object) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError(f"{name} must be timezone-aware UTC")


def _require_dependency_id(value: object) -> None:
    if not isinstance(value, str) or _DEPENDENCY_ID.fullmatch(value) is None:
        raise ValueError("dependency_id must be a bounded lineage identifier")


def _require_dependency_state(value: object) -> None:
    if not isinstance(value, DeletionDependencyState):
        raise ValueError("state must be a DeletionDependencyState")


def _require_dependency_proofs(value: object) -> None:
    if not isinstance(value, tuple):
        raise ValueError("dependency proofs must be a tuple")
    proofs = cast("tuple[object, ...]", value)
    if len(proofs) > MAX_DEPENDENCIES:
        raise ValueError("dependency proofs must be bounded")
    seen: set[str] = set()
    for proof in proofs:
        if not isinstance(proof, DeletionDependencyProof):
            raise ValueError("dependency proofs must be DeletionDependencyProof values")
        if proof.dependency_id in seen:
            raise ValueError("dependency proofs must be unique")
        seen.add(proof.dependency_id)


def _require_artifact_id(value: object) -> None:
    if not isinstance(value, UUID):
        raise ValueError("artifact_id must be a UUID")


def _require_lease_id(value: object) -> UUID:
    if not isinstance(value, UUID):
        raise ValueError("lease_id must be a UUID")
    return value


def _require_limit(value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= MAX_ARTIFACT_BYTES:
        raise ValueError(f"max_bytes must be between 1 and {MAX_ARTIFACT_BYTES}")


def _require_access_terms(value: object) -> None:
    if not isinstance(value, ArtifactAccessTerms):
        raise ValueError("access must be ArtifactAccessTerms")


def _require_principal(value: object) -> Principal:
    if not isinstance(value, Principal):
        raise TypeError("principal must be the authenticated Principal")
    return value


def _require_reader(value: object) -> ArtifactByteReader:
    if not isinstance(value, ArtifactByteReader):
        raise TypeError("reader must be an open ArtifactByteReader")
    return value


def _require_sampler(value: object) -> ArtifactAuthoritySampler:
    if not isinstance(value, ArtifactAuthoritySampler):
        raise TypeError("sampler must be a trusted ArtifactAuthoritySampler")
    return value


def _require_request(value: object) -> ArtifactReadRequest:
    if not isinstance(value, ArtifactReadRequest):
        raise TypeError("request must be an ArtifactReadRequest")
    return value


# ---------------------------------------------------------------------------
# Public surface.
# ---------------------------------------------------------------------------


def read_artifact_bytes(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    reader: ArtifactByteReader,
    sampler: ArtifactAuthoritySampler,
    request: ArtifactReadRequest,
    lease_id: UUID | None = None,
) -> ArtifactReadResult:
    """Return one artifact's verified bytes after scoped, current authorization.

    Order is deliberate: active scoped metadata, a fresh trusted authority
    sample, lineage authorization against immutable requested terms, an exact
    live in-flight lease when one is required, a bounded verified byte read, a
    second fresh sample that must agree with the first, a lease re-read that
    must still be live and unchanged, and then a metadata re-read plus access
    decision on an idle connection before anything is returned.

    ``lease_id`` binds the read to one lease already issued by the artifact
    writer against the exact active owner/tenant/version/digest. It protects
    the bytes for this call only: it never authorizes the read, never survives
    a tombstone, a revoked lineage, an epoch change or its own expiry, and any
    post-read difference discards the bytes. A caller that does not supply a
    lease gets the strictly weaker unleased read seam.

    A missing/foreign/tombstoned row raises ``ArtifactMetadataNotFound``; a
    denial raises ``ArtifactReadDenied``; unavailable bytes raise
    ``ArtifactReadUnavailable``; unprovable or revoked dependency evidence
    before the read raises ``ArtifactReadAuthorityUnavailable``; a missing,
    foreign or expired lease raises ``ArtifactReadLeaseUnavailable``; a
    non-idle connection raises ``ArtifactReadSnapshotError``; any change
    observed after the read raises ``ArtifactReadRevoked`` and returns no
    bytes.

    Blocking: run it on a worker thread with a caller-owned idle connection.
    """
    authenticated = _require_principal(principal)
    byte_reader = _require_reader(reader)
    authority = _require_sampler(sampler)
    resolved = _require_request(request)
    bound_lease = None if lease_id is None else _require_lease_id(lease_id)

    _require_idle_connection(connection)
    record = get_artifact_metadata(
        connection,
        principal=authenticated,
        artifact_id=resolved.artifact_id,
    )

    dependencies = record.lineage.deletion_dependency_ids
    before = _sample_or_none(authority, dependencies)
    if before is None:
        raise ArtifactReadAuthorityUnavailable("trusted authorization inputs are unavailable")
    _require_dependency_evidence(
        before,
        dependencies,
        key="before",
        error=ArtifactReadAuthorityUnavailable,
    )
    _require_allowed(
        record.lineage,
        principal=authenticated,
        terms=resolved.access,
        sample=before,
    )
    if bound_lease is not None:
        before_lease = _require_read_lease(
            connection,
            principal=authenticated,
            record=record,
            lease_id=bound_lease,
            now=before.now,
            error=ArtifactReadLeaseUnavailable,
        )
    else:
        before_lease = None

    if record.size_bytes > resolved.max_bytes:
        raise ArtifactReadLimitExceeded(
            f"the artifact exceeds the {resolved.max_bytes} byte read limit"
        )

    data = _read_verified_bytes(byte_reader, record, resolved.max_bytes)

    after = _sample_or_none(authority, dependencies)
    if after is None:
        raise ArtifactReadRevoked("artifact access could not be revalidated during the read")
    _require_unchanged_authority(before, after)
    _require_dependency_evidence(
        after,
        dependencies,
        key="after",
        error=ArtifactReadRevoked,
    )
    if bound_lease is not None:
        _confirm_read_lease(
            connection,
            principal=authenticated,
            record=record,
            lease=before_lease,
            lease_id=bound_lease,
            now=after.now,
        )
    _confirm_unchanged_authorization(
        connection,
        principal=authenticated,
        request=resolved,
        record=record,
        sample=after,
    )
    return ArtifactReadResult(
        artifact_id=record.artifact_id,
        owner_id=record.owner_id,
        tenant_id=record.tenant_id,
        digest=record.digest,
        size_bytes=len(data),
        content_ref=record.content_ref,
        version=record.version,
        evidence_digest=record.evidence_digest,
        lineage=record.lineage,
        data=data,
    )


# ---------------------------------------------------------------------------
# Internals.
# ---------------------------------------------------------------------------


def _decide_access(
    lineage: Lineage,
    *,
    principal: Principal,
    terms: ArtifactAccessTerms,
    sample: ArtifactAuthoritySample,
) -> AccessDecision:
    return authorize_lineage_access(
        lineage,
        owner_id=principal.owner_id,
        current_provider_policy_version=sample.current_provider_policy_version,
        purpose=terms.purpose,
        destination=terms.destination,
        surface=terms.surface,
        snapshot=terms.snapshot,
        current=sample.current,
        now=sample.now,
    )


def _require_allowed(
    lineage: Lineage,
    *,
    principal: Principal,
    terms: ArtifactAccessTerms,
    sample: ArtifactAuthoritySample,
) -> None:
    decision = _decide_access(lineage, principal=principal, terms=terms, sample=sample)
    if decision.allowed:
        return
    reason_text = ", ".join(reason.value for reason in decision.reasons)
    raise ArtifactReadDenied(
        f"artifact access is not authorized: {reason_text}",
        reasons=decision.reasons,
    )


def _sample_or_none(
    sampler: ArtifactAuthoritySampler,
    dependency_ids: tuple[str, ...],
) -> ArtifactAuthoritySample | None:
    """Run the trusted sampler, collapsing every failure into ``None``.

    Failures are not re-raised: a sampler exception may carry host detail, and
    the only safe outcome is the caller's fail-closed branch.
    """
    try:
        sampled = sampler.sample(dependency_ids=dependency_ids)
    except Exception:
        return None
    return _as_sample(sampled)


def _as_sample(value: object) -> ArtifactAuthoritySample | None:
    return value if isinstance(value, ArtifactAuthoritySample) else None


def _require_dependency_evidence(
    sample: ArtifactAuthoritySample,
    required: tuple[str, ...],
    *,
    key: str,
    error: type[ArtifactReadError],
) -> None:
    """Require exactly one active proof per declared dependency."""
    if {proof.dependency_id for proof in sample.dependencies} != set(required):
        raise error(f"deletion dependency evidence {key} the read is incomplete")
    if any(proof.state is not DeletionDependencyState.ACTIVE for proof in sample.dependencies):
        raise error(f"deletion dependency evidence {key} the read is revoked")


def _require_unchanged_authority(
    before: ArtifactAuthoritySample,
    after: ArtifactAuthoritySample,
) -> None:
    """Fail closed when live authority or trusted time moved during the read."""
    if after.current != before.current:
        raise ArtifactReadRevoked("the live configuration epoch changed during the read")
    if after.current_provider_policy_version != before.current_provider_policy_version:
        raise ArtifactReadRevoked("the live provider policy changed during the read")
    if after.now < before.now:
        raise ArtifactReadRevoked("trusted time regressed during the read")


def _read_verified_bytes(
    reader: ArtifactByteReader,
    record: ArtifactMetadataRecord,
    max_bytes: int,
) -> bytes:
    """Collapse every byte-layer failure into one unavailable outcome."""
    try:
        return reader.read_verified(
            record.digest,
            expected_size=record.size_bytes,
            max_bytes=max_bytes,
        )
    except ArtifactByteError:
        raise ArtifactReadUnavailable("artifact bytes are not available") from None


def _require_idle_connection(connection: sqlite3.Connection) -> None:
    """Refuse a connection that could serve the recheck from a stale snapshot."""
    if connection.autocommit == 0:
        raise ArtifactReadSnapshotError(
            "artifact read requires autocommit; a deferred transaction retains a stale snapshot"
        )
    if connection.in_transaction:
        raise ArtifactReadSnapshotError(
            "artifact read requires an idle connection without an open transaction"
        )


def _fetch_read_lease(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    record: ArtifactMetadataRecord,
    lease_id: UUID,
    now: datetime,
    error: type[ArtifactReadError],
) -> ArtifactLease:
    """Load one scoped lease and require an exact live match for this record.

    A missing lease, another owner's or tenant's lease, a stale version, a
    different digest and an expired or released lease are all collapsed into
    one typed read failure without disclosing which condition applied.
    """
    try:
        lease = get_artifact_lease(connection, principal=principal, lease_id=lease_id)
    except ArtifactLeaseError:
        raise error("artifact read lease is not available") from None
    if (
        lease.owner_id != principal.owner_id
        or lease.tenant_id != principal.tenant_id
        or lease.artifact_id != record.artifact_id
        or lease.artifact_version != record.version
        or lease.digest != record.digest
        or lease.state is not ArtifactLeaseState.LIVE
        or now < lease.issued_at
        or not lease.is_live(now)
    ):
        raise error("artifact read lease does not cover this read")
    return lease


def _require_read_lease(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    record: ArtifactMetadataRecord,
    lease_id: UUID,
    now: datetime,
    error: type[ArtifactReadError],
) -> ArtifactLease:
    """Require the in-flight lease before any byte is read."""
    return _fetch_read_lease(
        connection,
        principal=principal,
        record=record,
        lease_id=lease_id,
        now=now,
        error=error,
    )


def _confirm_read_lease(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    record: ArtifactMetadataRecord,
    lease: ArtifactLease | None,
    lease_id: UUID,
    now: datetime,
) -> None:
    """Re-read the lease in a fresh snapshot and discard bytes on any change.

    The lease must still be live at the post-read trusted time and must be the
    exact same committed evidence observed before the read. Release, expiry,
    reassignment or a replaced lease all revoke the result.
    """
    if lease is None:
        raise ArtifactReadRevoked("artifact access could not be revalidated during the read")
    try:
        current = _fetch_read_lease(
            connection,
            principal=principal,
            record=record,
            lease_id=lease_id,
            now=now,
            error=ArtifactReadRevoked,
        )
    except ArtifactReadError:
        raise ArtifactReadRevoked("artifact read lease was revoked during the read") from None
    if current != lease:
        raise ArtifactReadRevoked("artifact read lease changed during the read")


def _confirm_unchanged_authorization(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    request: ArtifactReadRequest,
    record: ArtifactMetadataRecord,
    sample: ArtifactAuthoritySample,
) -> None:
    """Re-read metadata and access after the bytes; fail closed on any change."""
    _require_idle_connection(connection)
    try:
        current = get_artifact_metadata(
            connection,
            principal=principal,
            artifact_id=request.artifact_id,
        )
    except ArtifactMetadataError:
        raise ArtifactReadRevoked("artifact access was revoked during the read") from None
    if (
        current.version != record.version
        or current.evidence_digest != record.evidence_digest
        or current.state is not ArtifactMetadataState.ACTIVE
    ):
        raise ArtifactReadRevoked("artifact access was revoked during the read")
    if not _decide_access(
        current.lineage,
        principal=principal,
        terms=request.access,
        sample=sample,
    ).allowed:
        raise ArtifactReadRevoked("artifact access is no longer authorized")


__all__ = [
    "ArtifactAccessTerms",
    "ArtifactAuthoritySample",
    "ArtifactAuthoritySampler",
    "ArtifactReadAuthorityUnavailable",
    "ArtifactReadDenied",
    "ArtifactReadError",
    "ArtifactReadLeaseUnavailable",
    "ArtifactReadLimitExceeded",
    "ArtifactReadRequest",
    "ArtifactReadResult",
    "ArtifactReadRevoked",
    "ArtifactReadSnapshotError",
    "ArtifactReadUnavailable",
    "DeletionDependencyProof",
    "DeletionDependencyState",
    "MAX_READ_TERM_LENGTH",
    "read_artifact_bytes",
]
