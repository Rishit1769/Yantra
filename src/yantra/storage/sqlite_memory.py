"""Host-owned durable SQLite memory write transaction (§14.2-§14.5).

Scope
-----
This module wires *only the durable write* of one already-admitted retained-memory
record to migration 5. It creates the metadata row, the bounded content snippet
and the deterministic keyword index in one ordinary writer command, so the three
tables become visible together or not at all. No read, ranking, hydration,
retrieval, tombstone enforcement, backup or restore path is implemented here, and
``PersistenceCapabilities.keyword_search`` stays false until the separately
reviewed retrieval and restore units are verified.

Trust boundary
--------------
* The authenticated ``Principal`` is supplied by the host at view construction
  and is the only source of owner and tenant; a write cannot accept or override
  either.
* The trusted clock and the live policy/retention authorization are bound once
  by the host at :meth:`yantra.storage.sqlite.SQLiteStorage.open` and sampled
  *inside* the writer command, on the writer thread, only after
  ``BEGIN IMMEDIATE`` has been obtained. A caller cannot install its own policy
  version, clock or ``RetentionAuthority``, and a record's own consent flag is
  still only a claim that the host authority must independently approve.
* Admission is re-evaluated against that sampled authority before any row is
  written. A denied, expired, stale-policy or unauthorized record writes
  nothing.
* The caller supplies the admitted ``MemoryRecord`` and its bounded text. The
  text must match the contract snippet bounds, and its UTF-8 bytes and SHA-256
  digest are derived here rather than trusted from the caller. A separate
  host-bound ``MemoryPayloadAuthority`` must then independently approve that
  exact record digest, snippet SHA-256 and byte length; the record's opaque
  ``PayloadRef`` size and any optional source lineage digest are never used as
  the snippet digest. Missing, refusing or raising payload authorization fails
  the write closed.

Retry and tombstone rules
-------------------------
* The same record and exact content replay deterministically: the second write
  observes the committed row and returns a receipt with ``created=False``.
* A different record digest or different content for an existing memory id is a
  conflict; nothing is overwritten.
* A memory id recorded in ``memory_tombstone`` or a row in state ``tombstoned``
  can never be reused or revived.
* One bounded immediate transaction covers every check and insert, so a failure
  leaves no partial metadata, content or keyword rows.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Protocol, TypeVar, cast
from uuid import UUID

from yantra.core.errors import StorageError
from yantra.core.identity import Principal
from yantra.memory.admission import (
    MemoryDecision,
    RetentionAuthority,
    admit_memory_write,
)
from yantra.memory.contracts import MAX_RETENTION_DAYS, MemoryRecord
from yantra.memory.tokenizer import bounded_keyword_tokens
from yantra.storage.sqlite_memory_schema import (
    MAX_MEMORY_SNIPPET_BYTES,
    MAX_MEMORY_SNIPPET_CHARS,
    MAX_MEMORY_TOKEN_CHARS,
)

#: Hard ceiling on one record's distinct keyword tokens; only admitted content
#: is tokenized and an over-long document keeps the lexicographically first set.
MAX_MEMORY_KEYWORD_TOKENS: Final = 512

_ResultT = TypeVar("_ResultT")


# ---------------------------------------------------------------------------
# Errors.
# ---------------------------------------------------------------------------


class SQLiteMemoryError(StorageError):
    """Base class for durable memory write failures."""

    code = "sqlite_memory_error"


class MemoryWriteUnavailableError(SQLiteMemoryError):
    """The host did not bind the clock and retention authority for this store."""

    code = "memory_write_unavailable"


class MemoryWriteInvalidRequest(SQLiteMemoryError):
    """The record identity or bounded payload is structurally invalid."""

    code = "memory_write_invalid_request"


class MemoryWriteDenied(SQLiteMemoryError):
    """Admission refused the exact record; no row was written."""

    code = "memory_write_denied"

    def __init__(self, decision: MemoryDecision) -> None:
        self.decision = decision
        reasons = ",".join(reason.value for reason in decision.reasons)
        super().__init__(f"memory write denied: {reasons}")


class MemoryWriteConflict(SQLiteMemoryError):
    """The memory id is already retained, tombstoned or replayed differently."""

    code = "memory_write_conflict"


class MemoryPayloadDenied(SQLiteMemoryError):
    """The host payload authority refused the exact record digest and snippet."""

    code = "memory_payload_denied"


# ---------------------------------------------------------------------------
# Host seams.
# ---------------------------------------------------------------------------


class MemoryClockSource(Protocol):
    """Host-owned source of the trusted time for memory writes.

    ``now`` must be local and bounded: it reads process state only and performs
    no I/O, because the composition samples it on the writer thread inside one
    writer command. It is supplied once at ``SQLiteStorage.open``.
    """

    def now(self) -> datetime:
        """Return the current host-trusted, timezone-aware time."""
        ...


@dataclass(frozen=True, slots=True)
class MemoryWriteAuthority:
    """One sampled, trusted authorisation for a single durable write."""

    current_policy_version: int
    retention_authority: RetentionAuthority
    max_retention_days: int = MAX_RETENTION_DAYS


class MemoryWriteAuthoritySource(Protocol):
    """Host-owned source of the live policy and retention authorization."""

    def sample(self) -> MemoryWriteAuthority:
        """Return the current trusted authority for one write transaction."""
        ...


class MemoryWriter(Protocol):
    """The subset of the SQLite engine the memory writer needs."""

    async def submit_write(
        self,
        operation: Callable[[sqlite3.Connection], _ResultT],
        *,
        demand_bytes: int | None = None,
    ) -> _ResultT:
        """Run one ordinary writer command."""
        ...


@dataclass(frozen=True, slots=True)
class MemoryPayloadAuthorization:
    """Exact evidence the host must independently approve for one content write.

    ``record_digest`` is the admitted record's own metadata digest.
    ``content_sha256`` and ``content_bytes`` are derived from the exact UTF-8
    bytes of the snippet that will be retained, not from the record's separate
    opaque ``PayloadRef`` size and not from any optional source lineage digest.
    """

    record_digest: str
    content_sha256: str
    content_bytes: int


class MemoryPayloadAuthority(Protocol):
    """Host-owned authorization of the exact snippet bytes for one write.

    The host binds one implementation at ``SQLiteStorage.open``. ``authorize_payload``
    runs on the writer thread while the write transaction is already held, so it
    must be a bounded, local decision: no I/O, no blocking and no SQLite query
    through the writer connection. It must return exactly ``True``; any other
    return value, an exception or a missing authority fails the write closed.
    """

    def authorize_payload(self, evidence: MemoryPayloadAuthorization) -> bool:
        """Return ``True`` only for the exact record digest and snippet bytes."""
        ...


# ---------------------------------------------------------------------------
# Public result.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MemoryWriteReceipt:
    """Committed write evidence; contains no content and no raw payload."""

    memory_id: UUID
    owner_id: UUID
    tenant_id: UUID
    record_digest: str
    content_sha256: str
    content_bytes: int
    keyword_tokens: int
    created_at: datetime
    expiry: datetime
    created: bool


# ---------------------------------------------------------------------------
# Internal helpers.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _BoundContent:
    text: str
    encoded: bytes
    sha256: str


def _utc_text(value: datetime) -> str:
    """Encode one aware timestamp in UTC ISO form."""
    return value.astimezone(UTC).isoformat()


def _json_list(values: tuple[str, ...]) -> str:
    """Encode a bounded tuple of references without reordering it."""
    return json.dumps(list(values), ensure_ascii=False, separators=(",", ":"))


def _require_record(value: object) -> MemoryRecord:
    if not isinstance(value, MemoryRecord):
        raise MemoryWriteInvalidRequest("record must be a validated MemoryRecord")
    return value


def _bind_content(text: object) -> _BoundContent:
    """Bind one bounded snippet to its exact bytes and digest."""
    if not isinstance(text, str):
        raise MemoryWriteInvalidRequest("content must be a string")
    if not text:
        raise MemoryWriteInvalidRequest("content must be non-empty")
    if len(text) > MAX_MEMORY_SNIPPET_CHARS:
        raise MemoryWriteInvalidRequest("content exceeds the snippet character bound")
    try:
        encoded = text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise MemoryWriteInvalidRequest("content must be valid UTF-8") from exc
    if not 1 <= len(encoded) <= MAX_MEMORY_SNIPPET_BYTES:
        raise MemoryWriteInvalidRequest("content exceeds the snippet byte bound")
    return _BoundContent(
        text=text,
        encoded=encoded,
        sha256=hashlib.sha256(encoded).hexdigest(),
    )


@contextmanager
def _immediate_transaction(
    connection: sqlite3.Connection, context: str
) -> Generator[None, None, None]:
    """One bounded write transaction; any failure rolls back every change."""
    if connection.in_transaction:
        raise MemoryWriteConflict(f"{context} requires an idle connection")
    try:
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        raise MemoryWriteConflict("memory write lock is unavailable") from None
    try:
        yield
    except BaseException:
        try:
            connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    else:
        try:
            connection.execute("COMMIT")
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise


# ---------------------------------------------------------------------------
# Principal-bound store.
# ---------------------------------------------------------------------------


class SQLiteMemoryStore:
    """Owner/tenant-bound durable retained-memory writes.

    Every write runs as one ordinary writer command, so it is admitted by the
    same disk-reserve and backpressure gate as any other write and serialises
    with every other write in the store. The clock and live authority are
    sampled inside that command; no per-operation argument can supply either.
    """

    def __init__(
        self,
        engine: MemoryWriter,
        principal: Principal,
        *,
        clock: MemoryClockSource | None,
        authority: MemoryWriteAuthoritySource | None,
        payload_authority: MemoryPayloadAuthority | None = None,
    ) -> None:
        self._engine = engine
        self._principal = principal
        self._clock = clock
        self._authority = authority
        self._payload_authority = payload_authority

    @property
    def principal(self) -> Principal:
        """Return the immutable principal this store was bound to."""
        return self._principal

    @property
    def enabled(self) -> bool:
        """Whether the host bound the trusted clock and both authorizations."""
        return (
            self._clock is not None
            and self._authority is not None
            and self._payload_authority is not None
        )

    async def write(self, record: MemoryRecord, text: str) -> MemoryWriteReceipt:
        """Admit, bind and durably retain one record and its bounded content.

        Returns typed committed evidence. A denied record raises
        :class:`MemoryWriteDenied` with the admission decision and writes
        nothing; a snippet the host payload authority does not independently
        approve raises :class:`MemoryPayloadDenied` and also writes nothing. A
        conflicting or tombstoned id raises :class:`MemoryWriteConflict`.
        Replaying the same record and exact content returns ``created=False``
        and leaves the committed row intact.
        """
        if not self.enabled:
            raise MemoryWriteUnavailableError(
                "no host memory clock and retention authority are configured for this store"
            )
        admitted = _require_record(record)
        content = _bind_content(text)
        return await self._engine.submit_write(
            lambda connection: self._commit(connection, admitted, content)
        )

    def _trusted_now(self) -> datetime:
        clock = self._clock
        if clock is None:
            raise MemoryWriteUnavailableError("no host memory clock is configured for this store")
        value = cast(object, clock.now())
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise MemoryWriteUnavailableError(
                "the host memory clock did not return timezone-aware time"
            )
        return value.astimezone(UTC)

    def _sample_authority(self) -> MemoryWriteAuthority:
        source = self._authority
        if source is None:
            raise MemoryWriteUnavailableError(
                "no host memory retention authority is configured for this store"
            )
        value = cast(object, source.sample())
        if not isinstance(value, MemoryWriteAuthority):
            raise MemoryWriteUnavailableError(
                "the host memory authority source returned an invalid sample"
            )
        policy_version = cast(object, value.current_policy_version)
        if (
            isinstance(policy_version, bool)
            or not isinstance(policy_version, int)
            or policy_version < 1
        ):
            raise MemoryWriteUnavailableError(
                "the live memory policy version is not a positive integer"
            )
        retention_days = cast(object, value.max_retention_days)
        if (
            isinstance(retention_days, bool)
            or not isinstance(retention_days, int)
            or retention_days < 1
        ):
            raise MemoryWriteUnavailableError(
                "the memory retention bound is not a positive integer"
            )
        if cast(object, value.retention_authority) is None:
            raise MemoryWriteUnavailableError("the host memory authority sample has no authorizer")
        return value

    def _authorize_payload(self, record: MemoryRecord, content: _BoundContent) -> None:
        """Require independent host approval of the exact retained snippet."""
        source = self._payload_authority
        if source is None:
            raise MemoryWriteUnavailableError(
                "no host memory payload authority is configured for this store"
            )
        evidence = MemoryPayloadAuthorization(
            record_digest=record.digest,
            content_sha256=content.sha256,
            content_bytes=len(content.encoded),
        )
        try:
            approved = cast(object, source.authorize_payload(evidence))
        except Exception:
            raise MemoryWriteUnavailableError("host memory payload authorization failed") from None
        if approved is not True:
            raise MemoryPayloadDenied(
                "the host payload authority refused the exact record digest and snippet"
            )

    def _commit(
        self,
        connection: sqlite3.Connection,
        record: MemoryRecord,
        content: _BoundContent,
    ) -> MemoryWriteReceipt:
        expiry = record.expiry
        owner_id = record.owner_id
        tenant_id = record.tenant_id
        memory_id = record.memory_id
        digest = record.digest

        with _immediate_transaction(connection, "retaining memory"):
            # The trusted clock and live authority are sampled only once the
            # write lock is held, so waiting behind another writer cannot leave
            # this write admitted on stale time or a stale policy version.
            now = self._trusted_now()
            authority = self._sample_authority()
            decision = admit_memory_write(
                record,
                principal=self._principal,
                current_policy_version=authority.current_policy_version,
                now=now,
                authority=authority.retention_authority,
                max_retention_days=authority.max_retention_days,
            )
            if not decision.allowed:
                raise MemoryWriteDenied(decision)

            if expiry is None:
                # Admission refuses a missing expiry; this is an unreachable guard.
                raise MemoryWriteInvalidRequest("an admitted record must carry an expiry")
            retained_expiry = expiry

            # Separately authorize the exact record digest and the actual
            # snippet bytes before any row is written or tokenized.
            self._authorize_payload(record, content)

            # Only admitted, authorized content is tokenized, within frozen bounds.
            tokens = bounded_keyword_tokens(
                content.text,
                max_tokens=MAX_MEMORY_KEYWORD_TOKENS,
                max_token_chars=MAX_MEMORY_TOKEN_CHARS,
            )

            if (
                connection.execute(
                    "SELECT 1 FROM memory_tombstone "
                    "WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?",
                    (str(owner_id), str(tenant_id), str(memory_id)),
                ).fetchone()
                is not None
            ):
                raise MemoryWriteConflict("memory_id was revoked and cannot be reused")

            existing = connection.execute(
                "SELECT tenant_id, state, record_digest FROM memory_record "
                "WHERE owner_id = ? AND memory_id = ?",
                (str(owner_id), str(memory_id)),
            ).fetchone()
            if existing is not None:
                stored_tenant, stored_state, stored_digest = (
                    str(existing[0]),
                    str(existing[1]),
                    str(existing[2]),
                )
                if stored_tenant != str(tenant_id):
                    raise MemoryWriteConflict("memory_id is retained under another tenant")
                if stored_state != "active":
                    raise MemoryWriteConflict("memory_id is tombstoned and cannot be revived")
                if stored_digest != digest:
                    raise MemoryWriteConflict("memory_id is retained with different metadata")
                stored_content = connection.execute(
                    "SELECT content_sha256, content_bytes, content_text FROM memory_content "
                    "WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?",
                    (str(owner_id), str(tenant_id), str(memory_id)),
                ).fetchone()
                if stored_content is None:
                    raise MemoryWriteConflict("retained memory content evidence is missing")
                if (
                    str(stored_content[0]) != content.sha256
                    or int(stored_content[1]) != len(content.encoded)
                    or str(stored_content[2]) != content.text
                ):
                    raise MemoryWriteConflict("memory_id is retained with different content")
                return MemoryWriteReceipt(
                    memory_id=memory_id,
                    owner_id=owner_id,
                    tenant_id=tenant_id,
                    record_digest=digest,
                    content_sha256=content.sha256,
                    content_bytes=len(content.encoded),
                    keyword_tokens=len(tokens),
                    created_at=record.created_at,
                    expiry=retained_expiry,
                    created=False,
                )

            self._insert_record(connection, record, digest)
            connection.execute(
                "INSERT INTO memory_content "
                "(owner_id, tenant_id, memory_id, content_text, content_bytes, content_sha256) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    str(owner_id),
                    str(tenant_id),
                    str(memory_id),
                    content.text,
                    len(content.encoded),
                    content.sha256,
                ),
            )
            connection.executemany(
                "INSERT INTO memory_keyword (owner_id, tenant_id, memory_id, token) "
                "VALUES (?, ?, ?, ?)",
                [(str(owner_id), str(tenant_id), str(memory_id), token) for token in tokens],
            )
            return MemoryWriteReceipt(
                memory_id=memory_id,
                owner_id=owner_id,
                tenant_id=tenant_id,
                record_digest=digest,
                content_sha256=content.sha256,
                content_bytes=len(content.encoded),
                keyword_tokens=len(tokens),
                created_at=record.created_at,
                expiry=retained_expiry,
                created=True,
            )

    @staticmethod
    def _insert_record(
        connection: sqlite3.Connection,
        record: MemoryRecord,
        digest: str,
    ) -> None:
        content_ref = record.content_ref
        provenance = record.provenance
        connection.execute(
            """
            INSERT INTO memory_record (
                owner_id, tenant_id, memory_id, kind, content_ref, content_version,
                content_size, content_media_type, content_lineage_id, source_refs,
                created_at, updated_at, expiry, sensitivity, confidence,
                retention_consent, retention_policy_ref, retention_policy_version,
                record_digest, embedding_ref, embedding_model, provenance_owner_id,
                provenance_account_id, provenance_source_kind, provenance_source_ref,
                provenance_source_version, provenance_classification,
                provider_policy_version, purposes, destinations, provenance_expires_at,
                provenance_content_digest, deletion_dependency_ids, state,
                tombstoned_at, tombstone_reason
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL, NULL
            )
            """,
            (
                str(record.owner_id),
                str(record.tenant_id),
                str(record.memory_id),
                record.kind.value,
                content_ref.ref,
                content_ref.version,
                content_ref.size,
                content_ref.media_type,
                content_ref.lineage_id,
                _json_list(record.source_refs),
                _utc_text(record.created_at),
                _utc_text(record.updated_at),
                _utc_text(record.expiry) if record.expiry is not None else None,
                record.sensitivity.value,
                record.confidence,
                record.retention_policy.consent.value,
                record.retention_policy.policy_ref,
                record.retention_policy.policy_version,
                digest,
                record.embedding_ref,
                record.embedding_model,
                str(provenance.owner_id),
                provenance.account_id,
                provenance.source_kind.value,
                provenance.source_ref,
                provenance.source_version,
                provenance.classification.value,
                provenance.provider_policy_version,
                _json_list(provenance.purposes),
                _json_list(provenance.destinations),
                _utc_text(provenance.expires_at) if provenance.expires_at is not None else None,
                provenance.content_digest,
                _json_list(provenance.deletion_dependency_ids),
            ),
        )


__all__ = [
    "MAX_MEMORY_KEYWORD_TOKENS",
    "MemoryClockSource",
    "MemoryPayloadAuthorization",
    "MemoryPayloadAuthority",
    "MemoryPayloadDenied",
    "MemoryWriteAuthority",
    "MemoryWriteAuthoritySource",
    "MemoryWriteConflict",
    "MemoryWriteDenied",
    "MemoryWriteInvalidRequest",
    "MemoryWriteReceipt",
    "MemoryWriteUnavailableError",
    "MemoryWriter",
    "SQLiteMemoryError",
    "SQLiteMemoryStore",
]
