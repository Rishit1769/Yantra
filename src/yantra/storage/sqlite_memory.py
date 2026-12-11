"""Host-owned durable SQLite memory write transaction (§14.2-§14.5).

Scope
-----
This module wires the durable *write* of one already-admitted retained-memory
record to migration 5, plus a *private* keyword candidate selector over the
same tables. The write creates the metadata row, the bounded content snippet
and the deterministic keyword index in one ordinary writer command, so the
three tables become visible together or not at all. The candidate selector runs
one bounded statement on the shared reader pool and returns only minimal
metadata — never snippets — for a later, separately reviewed hydration unit. The
store also invalidates one exact record: a current host deletion authority is
sampled under the write lock, and the tombstone, cleared embedding references,
removed keyword and content rows and one scope-epoch increment commit
atomically. No hydration, serving, ranking-for-hits, restore or backup path is
implemented here, and ``PersistenceCapabilities.keyword_search`` stays false
until the retrieval and restore units are verified.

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
import re
import sqlite3
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Protocol, TypeVar, cast, runtime_checkable
from uuid import UUID

from yantra.core.errors import StorageError
from yantra.core.identity import Principal
from yantra.memory.admission import (
    MemoryDecision,
    RetentionAuthority,
    ScopeAuthority,
    admit_memory_query,
    admit_memory_write,
)
from yantra.memory.contracts import (
    MAX_RETENTION_DAYS,
    MemoryKind,
    MemoryQuery,
    MemoryRecord,
    MemoryScopeGrant,
)
from yantra.memory.tokenizer import bounded_keyword_tokens
from yantra.storage.sqlite_memory_schema import (
    MAX_MEMORY_SNIPPET_BYTES,
    MAX_MEMORY_SNIPPET_CHARS,
    MAX_MEMORY_TOKEN_CHARS,
    MAX_MEMORY_TOMBSTONE_REASON_CHARS,
)

#: Hard ceiling on one record's distinct keyword tokens; only admitted content
#: is tokenized and an over-long document keeps the lexicographically first set.
MAX_MEMORY_KEYWORD_TOKENS: Final = 512

#: Hard ceiling on the distinct query terms used for one candidate lookup. The
#: lexicographically first terms are sampled, so two equal queries always issue
#: the same bounded statement.
MAX_CANDIDATE_TERMS: Final = 64

#: Hard ceiling on candidate rows returned by one lookup (the result cap).
MAX_MEMORY_CANDIDATES: Final = 200

#: Hard ceiling on ``(memory_id, token)`` index hits sampled *before* the
#: expensive record join, eligibility filter and ranking (the working bound).
#: The sample is the lexicographically first pairs ordered by
#: ``memory_id ASC, token ASC``, so it is deterministic and independent of the
#: result cap; it may underfill the result cap when many records match.
MAX_CANDIDATE_SAMPLE: Final = 512

#: Bounded deletion declaration patterns; the schema caps a tombstone reason at
#: 64 characters, and evidence is an opaque lower-case hexadecimal digest.
_INVALIDATION_REASON_RE: Final = re.compile(
    rf"^[a-z][a-z0-9_.:-]{{0,{MAX_MEMORY_TOMBSTONE_REASON_CHARS - 1}}}$"
)
_EVIDENCE_DIGEST_RE: Final = re.compile(r"^[0-9a-f]{32,128}$")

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


class MemoryReadUnavailableError(SQLiteMemoryError):
    """The host did not bind the trusted clock and query authority for reads."""

    code = "memory_read_unavailable"


class MemoryCandidateQueryError(SQLiteMemoryError):
    """A candidate lookup request or stored candidate row is not readable."""

    code = "memory_candidate_query_error"


class MemoryInvalidationUnavailableError(SQLiteMemoryError):
    """The host did not bind the trusted clock and deletion authority."""

    code = "memory_invalidation_unavailable"


class MemoryInvalidationInvalidRequest(SQLiteMemoryError):
    """The invalidation identity, reason or evidence digest is malformed."""

    code = "memory_invalidation_invalid_request"


class MemoryInvalidationDenied(SQLiteMemoryError):
    """No active record matched, or the host authority refused the deletion."""

    code = "memory_invalidation_denied"


class MemoryInvalidationConflict(SQLiteMemoryError):
    """The id is not active or was already invalidated with other evidence."""

    code = "memory_invalidation_conflict"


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


@dataclass(frozen=True, slots=True)
class MemoryQueryAuthority:
    """One sampled, trusted authorization for a single candidate lookup."""

    current_policy_version: int
    scope_authority: ScopeAuthority | None


class MemoryQueryAuthoritySource(Protocol):
    """Host-owned source of the live policy and scope authorization for reads.

    ``sample`` must be local and bounded and is invoked on the reader thread
    inside one candidate lookup. It is supplied once at ``SQLiteStorage.open``;
    a caller can never supply a clock, policy version, grant or authority.
    """

    def sample(self) -> MemoryQueryAuthority:
        """Return the current trusted query authority for one lookup."""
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


class MemoryReader(Protocol):
    """The subset of the SQLite engine the candidate reader needs."""

    async def submit_read(self, operation: Callable[[sqlite3.Connection], _ResultT]) -> _ResultT:
        """Run one bounded read on the shared reader pool."""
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


@dataclass(frozen=True, slots=True)
class MemoryInvalidationEvidence:
    """Exact evidence the host must independently approve for one invalidation.

    ``owner_id``/``tenant_id`` come from the bound ``Principal`` and
    ``memory_id`` plus ``record_digest`` from the committed record row, all read
    inside the writer transaction; the caller supplies only the bounded
    ``reason`` and ``evidence_digest``. The authority therefore approves one
    exact record in one exact scope for one exact deletion declaration, and a
    caller can never widen or redirect it.
    """

    owner_id: UUID
    tenant_id: UUID
    memory_id: UUID
    record_digest: str
    reason: str
    evidence_digest: str


@runtime_checkable
class MemoryInvalidationAuthority(Protocol):
    """Host-owned, current authorization of one exact retained-memory deletion.

    The host binds a source at ``SQLiteStorage.open``; the authority is sampled
    on the writer thread only after ``BEGIN IMMEDIATE`` is held, so a consent
    revoked between write and deletion is observed. ``authorize_deletion`` must
    be a bounded, local decision (no I/O and no SQLite call through the writer
    connection) and must return exactly ``True``; any other value, an exception
    or a missing authority fails the invalidation closed.
    """

    def authorize_deletion(self, evidence: MemoryInvalidationEvidence) -> bool:
        """Return ``True`` only for the exact scope, record, reason and evidence."""
        ...


class MemoryInvalidationAuthoritySource(Protocol):
    """Host-owned source of the current deletion authority.

    ``sample`` is local and bounded and is invoked on the writer thread inside
    one invalidation command, after the write lock is held.
    """

    def sample(self) -> MemoryInvalidationAuthority:
        """Return the current trusted deletion authority for one invalidation."""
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


@dataclass(frozen=True, slots=True)
class MemoryInvalidationReceipt:
    """Committed invalidation evidence; contains no content and no payload."""

    memory_id: UUID
    owner_id: UUID
    tenant_id: UUID
    reason: str
    evidence_digest: str
    tombstoned_at: datetime
    epoch: int
    created: bool


@dataclass(frozen=True, slots=True)
class MemoryCandidate:
    """Minimal metadata for one indexed candidate; never content or a snippet."""

    memory_id: UUID
    kind: MemoryKind
    confidence: float
    created_at: datetime
    updated_at: datetime
    expiry: datetime
    match_count: int


@dataclass(frozen=True, slots=True)
class MemoryCandidateSelection:
    """Typed candidate outcome; a denial always carries no candidate rows."""

    decision: MemoryDecision
    candidates: tuple[MemoryCandidate, ...] = ()
    terms_used: int = 0
    truncated: bool = False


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


def _require_invalidation_id(value: object) -> UUID:
    if not isinstance(value, UUID):
        raise MemoryInvalidationInvalidRequest("memory_id must be a UUID")
    return value


def _require_invalidation_reason(value: object) -> str:
    """Accept only a bounded, lower-case deletion reason label."""
    if not isinstance(value, str) or not _INVALIDATION_REASON_RE.fullmatch(value):
        raise MemoryInvalidationInvalidRequest("reason must be a bounded deletion label")
    return value


def _require_evidence_digest(value: object) -> str:
    """Accept only a bounded lower-case hexadecimal evidence digest."""
    if not isinstance(value, str) or not _EVIDENCE_DIGEST_RE.fullmatch(value):
        raise MemoryInvalidationInvalidRequest("evidence_digest must be a bounded hex digest")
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


def _candidate_statement(
    *,
    term_count: int,
    kind_count: int,
    scope_count: int,
    has_start: bool,
    has_end: bool,
) -> str:
    """Build the one bounded candidate statement for the given filter shape.

    Only placeholders are emitted; every value is a bound parameter. The record
    snippet table is never joined or selected.

    Bounding is two-stage. The inner subquery samples at most
    :data:`MAX_CANDIDATE_SAMPLE` ``(memory_id, token)`` hits from the scoped
    keyword index in deterministic ``memory_id ASC, token ASC`` order, so the
    later join, eligibility filter and grouping can never rank an unbounded
    matching corpus. The outer ``LIMIT`` is the distinct result cap applied
    after grouping; because the sample is a strict prefix, a large corpus can
    still underfill that cap, and a record straddling the sample edge counts
    only the hits that were sampled.
    """
    if term_count < 1 or kind_count < 1 or scope_count < 0:
        raise ValueError("candidate statement bounds are invalid")
    term_placeholders = ", ".join("?" for _ in range(term_count))
    kind_placeholders = ", ".join("?" for _ in range(kind_count))
    conditions = [
        "r.retention_policy_ref = ?",
        "r.retention_policy_version = ?",
        "r.provider_policy_version = ?",
        "r.state = 'active'",
        "r.expiry IS NOT NULL",
        "r.expiry > ?",
        "(r.provenance_expires_at IS NULL OR r.provenance_expires_at > ?)",
        f"r.kind IN ({kind_placeholders})",
    ]
    if has_start:
        conditions.append("r.updated_at >= ?")
    if has_end:
        conditions.append("r.updated_at <= ?")
    if scope_count:
        scope_placeholders = ", ".join("?" for _ in range(scope_count))
        conditions.append(
            "EXISTS (SELECT 1 FROM json_each(r.source_refs) AS s "
            f"WHERE s.value IN ({scope_placeholders}))"
        )
    conditions.append(
        "NOT EXISTS (SELECT 1 FROM memory_tombstone AS t "
        "WHERE t.owner_id = r.owner_id AND t.tenant_id = r.tenant_id "
        "AND t.memory_id = r.memory_id)"
    )
    where = "\n  AND ".join(conditions)
    return (
        "SELECT r.memory_id, r.kind, r.confidence, r.created_at, r.updated_at, "
        "r.expiry, COUNT(*) AS match_count\n"
        "FROM (\n"
        "  SELECT k.memory_id AS memory_id, k.token AS token\n"
        "  FROM memory_keyword AS k INDEXED BY memory_keyword_lookup\n"
        "  WHERE k.owner_id = ? AND k.tenant_id = ?\n"
        f"    AND k.token IN ({term_placeholders})\n"
        "  ORDER BY k.memory_id ASC, k.token ASC\n"
        "  LIMIT ?\n"
        ") AS s\n"
        "JOIN memory_record AS r\n"
        "  ON r.owner_id = ? AND r.tenant_id = ? AND r.memory_id = s.memory_id\n"
        f"WHERE {where}\n"
        "GROUP BY s.memory_id\n"
        "ORDER BY match_count DESC, r.updated_at DESC, r.memory_id ASC\n"
        "LIMIT ?"
    )


def _candidate_from_row(row: tuple[object, ...]) -> MemoryCandidate:
    """Parse one stored candidate row, failing closed on unreadable evidence."""
    try:
        memory_id = UUID(str(row[0]))
        kind = MemoryKind(str(row[1]))
        confidence = float(cast(float, row[2]))
        created_at = datetime.fromisoformat(str(row[3]))
        updated_at = datetime.fromisoformat(str(row[4]))
        expiry = datetime.fromisoformat(str(row[5]))
        match_count = int(cast(int, row[6]))
    except (IndexError, TypeError, ValueError) as exc:
        raise MemoryCandidateQueryError("stored candidate metadata is not readable") from exc
    if not 0.0 <= confidence <= 1.0 or match_count < 1:
        raise MemoryCandidateQueryError("stored candidate metadata is out of bounds")
    if created_at.tzinfo is None or updated_at.tzinfo is None or expiry.tzinfo is None:
        raise MemoryCandidateQueryError("stored candidate timestamps are not timezone-aware")
    return MemoryCandidate(
        memory_id=memory_id,
        kind=kind,
        confidence=confidence,
        created_at=created_at,
        updated_at=updated_at,
        expiry=expiry,
        match_count=match_count,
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
        deletion_authority: MemoryInvalidationAuthoritySource | None = None,
    ) -> None:
        self._engine = engine
        self._principal = principal
        self._clock = clock
        self._authority = authority
        self._payload_authority = payload_authority
        self._deletion_authority = deletion_authority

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

    @property
    def invalidation_enabled(self) -> bool:
        """Whether the host bound the trusted clock and deletion authority."""
        return self._clock is not None and self._deletion_authority is not None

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

    async def invalidate(
        self,
        memory_id: UUID,
        *,
        reason: str,
        evidence_digest: str,
    ) -> MemoryInvalidationReceipt:
        """Atomically tombstone one exact retained record under the current policy.

        The trusted clock and the host deletion authority are sampled only after
        ``BEGIN IMMEDIATE`` is held. The authority receives the bound principal's
        exact owner/tenant, the committed record's own digest and the caller's
        bounded reason/evidence; it approves or refuses the deletion as a whole.
        On approval the record is marked ``tombstoned``, its embedding references
        are cleared, its keyword and content rows are deleted, the scope epoch is
        incremented and minimal tombstone evidence is appended in the same
        transaction. Replaying the exact same reason and evidence returns
        ``created=False``; a different declaration for an already-invalidated id
        raises :class:`MemoryInvalidationConflict`. A foreign, unknown, inactive
        or unauthorized record is refused and nothing changes.
        """
        if not self.invalidation_enabled:
            raise MemoryInvalidationUnavailableError(
                "no host memory clock and deletion authority are configured for this store"
            )
        identity = _require_invalidation_id(memory_id)
        declared_reason = _require_invalidation_reason(reason)
        declared_evidence = _require_evidence_digest(evidence_digest)
        return await self._engine.submit_write(
            lambda connection: self._invalidate(
                connection, identity, declared_reason, declared_evidence
            )
        )

    def _sample_deletion_authority(self) -> MemoryInvalidationAuthority:
        source = self._deletion_authority
        if source is None:
            raise MemoryInvalidationUnavailableError(
                "no host memory deletion authority is configured for this store"
            )
        try:
            value = cast(object, source.sample())
        except Exception:
            raise MemoryInvalidationUnavailableError(
                "host memory deletion authority sampling failed"
            ) from None
        if not isinstance(value, MemoryInvalidationAuthority):
            raise MemoryInvalidationUnavailableError(
                "the host memory deletion authority source returned an invalid sample"
            )
        return value

    def _authorize_deletion(
        self,
        authority: MemoryInvalidationAuthority,
        evidence: MemoryInvalidationEvidence,
    ) -> None:
        try:
            approved = cast(object, authority.authorize_deletion(evidence))
        except Exception:
            raise MemoryInvalidationUnavailableError(
                "host memory deletion authorization failed"
            ) from None
        if approved is not True:
            raise MemoryInvalidationDenied(
                "the host deletion authority refused the exact record and reason"
            )

    def _invalidate(
        self,
        connection: sqlite3.Connection,
        memory_id: UUID,
        reason: str,
        evidence_digest: str,
    ) -> MemoryInvalidationReceipt:
        owner_id = self._principal.owner_id
        tenant_id = self._principal.tenant_id
        owner = str(owner_id)
        tenant = str(tenant_id)
        identity = str(memory_id)

        with _immediate_transaction(connection, "invalidating memory"):
            # Time and current deletion consent are sampled only while the write
            # lock is held, so a revocation racing this deletion is observed.
            now = self._trusted_now()
            authority = self._sample_deletion_authority()

            existing = connection.execute(
                "SELECT tombstoned_at, reason, evidence_digest, source_epoch "
                "FROM memory_tombstone "
                "WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?",
                (owner, tenant, identity),
            ).fetchone()
            record_row = connection.execute(
                "SELECT record_digest, state FROM memory_record "
                "WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?",
                (owner, tenant, identity),
            ).fetchone()

            if record_row is None:
                raise MemoryInvalidationDenied(
                    "no retained record matches this principal and memory id"
                )
            self._authorize_deletion(
                authority,
                MemoryInvalidationEvidence(
                    owner_id=owner_id,
                    tenant_id=tenant_id,
                    memory_id=memory_id,
                    record_digest=str(record_row[0]),
                    reason=reason,
                    evidence_digest=evidence_digest,
                ),
            )

            if existing is not None:
                stored_reason = str(existing[1])
                stored_evidence = str(existing[2])
                if stored_reason != reason or stored_evidence != evidence_digest:
                    raise MemoryInvalidationConflict(
                        "memory_id was already invalidated with different evidence"
                    )
                return MemoryInvalidationReceipt(
                    memory_id=memory_id,
                    owner_id=owner_id,
                    tenant_id=tenant_id,
                    reason=stored_reason,
                    evidence_digest=stored_evidence,
                    tombstoned_at=datetime.fromisoformat(str(existing[0])),
                    epoch=int(cast(int, existing[3])),
                    created=False,
                )

            if str(record_row[1]) != "active":
                raise MemoryInvalidationConflict("memory_id is not active")

            now_text = _utc_text(now)
            # The scope epoch is monotonic per owner/tenant and is bumped in the
            # same transaction as the tombstone and revocation.
            advanced = connection.execute(
                "INSERT INTO memory_epoch (owner_id, tenant_id, epoch, updated_at) "
                "VALUES (?, ?, 1, ?) "
                "ON CONFLICT(owner_id, tenant_id) DO UPDATE SET "
                "epoch = memory_epoch.epoch + 1, updated_at = excluded.updated_at "
                "WHERE typeof(memory_epoch.epoch) = 'integer' AND memory_epoch.epoch < ?",
                (owner, tenant, now_text, 2**63 - 1),
            )
            if advanced.rowcount != 1:
                raise MemoryInvalidationConflict("scope epoch cannot advance")
            epoch_row = connection.execute(
                "SELECT epoch FROM memory_epoch WHERE owner_id = ? AND tenant_id = ?",
                (owner, tenant),
            ).fetchone()
            if epoch_row is None:
                raise MemoryInvalidationConflict("scope epoch could not be read back")
            epoch = int(cast(int, epoch_row[0]))

            updated = connection.execute(
                "UPDATE memory_record SET state = 'tombstoned', tombstoned_at = ?, "
                "tombstone_reason = ?, embedding_ref = NULL, embedding_model = NULL "
                "WHERE owner_id = ? AND tenant_id = ? AND memory_id = ? AND state = 'active'",
                (now_text, reason, owner, tenant, identity),
            )
            if updated.rowcount != 1:
                raise MemoryInvalidationConflict("record state changed during invalidation")
            connection.execute(
                "DELETE FROM memory_keyword WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?",
                (owner, tenant, identity),
            )
            connection.execute(
                "DELETE FROM memory_content WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?",
                (owner, tenant, identity),
            )
            connection.execute(
                "INSERT INTO memory_tombstone "
                "(owner_id, tenant_id, memory_id, tombstoned_at, reason, "
                "evidence_digest, source_epoch) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (owner, tenant, identity, now_text, reason, evidence_digest, epoch),
            )
            return MemoryInvalidationReceipt(
                memory_id=memory_id,
                owner_id=owner_id,
                tenant_id=tenant_id,
                reason=reason,
                evidence_digest=evidence_digest,
                tombstoned_at=now,
                epoch=epoch,
                created=True,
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


class SQLiteMemoryCandidateReader:
    """Private owner/tenant-scoped keyword candidate selection over migration 5.

    This is *not* a serving or hydration surface. It runs one bounded statement
    on the shared reader pool, using the portable ``memory_keyword_lookup``
    index, and returns only minimal metadata for records a later, separately
    reviewed hydration unit may fetch. Every retained row must match the live
    policy reference and the sampled policy version in both its retention and
    provider provenance columns, so a record retained under a superseded policy
    can never surface — even for an unscoped query. The matching index hits are
    sampled to :data:`MAX_CANDIDATE_SAMPLE` before the record join and ranking,
    which bounds the work independently of the result cap. It never joins or
    selects ``memory_content``, never accepts a caller-supplied clock, policy
    version or scope authority, and never advertises a persistence capability.
    """

    def __init__(
        self,
        engine: MemoryReader,
        principal: Principal,
        *,
        clock: MemoryClockSource | None,
        authority: MemoryQueryAuthoritySource | None,
    ) -> None:
        self._engine = engine
        self._principal = principal
        self._clock = clock
        self._authority = authority

    @property
    def principal(self) -> Principal:
        """Return the immutable principal this reader was bound to."""
        return self._principal

    @property
    def enabled(self) -> bool:
        """Whether the host bound both the trusted clock and query authority."""
        return self._clock is not None and self._authority is not None

    async def select(
        self,
        query: MemoryQuery,
        *,
        scope_grant: MemoryScopeGrant | None = None,
    ) -> MemoryCandidateSelection:
        """Return the bounded, admitted candidate set for one typed query.

        The query is admitted against the host-sampled time, live policy version
        and scope authority inside the reader command; a denial queries nothing.
        """
        if not self.enabled:
            raise MemoryReadUnavailableError(
                "no host memory clock and query authority are configured for this store"
            )
        if not isinstance(cast(object, query), MemoryQuery):
            raise MemoryCandidateQueryError("query must be a validated MemoryQuery")
        if scope_grant is not None and not isinstance(cast(object, scope_grant), MemoryScopeGrant):
            raise MemoryCandidateQueryError("scope_grant must be a validated MemoryScopeGrant")
        return await self._engine.submit_read(
            lambda connection: self._select(connection, query, scope_grant)
        )

    def _trusted_now(self) -> datetime:
        clock = self._clock
        if clock is None:
            raise MemoryReadUnavailableError("no host memory clock is configured for this store")
        value = cast(object, clock.now())
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise MemoryReadUnavailableError(
                "the host memory clock did not return timezone-aware time"
            )
        return value.astimezone(UTC)

    def _sample_authority(self) -> MemoryQueryAuthority:
        source = self._authority
        if source is None:
            raise MemoryReadUnavailableError(
                "no host memory query authority is configured for this store"
            )
        value = cast(object, source.sample())
        if not isinstance(value, MemoryQueryAuthority):
            raise MemoryReadUnavailableError(
                "the host memory query authority source returned an invalid sample"
            )
        policy_version = cast(object, value.current_policy_version)
        if (
            isinstance(policy_version, bool)
            or not isinstance(policy_version, int)
            or policy_version < 1
        ):
            raise MemoryReadUnavailableError(
                "the live memory policy version is not a positive integer"
            )
        return value

    def _select(
        self,
        connection: sqlite3.Connection,
        query: MemoryQuery,
        scope_grant: MemoryScopeGrant | None,
    ) -> MemoryCandidateSelection:
        now = self._trusted_now()
        authority = self._sample_authority()
        decision = admit_memory_query(
            query,
            principal=self._principal,
            current_policy_version=authority.current_policy_version,
            now=now,
            scope_grant=scope_grant,
            authority=authority.scope_authority,
        )
        if not decision.allowed:
            return MemoryCandidateSelection(decision=decision)

        terms = bounded_keyword_tokens(
            query.query,
            max_tokens=MAX_CANDIDATE_TERMS,
            max_token_chars=MAX_MEMORY_TOKEN_CHARS,
        )
        if not terms:
            return MemoryCandidateSelection(decision=decision)

        kinds = tuple(kind.value for kind in query.allowed_kinds)
        time_filter = query.time_filter
        start_text = (
            _utc_text(time_filter.start)
            if time_filter is not None and time_filter.start is not None
            else None
        )
        end_text = (
            _utc_text(time_filter.end)
            if time_filter is not None and time_filter.end is not None
            else None
        )
        scope_refs = tuple(query.scope_refs)
        limit = min(query.max_results, query.token_budget, MAX_MEMORY_CANDIDATES)

        statement = _candidate_statement(
            term_count=len(terms),
            kind_count=len(kinds),
            scope_count=len(scope_refs),
            has_start=start_text is not None,
            has_end=end_text is not None,
        )
        now_text = _utc_text(now)
        policy_version = authority.current_policy_version
        params: list[object] = [
            str(self._principal.owner_id),
            str(self._principal.tenant_id),
            *terms,
            MAX_CANDIDATE_SAMPLE,
            str(self._principal.owner_id),
            str(self._principal.tenant_id),
            self._principal.policy_ref,
            policy_version,
            policy_version,
            now_text,
            now_text,
            *kinds,
        ]
        if start_text is not None:
            params.append(start_text)
        if end_text is not None:
            params.append(end_text)
        params.extend(scope_refs)
        params.append(limit + 1)

        rows = connection.execute(statement, params).fetchall()
        truncated = len(rows) > limit
        candidates = tuple(_candidate_from_row(row) for row in rows[:limit])
        return MemoryCandidateSelection(
            decision=decision,
            candidates=candidates,
            terms_used=len(terms),
            truncated=truncated,
        )


__all__ = [
    "MAX_CANDIDATE_SAMPLE",
    "MAX_CANDIDATE_TERMS",
    "MAX_MEMORY_CANDIDATES",
    "MAX_MEMORY_KEYWORD_TOKENS",
    "MemoryCandidate",
    "MemoryCandidateQueryError",
    "MemoryCandidateSelection",
    "MemoryClockSource",
    "MemoryInvalidationAuthority",
    "MemoryInvalidationAuthoritySource",
    "MemoryInvalidationConflict",
    "MemoryInvalidationDenied",
    "MemoryInvalidationEvidence",
    "MemoryInvalidationInvalidRequest",
    "MemoryInvalidationReceipt",
    "MemoryInvalidationUnavailableError",
    "MemoryPayloadAuthorization",
    "MemoryPayloadAuthority",
    "MemoryPayloadDenied",
    "MemoryQueryAuthority",
    "MemoryQueryAuthoritySource",
    "MemoryReadUnavailableError",
    "MemoryWriteAuthority",
    "MemoryWriteAuthoritySource",
    "MemoryWriteConflict",
    "MemoryWriteDenied",
    "MemoryWriteInvalidRequest",
    "MemoryWriteReceipt",
    "MemoryWriteUnavailableError",
    "MemoryWriter",
    "SQLiteMemoryCandidateReader",
    "SQLiteMemoryError",
    "SQLiteMemoryStore",
]
