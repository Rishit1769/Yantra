"""Owner-scoped SQLite metadata and tombstones for protected artifacts (§12.1, §12.8).

Scope
-----
This module implements the metadata half of the artifact transaction protocol:

* after bytes are staged, validated and flushed, one ``BEGIN IMMEDIATE``
  transaction registers a metadata row that binds the authenticated
  owner/tenant, the exact content reference, the digest and size, and the
  producer's immutable lineage evidence;
* visibility follows commit: nothing is returned or readable through this
  module until the registration transaction commits;
* retrieval is scoped to the authenticated principal and returns a row only
  when it is active. A missing row, a row owned by another principal, a row
  under another tenant, and a tombstoned row all raise the same
  ``ArtifactMetadataNotFound`` (the shared ``record_not_found`` code), so a
  foreign id cannot be distinguished from a revoked one;
* tombstones are compare-and-set and immediate: the row flips
  ``active -> tombstoned`` with ``version + 1`` in one transaction, and every
  subsequent retrieval denies it. No filesystem call is made, so physical
  bytes are never removed here and access is revoked before cleanup;
* every read reconstructs the typed lineage, re-derives the immutable evidence
  digest from the stored columns and the exact normalized content reference,
  and raises ``ArtifactMetadataIntegrityError`` when the row no longer matches
  its own evidence. A tampered row is unavailable, never silently accepted.

Metadata is necessary for access but is not proof that the bytes remain
readable. This module performs no filesystem access and its record has no
availability field: the access path must resolve the content reference and
verify the bytes against the digest, and treat a missing, truncated or
mismatched file as unavailable even when the metadata row is valid.

Trust boundary
--------------
* The authenticated ``Principal`` is supplied by the host. Every row is keyed
  and filtered by its ``owner_id`` and ``tenant_id``; a request object cannot
  carry or override owner or tenant. The producer lineage must name the same
  authenticated owner.
* The content reference is never a path supplied by a caller. It must be
  byte-equal to the normalized form derived from the validated digest
  (``artifacts/<first two hex digits>/<digest>``), so an absolute path,
  separator, ``..`` or prefix cannot enter a later filesystem lookup.
* Registration accepts only a durable ``ArtifactByteReceipt`` whose digest,
  size, reference and flush flags are consistent, so metadata cannot be
  committed for bytes that were not staged and flushed.
* Request timestamps must be timezone-aware UTC, and a tombstone may not
  precede the recorded registration.
* Stored evidence is typed and immutable in meaning: owner, tenant, artifact
  id, content reference, digest, size, registration time and the complete
  lineage record are covered by one canonical SHA-256 digest. Version, state
  and tombstone audit columns are the only mutable fields and are guarded by
  compare-and-set, not by the evidence digest.

What this module deliberately does not claim
--------------------------------------------
* It does not wire the main SQLite writer, migration ledger or connection
  pool. A caller supplies an idle ``sqlite3.Connection`` whose configuration
  and schema ownership belong to the storage adapter.
* It does not read, verify, move or delete artifact bytes, and does not list
  rows. Orphan sweeping, leases, retention, backup manifests and physical
  cleanup consume the state retained here in later units.
* It does not decide whether an artifact may be disclosed to a model or
  connector. Classification, purposes, destinations, expiry and policy version
  are stored as lineage evidence for the existing access-decision helpers;
  they are not evaluated here.
* It is not a defense against a process that can write the SQLite file
  directly. The database file is host-trusted; tamper detection covers rows
  that no longer match their immutable evidence digest.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final, cast
from uuid import UUID

from pydantic import JsonValue

from yantra.core.errors import RecordNotFoundError, StorageConflictError, StorageError
from yantra.core.identity import Principal
from yantra.core.lineage import Classification, Lineage, SourceKind
from yantra.core.serialization import canonical_json_digest
from yantra.storage.artifact_bytes import BLOB_DIRNAME, MAX_ARTIFACT_BYTES, ArtifactByteReceipt

EVIDENCE_SCHEMA_VERSION: Final = "artifact.metadata/1"
_SHA256_HEX: Final = re.compile(r"[0-9a-f]{64}")

_SELECT_COLUMNS: Final = (
    "owner_id, tenant_id, artifact_id, content_ref, digest, size_bytes,"
    " state, version, registered_at, lineage_source_kind, lineage_source_ref,"
    " lineage_source_version, lineage_account_id, classification,"
    " provider_policy_version, purposes, destinations, lineage_expires_at,"
    " lineage_content_digest, deletion_dependency_ids, evidence_digest"
)

_SCHEMA_STATEMENTS: Final[tuple[str, ...]] = (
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
)


# ---------------------------------------------------------------------------
# Errors.
# ---------------------------------------------------------------------------


class ArtifactMetadataError(StorageError):
    """Base class for artifact metadata failures; messages carry no payloads."""

    code = "artifact_metadata_error"


class ArtifactMetadataInitializationError(ArtifactMetadataError):
    """Schema setup failed or the connection is already in a transaction."""

    code = "artifact_metadata_initialization_error"


class ArtifactMetadataDenied(ArtifactMetadataError):
    """The authenticated principal or lineage does not authorize this commit."""

    code = "artifact_metadata_denied"


class ArtifactMetadataConflict(StorageConflictError, ArtifactMetadataError):
    """Committed state conflicts with the request; nothing was changed."""

    code = "artifact_metadata_conflict"


class ArtifactMetadataNotFound(RecordNotFoundError, ArtifactMetadataError):
    """The artifact is absent, foreign or tombstoned; all share one category."""

    code = "record_not_found"


class ArtifactMetadataIntegrityError(ArtifactMetadataError):
    """Stored metadata no longer matches its immutable evidence digest."""

    code = "artifact_metadata_integrity"


# ---------------------------------------------------------------------------
# Value types.
# ---------------------------------------------------------------------------


class ArtifactMetadataState(StrEnum):
    """Lifecycle of one metadata row."""

    ACTIVE = "active"
    TOMBSTONED = "tombstoned"


class ArtifactTombstoneReason(StrEnum):
    """Bounded audit reason for revoking an artifact."""

    USER_DELETED = "user_deleted"
    RETENTION_EXPIRED = "retention_expired"
    OWNER_REVOKED = "owner_revoked"
    SECURITY_REVOKED = "security_revoked"


@dataclass(frozen=True, slots=True)
class ArtifactRegistrationRequest:
    """One metadata commit for already durable artifact bytes.

    ``receipt`` comes from the byte staging primitive. Its reference must be
    the exact normalized content reference and both flush flags must be true,
    so a metadata row can never be committed ahead of durable bytes.
    """

    artifact_id: UUID
    receipt: ArtifactByteReceipt
    lineage: Lineage
    registered_at: datetime

    def __post_init__(self) -> None:
        if _SHA256_HEX.fullmatch(self.receipt.digest) is None:
            raise ValueError("artifact digest must be 64 lowercase hexadecimal characters")
        if (
            type(self.receipt.size_bytes) is not int
            or not 0 <= self.receipt.size_bytes <= MAX_ARTIFACT_BYTES
        ):
            raise ValueError("artifact size is outside the supported bound")
        if self.receipt.content_ref != normalize_content_ref(self.receipt.digest):
            raise ValueError("artifact content reference is not the exact normalized form")
        if not (self.receipt.file_fsynced and self.receipt.directory_fsynced):
            raise ValueError("metadata registration requires durable artifact byte evidence")
        if self.lineage.content_digest is not None and self.lineage.content_digest != (
            self.receipt.digest
        ):
            raise ValueError("lineage content digest does not match the artifact digest")
        if self.registered_at.tzinfo is None or self.registered_at.utcoffset() != timedelta(0):
            raise ValueError("registration time must be timezone-aware UTC")


@dataclass(frozen=True, slots=True)
class ArtifactTombstoneRequest:
    """One compare-and-set revocation of committed artifact metadata.

    ``expected_digest`` and ``expected_evidence_digest`` are optional exactness
    bindings for host reconciliation: when supplied, the row's content digest
    and immutable evidence digest must equal them as well as the version. A
    restore merge supplies both, so it cannot tombstone a different artifact
    that happens to share an id or a version.
    """

    artifact_id: UUID
    expected_version: int
    reason: ArtifactTombstoneReason
    tombstoned_at: datetime
    expected_digest: str | None = None
    expected_evidence_digest: str | None = None

    def __post_init__(self) -> None:
        if type(self.expected_version) is not int or not 1 <= self.expected_version <= 2**63 - 1:
            raise ValueError("expected_version must be a positive SQLite integer")
        if self.tombstoned_at.tzinfo is None or self.tombstoned_at.utcoffset() != timedelta(0):
            raise ValueError("tombstone time must be timezone-aware UTC")
        if self.expected_digest is not None and _SHA256_HEX.fullmatch(self.expected_digest) is None:
            raise ValueError("expected artifact digest must be 64 lowercase hexadecimal characters")
        if (
            self.expected_evidence_digest is not None
            and _SHA256_HEX.fullmatch(self.expected_evidence_digest) is None
        ):
            raise ValueError("expected evidence digest must be 64 lowercase hexadecimal characters")


@dataclass(frozen=True, slots=True)
class ArtifactMetadataRecord:
    """Committed, active artifact metadata.

    The record deliberately has no availability or readability field. It proves
    the metadata commit, not that the referenced bytes still exist; the access
    path must resolve ``content_ref`` and verify the bytes itself.
    """

    artifact_id: UUID
    owner_id: UUID
    tenant_id: UUID
    content_ref: str
    digest: str
    size_bytes: int
    lineage: Lineage
    registered_at: datetime
    state: ArtifactMetadataState
    version: int
    evidence_digest: str


@dataclass(frozen=True, slots=True)
class ArtifactRegistrationReceipt:
    """Result of registration; ``created`` is false for an exact replay."""

    artifact_id: UUID
    owner_id: UUID
    tenant_id: UUID
    content_ref: str
    digest: str
    size_bytes: int
    version: int
    registered_at: datetime
    evidence_digest: str
    created: bool


@dataclass(frozen=True, slots=True)
class ArtifactTombstoneReceipt:
    """Committed revocation state retained for later cleanup work."""

    artifact_id: UUID
    owner_id: UUID
    tenant_id: UUID
    content_ref: str
    digest: str
    size_bytes: int
    version: int
    tombstoned_at: datetime
    reason: ArtifactTombstoneReason
    evidence_digest: str


# ---------------------------------------------------------------------------
# Public surface.
# ---------------------------------------------------------------------------


def normalize_content_ref(digest: str) -> str:
    """Return the only accepted content reference for a validated digest.

    The result is a portable ``/``-separated reference, not a filesystem path;
    callers must never join it to a host directory chosen by user input.
    """
    if _SHA256_HEX.fullmatch(digest) is None:
        raise ValueError("artifact digest must be 64 lowercase hexadecimal characters")
    return f"{BLOB_DIRNAME}/{digest[:2]}/{digest}"


def ensure_artifact_metadata_schema(connection: sqlite3.Connection) -> None:
    """Create the artifact metadata table and indexes; idempotent.

    Requires an idle connection. Connection PRAGMAs, journal mode and the main
    migration ledger remain owned by the storage adapter.
    """
    if connection.in_transaction:
        raise ArtifactMetadataInitializationError(
            "artifact metadata schema setup requires an idle connection"
        )
    try:
        for statement in _SCHEMA_STATEMENTS:
            connection.execute(statement)
    except sqlite3.Error:
        raise ArtifactMetadataInitializationError("artifact metadata schema setup failed") from None


def register_artifact_metadata(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    request: ArtifactRegistrationRequest,
) -> ArtifactRegistrationReceipt:
    """Commit one owner-scoped metadata row for durable artifact bytes.

    The row becomes visible only when this transaction commits. Registering the
    exact same evidence again is an idempotent replay (``created=False``);
    registering different evidence for the same artifact id is a conflict, and a
    tombstoned artifact can never be revived. Blocking; call via a worker thread.
    """
    lineage = request.lineage
    if lineage.owner_id != principal.owner_id:
        raise ArtifactMetadataDenied("authenticated principal does not own the artifact lineage")
    receipt = request.receipt
    evidence_digest = _evidence_digest(
        _evidence_document(
            artifact_id=request.artifact_id,
            owner_id=principal.owner_id,
            tenant_id=principal.tenant_id,
            content_ref=receipt.content_ref,
            digest=receipt.digest,
            size_bytes=receipt.size_bytes,
            lineage=lineage,
            registered_at=request.registered_at,
        )
    )
    try:
        with _immediate_transaction(connection, "registering artifact metadata"):
            row = _fetch_artifact_row(connection, principal.owner_id, request.artifact_id)
            if row is not None:
                _require_principal_tenant(row, principal)
                if str(row[6]) != ArtifactMetadataState.ACTIVE.value:
                    raise ArtifactMetadataConflict(
                        "artifact metadata is tombstoned and cannot be revived"
                    )
                stored = _decode_row(row)
                if stored.evidence_digest != evidence_digest:
                    raise ArtifactMetadataConflict(
                        "artifact metadata already exists with different evidence"
                    )
                return ArtifactRegistrationReceipt(
                    artifact_id=stored.artifact_id,
                    owner_id=stored.owner_id,
                    tenant_id=stored.tenant_id,
                    content_ref=stored.content_ref,
                    digest=stored.digest,
                    size_bytes=stored.size_bytes,
                    version=stored.version,
                    registered_at=stored.registered_at,
                    evidence_digest=stored.evidence_digest,
                    created=False,
                )
            connection.execute(
                "INSERT INTO artifact_metadata ("
                " owner_id, tenant_id, artifact_id, content_ref, digest, size_bytes,"
                " state, version, registered_at, lineage_source_kind,"
                " lineage_source_ref, lineage_source_version, lineage_account_id,"
                " classification, provider_policy_version, purposes, destinations,"
                " lineage_expires_at, lineage_content_digest, deletion_dependency_ids,"
                " evidence_digest"
                ") VALUES (?, ?, ?, ?, ?, ?, 'active', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(principal.owner_id),
                    str(principal.tenant_id),
                    str(request.artifact_id),
                    receipt.content_ref,
                    receipt.digest,
                    receipt.size_bytes,
                    _utc_text(request.registered_at),
                    lineage.source_kind.value,
                    lineage.source_ref,
                    lineage.source_version,
                    lineage.account_id,
                    lineage.classification.value,
                    lineage.provider_policy_version,
                    _encode_terms(lineage.purposes),
                    _encode_terms(lineage.destinations),
                    None if lineage.expires_at is None else _utc_text(lineage.expires_at),
                    lineage.content_digest,
                    _encode_terms(lineage.deletion_dependency_ids),
                    evidence_digest,
                ),
            )
            return ArtifactRegistrationReceipt(
                artifact_id=request.artifact_id,
                owner_id=principal.owner_id,
                tenant_id=principal.tenant_id,
                content_ref=receipt.content_ref,
                digest=receipt.digest,
                size_bytes=receipt.size_bytes,
                version=1,
                registered_at=request.registered_at,
                evidence_digest=evidence_digest,
                created=True,
            )
    except sqlite3.IntegrityError:
        raise ArtifactMetadataConflict("artifact metadata registration conflicted") from None
    except sqlite3.OperationalError:
        raise ArtifactMetadataError("artifact metadata write is unavailable") from None
    except sqlite3.Error:
        raise ArtifactMetadataError("artifact metadata registration failed") from None


def get_artifact_metadata(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    artifact_id: UUID,
) -> ArtifactMetadataRecord:
    """Return active metadata for the authenticated principal.

    A missing artifact, a foreign owner, a different tenant and a tombstoned
    artifact all raise ``ArtifactMetadataNotFound``. A row whose stored columns
    no longer match its immutable evidence digest raises
    ``ArtifactMetadataIntegrityError`` and must be treated as unavailable.
    """
    try:
        row = _fetch_artifact_row(connection, principal.owner_id, artifact_id)
    except sqlite3.Error:
        raise ArtifactMetadataError("artifact metadata read failed") from None
    if row is None:
        raise ArtifactMetadataNotFound("artifact metadata is not available")
    _require_principal_tenant(row, principal)
    if str(row[6]) != ArtifactMetadataState.ACTIVE.value:
        raise ArtifactMetadataNotFound("artifact metadata is not available")
    return _decode_row(row)


def load_artifact_metadata_record(
    connection: sqlite3.Connection,
    *,
    owner_id: UUID,
    tenant_id: UUID,
    artifact_id: UUID,
) -> ArtifactMetadataRecord:
    """Read one committed row regardless of its state, for host reconciliation.

    Unlike :func:`get_artifact_metadata` this returns a tombstoned row as well,
    because a restore merge must be able to prove that an attested deletion was
    already applied. It is still owner/tenant-scoped: a foreign tenant is
    reported as missing, and a row that no longer matches its immutable
    evidence digest raises ``ArtifactMetadataIntegrityError``. This is a
    blocking read for trusted host code; it grants no access to the artifact.
    """
    try:
        row = _fetch_artifact_row(connection, owner_id, artifact_id)
    except sqlite3.Error:
        raise ArtifactMetadataError("artifact metadata read failed") from None
    if row is None:
        raise ArtifactMetadataNotFound("artifact metadata is not available")
    if str(row[1]) != str(tenant_id):
        raise ArtifactMetadataNotFound("artifact metadata is not available")
    return _decode_row(row)


def tombstone_artifact_metadata(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    request: ArtifactTombstoneRequest,
) -> ArtifactTombstoneReceipt:
    """Revoke metadata immediately by one compare-and-set transition.

    The row moves ``active -> tombstoned`` with ``version + 1`` and is denied by
    every later retrieval. Bytes are not touched: physical cleanup belongs to a
    later sweep that consumes the retained audit columns. A stale version, an
    already tombstoned artifact and a missing or foreign artifact are refused;
    no transition can revive or replay a tombstone. Blocking.
    """
    try:
        with _immediate_transaction(connection, "tombstoning artifact metadata"):
            return _tombstone_in_transaction(connection, principal=principal, request=request)
    except sqlite3.IntegrityError:
        raise ArtifactMetadataConflict("artifact metadata tombstone conflicted") from None
    except sqlite3.OperationalError:
        raise ArtifactMetadataError("artifact metadata write is unavailable") from None
    except sqlite3.Error:
        raise ArtifactMetadataError("artifact metadata tombstone failed") from None


def tombstone_artifact_metadata_in_transaction(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    request: ArtifactTombstoneRequest,
) -> ArtifactTombstoneReceipt:
    """Apply one exact tombstone inside a caller-owned write transaction.

    The caller must already hold an immediate write transaction (for example
    the quarantined restore writer). Validation and the compare-and-set are the
    same ones used by :func:`tombstone_artifact_metadata`; a refusal writes
    nothing, and rolling back the caller's transaction restores the prior row.
    """
    if not connection.in_transaction:
        raise ArtifactMetadataError("in-transaction tombstone requires an active write transaction")
    try:
        return _tombstone_in_transaction(connection, principal=principal, request=request)
    except sqlite3.IntegrityError:
        raise ArtifactMetadataConflict("artifact metadata tombstone conflicted") from None
    except sqlite3.OperationalError:
        raise ArtifactMetadataError("artifact metadata write is unavailable") from None
    except sqlite3.Error:
        raise ArtifactMetadataError("artifact metadata tombstone failed") from None


def _tombstone_in_transaction(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    request: ArtifactTombstoneRequest,
) -> ArtifactTombstoneReceipt:
    row = _fetch_artifact_row(connection, principal.owner_id, request.artifact_id)
    if row is None:
        raise ArtifactMetadataNotFound("artifact metadata is not available")
    _require_principal_tenant(row, principal)
    if str(row[6]) != ArtifactMetadataState.ACTIVE.value:
        raise ArtifactMetadataConflict("artifact metadata is already tombstoned")
    stored = _decode_row(row)
    if request.expected_version != stored.version:
        raise ArtifactMetadataConflict("artifact metadata version is stale")
    if request.expected_digest is not None and request.expected_digest != stored.digest:
        raise ArtifactMetadataConflict("artifact metadata digest does not match the expected value")
    if (
        request.expected_evidence_digest is not None
        and request.expected_evidence_digest != stored.evidence_digest
    ):
        raise ArtifactMetadataConflict(
            "artifact metadata evidence does not match the expected value"
        )
    if request.tombstoned_at < stored.registered_at:
        raise ArtifactMetadataDenied("tombstone time precedes artifact registration")
    updated = connection.execute(
        "UPDATE artifact_metadata SET state = 'tombstoned', version = version + 1,"
        " tombstoned_at = ?, tombstone_reason = ?"
        " WHERE owner_id = ? AND tenant_id = ? AND artifact_id = ?"
        " AND state = 'active' AND version = ?",
        (
            _utc_text(request.tombstoned_at),
            request.reason.value,
            str(principal.owner_id),
            str(principal.tenant_id),
            str(request.artifact_id),
            stored.version,
        ),
    )
    if updated.rowcount != 1:
        raise ArtifactMetadataConflict("artifact metadata changed before the tombstone")
    return ArtifactTombstoneReceipt(
        artifact_id=stored.artifact_id,
        owner_id=stored.owner_id,
        tenant_id=stored.tenant_id,
        content_ref=stored.content_ref,
        digest=stored.digest,
        size_bytes=stored.size_bytes,
        version=stored.version + 1,
        tombstoned_at=request.tombstoned_at,
        reason=request.reason,
        evidence_digest=stored.evidence_digest,
    )


# ---------------------------------------------------------------------------
# Internals.
# ---------------------------------------------------------------------------


def _utc_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("stored artifact metadata timestamp is not timezone-aware")
    return parsed.astimezone(UTC)


def _terms_document(lineage: Lineage) -> dict[str, JsonValue]:
    """Return lineage as canonical JSON with unordered evidence lists sorted."""
    document = cast("dict[str, JsonValue]", lineage.model_dump(mode="json"))
    for key in ("purposes", "destinations", "deletion_dependency_ids"):
        values = document.get(key)
        if isinstance(values, list):
            document[key] = cast("JsonValue", sorted(cast("list[str]", values)))
    return document


def _evidence_document(
    *,
    artifact_id: UUID,
    owner_id: UUID,
    tenant_id: UUID,
    content_ref: str,
    digest: str,
    size_bytes: int,
    lineage: Lineage,
    registered_at: datetime,
) -> dict[str, JsonValue]:
    return {
        "artifact_id": str(artifact_id),
        "owner_id": str(owner_id),
        "tenant_id": str(tenant_id),
        "content_ref": content_ref,
        "digest": digest,
        "size_bytes": size_bytes,
        "lineage": _terms_document(lineage),
        "registered_at": _utc_text(registered_at),
    }


def _evidence_document_from_record(record: ArtifactMetadataRecord) -> dict[str, JsonValue]:
    return _evidence_document(
        artifact_id=record.artifact_id,
        owner_id=record.owner_id,
        tenant_id=record.tenant_id,
        content_ref=record.content_ref,
        digest=record.digest,
        size_bytes=record.size_bytes,
        lineage=record.lineage,
        registered_at=record.registered_at,
    )


def _evidence_digest(document: dict[str, JsonValue]) -> str:
    return canonical_json_digest(document, schema_version=EVIDENCE_SCHEMA_VERSION)


def _encode_terms(values: tuple[str, ...]) -> str:
    return json.dumps(sorted(values), separators=(",", ":"))


def _decode_terms(value: object) -> tuple[str, ...]:
    raw = json.loads(str(value))
    if not isinstance(raw, list):
        raise ValueError("stored lineage terms are not a list")
    items: list[str] = []
    for item in cast("list[object]", raw):
        if not isinstance(item, str):
            raise ValueError("stored lineage term is not text")
        items.append(item)
    return tuple(items)


def _require_principal_tenant(row: tuple[object, ...], principal: Principal) -> None:
    """Deny a foreign tenant with the same typed result as a missing row."""
    if str(row[1]) != str(principal.tenant_id):
        raise ArtifactMetadataNotFound("artifact metadata is not available")


def _fetch_artifact_row(
    connection: sqlite3.Connection,
    owner_id: UUID,
    artifact_id: UUID,
) -> tuple[object, ...] | None:
    cursor = connection.execute(
        f"SELECT {_SELECT_COLUMNS} FROM artifact_metadata WHERE owner_id = ? AND artifact_id = ?",
        (str(owner_id), str(artifact_id)),
    )
    row = cursor.fetchone()
    return None if row is None else tuple(cast("tuple[object, ...]", row))


def _decode_row(row: tuple[object, ...]) -> ArtifactMetadataRecord:
    (
        owner_id,
        tenant_id,
        artifact_id,
        content_ref,
        digest,
        size_bytes,
        state,
        version,
        registered_at,
        source_kind,
        source_ref,
        source_version,
        account_id,
        classification,
        provider_policy_version,
        purposes,
        destinations,
        lineage_expires_at,
        lineage_content_digest,
        deletion_dependency_ids,
        evidence_digest,
    ) = row
    try:
        lineage = Lineage(
            owner_id=UUID(str(owner_id)),
            account_id=None if account_id is None else str(account_id),
            source_kind=SourceKind(str(source_kind)),
            source_ref=str(source_ref),
            source_version=str(source_version),
            classification=Classification(str(classification)),
            provider_policy_version=int(str(provider_policy_version)),
            purposes=_decode_terms(purposes),
            destinations=_decode_terms(destinations),
            expires_at=None if lineage_expires_at is None else _parse_utc(str(lineage_expires_at)),
            content_digest=None if lineage_content_digest is None else str(lineage_content_digest),
            deletion_dependency_ids=_decode_terms(deletion_dependency_ids),
        )
        record = ArtifactMetadataRecord(
            artifact_id=UUID(str(artifact_id)),
            owner_id=UUID(str(owner_id)),
            tenant_id=UUID(str(tenant_id)),
            content_ref=str(content_ref),
            digest=str(digest),
            size_bytes=int(str(size_bytes)),
            lineage=lineage,
            registered_at=_parse_utc(str(registered_at)),
            state=ArtifactMetadataState(str(state)),
            version=int(str(version)),
            evidence_digest=str(evidence_digest),
        )
        if _SHA256_HEX.fullmatch(record.digest) is None:
            raise ValueError("stored artifact digest is not canonical")
        if record.content_ref != normalize_content_ref(record.digest):
            raise ValueError("stored content reference is not the exact normalized form")
        if not 0 <= record.size_bytes <= MAX_ARTIFACT_BYTES or record.version < 1:
            raise ValueError("stored artifact metadata is outside its bounds")
        if record.lineage.owner_id != record.owner_id:
            raise ValueError("stored lineage owner does not match the row owner")
        if (
            record.lineage.content_digest is not None
            and record.lineage.content_digest != record.digest
        ):
            raise ValueError("stored lineage content digest does not match the artifact digest")
        expected_digest = _evidence_digest(_evidence_document_from_record(record))
    except (ValueError, TypeError):
        raise ArtifactMetadataIntegrityError("stored artifact metadata is not decodable") from None
    if expected_digest != record.evidence_digest:
        raise ArtifactMetadataIntegrityError(
            "stored artifact metadata does not match its evidence digest"
        )
    return record


def _rollback_quietly(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass


@contextmanager
def _immediate_transaction(
    connection: sqlite3.Connection, context: str
) -> Generator[None, None, None]:
    """One bounded write transaction; any failure rolls back every change."""
    if connection.in_transaction:
        raise ArtifactMetadataError(f"{context} requires an idle connection")
    try:
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        raise ArtifactMetadataConflict("artifact metadata write lock is unavailable") from None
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
    "ArtifactMetadataConflict",
    "ArtifactMetadataDenied",
    "ArtifactMetadataError",
    "ArtifactMetadataInitializationError",
    "ArtifactMetadataIntegrityError",
    "ArtifactMetadataNotFound",
    "ArtifactMetadataRecord",
    "ArtifactMetadataState",
    "ArtifactRegistrationReceipt",
    "ArtifactRegistrationRequest",
    "ArtifactTombstoneReason",
    "ArtifactTombstoneReceipt",
    "ArtifactTombstoneRequest",
    "EVIDENCE_SCHEMA_VERSION",
    "ensure_artifact_metadata_schema",
    "get_artifact_metadata",
    "load_artifact_metadata_record",
    "normalize_content_ref",
    "register_artifact_metadata",
    "tombstone_artifact_metadata",
    "tombstone_artifact_metadata_in_transaction",
]
