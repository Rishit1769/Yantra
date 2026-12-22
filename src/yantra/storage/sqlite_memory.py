"""Host-owned durable SQLite memory write transaction (§14.2-§14.5).

Scope
-----
This module wires the durable *write* of one already-admitted retained-memory
record to migration 5 and the additive covering lookup index to migration 6,
plus a *private* keyword candidate selector over the
same tables and a *private* protected hydrator for one exact selected
candidate. The write creates the metadata row, the bounded content snippet
and the deterministic keyword index in one ordinary writer command, so the
three tables become visible together or not at all. The candidate selector runs
one bounded statement on the shared reader pool and returns only minimal
metadata — never snippets — for the hydrator. The hydrator re-admits the query,
binds the candidate to the exact record digest and scope epoch, requires a
host-bound approval of the exact scope, purpose, destination and lineage before
the content row is read, verifies the snippet's own SHA-256 and byte length,
then rechecks the authority, tombstone ledger and live clock before returning a
bounded snippet. The store also invalidates one exact record: a current host
deletion authority is sampled under the write lock, and the tombstone, cleared
embedding references, removed keyword and content rows and one scope-epoch
increment commit atomically. No serving, ranking-for-hits, restore or backup
path is implemented here, and ``PersistenceCapabilities.keyword_search`` stays
false until the retrieval and restore units are verified.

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
import heapq
import itertools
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
from yantra.core.lineage import (
    MAX_DEPENDENCIES,
    MAX_DESTINATIONS,
    MAX_PURPOSES,
    Classification,
    DisclosureSurface,
    Lineage,
    SourceKind,
    classification_rank,
)
from yantra.core.serialization import canonical_json_digest
from yantra.memory.admission import (
    MemoryDecision,
    MemoryDenialReason,
    RetentionAuthority,
    ScopeAuthority,
    admit_memory_query,
    admit_memory_write,
)
from yantra.memory.contracts import (
    MAX_RETENTION_DAYS,
    MAX_SOURCE_REFS,
    MemoryKind,
    MemoryQuery,
    MemoryRecord,
    MemoryScopeGrant,
    RetentionConsent,
)
from yantra.memory.retrieval import (
    PROVENANCE_SCHEMA_VERSION,
    HydratedMemory,
    RetrievalContext,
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

#: Fixed tombstone reason recorded for a record superseded by :meth:`correct`.
_CORRECTION_REASON: Final = "corrected"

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


class MemoryHydrationUnavailableError(SQLiteMemoryError):
    """The host did not bind the trusted clock and hydration authority."""

    code = "memory_hydration_unavailable"


class MemoryHydrationInvalidRequest(SQLiteMemoryError):
    """The candidate, query, context or snippet bound is structurally invalid."""

    code = "memory_hydration_invalid_request"


class MemoryHydrationQueryError(SQLiteMemoryError):
    """A stored record or content row cannot be read as bounded evidence."""

    code = "memory_hydration_query_error"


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


@dataclass(frozen=True, slots=True)
class MemoryHydrationEvidence:
    """Exact evidence one hydration approval must independently authorize.

    ``owner_id``/``tenant_id`` come from the bound ``Principal`` and the record
    identity, metadata digest, scope epoch and lineage from the committed row,
    all read inside the hydration command. The requested ``purpose``,
    ``destination`` and ``surface`` come from the caller's typed
    :class:`~yantra.memory.retrieval.RetrievalContext`. ``content_sha256`` and
    ``content_bytes`` stay ``None`` for the pre-read approval and are populated
    only when the exact snippet bytes have been read; a caller can never widen
    the authorization with its own evidence.
    """

    owner_id: UUID
    tenant_id: UUID
    memory_id: UUID
    record_digest: str
    epoch: int
    source_refs: tuple[str, ...]
    purposes: tuple[str, ...]
    destinations: tuple[str, ...]
    purpose: str
    destination: str
    surface: DisclosureSurface
    classification: Classification
    provenance_digest: str
    content_sha256: str | None = None
    content_bytes: int | None = None


@runtime_checkable
class MemoryHydrationApproval(Protocol):
    """Host-owned, current approval of one exact retained-memory disclosure.

    ``authorize_hydration`` runs on the reader thread inside the hydration
    command, once before any content row is read and again after the exact
    bytes are read. It must be a bounded, local decision (no I/O and no SQLite
    call through the reader connection) and must return exactly ``True``; any
    other value, an exception or a missing approval suppresses disclosure.
    """

    def authorize_hydration(self, evidence: MemoryHydrationEvidence) -> bool:
        """Return ``True`` only for the exact scope, context, purpose and lineage."""
        ...


@dataclass(frozen=True, slots=True)
class MemoryHydrationAuthority:
    """One sampled, trusted authorization for a single protected hydration."""

    current_policy_version: int
    approval: MemoryHydrationApproval
    scope_authority: ScopeAuthority | None = None


class MemoryHydrationAuthoritySource(Protocol):
    """Host-owned source of the live hydration authorization.

    ``sample`` must be local and bounded and is invoked on the reader thread
    inside one hydration command. It is supplied once at ``SQLiteStorage.open``;
    a caller can never supply a clock, policy version, purpose, destination or
    approval.
    """

    def sample(self) -> MemoryHydrationAuthority:
        """Return the current trusted hydration authority for one hydration."""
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
class MemoryCorrectionReceipt:
    """Committed atomic correction evidence; contains no content or payload.

    ``created`` is ``True`` only for the first application of this exact
    correction; an identical replay returns ``created=False`` with the same
    epoch and both component receipts.
    """

    memory_id: UUID
    replacement_memory_id: UUID
    invalidation: MemoryInvalidationReceipt
    write: MemoryWriteReceipt
    created: bool


@dataclass(frozen=True, slots=True)
class MemoryCandidate:
    """Minimal metadata for one indexed candidate; never content or a snippet.

    ``record_digest`` and ``epoch`` bind this candidate to the exact metadata
    row and owner/tenant scope epoch observed during selection, so a later
    hydration can reject a stale, replaced or invalidated record.
    """

    memory_id: UUID
    kind: MemoryKind
    confidence: float
    created_at: datetime
    updated_at: datetime
    expiry: datetime
    match_count: int
    record_digest: str
    epoch: int


@dataclass(frozen=True, slots=True)
class MemoryCandidateSelection:
    """Typed candidate outcome; a denial always carries no candidate rows."""

    decision: MemoryDecision
    candidates: tuple[MemoryCandidate, ...] = ()
    terms_used: int = 0
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class MemoryHydrationReceipt:
    """Committed disclosure evidence; never carries the snippet itself."""

    memory_id: UUID
    owner_id: UUID
    tenant_id: UUID
    record_digest: str
    content_sha256: str
    content_bytes: int
    epoch: int
    snippet_chars: int
    snippet_bytes: int
    truncated: bool


@dataclass(frozen=True, slots=True)
class MemoryHydrationResult:
    """Typed hydration outcome; a denial always carries no content."""

    decision: MemoryDecision
    hydrated: HydratedMemory | None = None
    receipt: MemoryHydrationReceipt | None = None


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


def _references_superseded(record: MemoryRecord, memory_id: UUID) -> bool:
    """Whether the replacement's source_refs or lineage name the old record."""
    token = str(memory_id).lower()
    references = (
        *record.source_refs,
        record.provenance.source_ref,
        *record.provenance.deletion_dependency_ids,
    )
    return any(token in reference.lower() for reference in references)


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


_TERM_PREFIX_STATEMENT: Final = (
    "SELECT k.memory_id AS memory_id, k.token AS token\n"
    "FROM memory_keyword AS k INDEXED BY memory_keyword_term_lookup\n"
    "WHERE k.owner_id = ? AND k.tenant_id = ? AND k.token = ?\n"
    "ORDER BY k.memory_id ASC\n"
    "LIMIT ?"
)


def _candidate_statement(
    *,
    kind_count: int,
    scope_count: int,
    has_start: bool,
    has_end: bool,
) -> str:
    """Build the bounded metadata-join statement over one merged prefix.

    The merged global prefix is supplied as one bounded JSON array of
    ``[memory_id, token]`` pairs collected from the per-term covering-index
    seeks. Only placeholders are emitted; every value is a bound parameter. The
    record snippet table is never joined or selected.

    Per-term bounding is exact: each distinct query term is sought through the
    covering ``memory_keyword_term_lookup`` index in indexed ``memory_id ASC``
    order and cut to at most :data:`MAX_CANDIDATE_SAMPLE` hits, so no term
    lookup can sort or join an unbounded matching corpus. The bounded prefixes
    are merged into the same deterministic global prefix the prior query took
    directly: ``ORDER BY memory_id ASC, token ASC`` limited to
    :data:`MAX_CANDIDATE_SAMPLE`. A pair in that global prefix has at most
    ``MAX_CANDIDATE_SAMPLE - 1`` earlier pairs globally, so it is also inside
    its own term's first ``MAX_CANDIDATE_SAMPLE`` hits; merging the bounded
    term prefixes therefore recovers the exact prior prefix. This statement
    only applies the record join, eligibility filter and ranking to that
    prefix. The outer ``LIMIT`` is the distinct result cap applied after
    grouping; because the prefix is strict, a large corpus can still underfill
    that cap, and a record straddling the prefix edge counts only the hits that
    were sampled.
    """
    if kind_count < 1 or scope_count < 0:
        raise ValueError("candidate statement bounds are invalid")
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
        "WITH sampled(memory_id, token) AS (\n"
        "  SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]')\n"
        "  FROM json_each(?)\n"
        ")\n"
        "SELECT r.memory_id, r.kind, r.confidence, r.created_at, r.updated_at, "
        "r.expiry, COUNT(*) AS match_count, r.record_digest,\n"
        "  COALESCE((SELECT e.epoch FROM memory_epoch AS e\n"
        "    WHERE e.owner_id = r.owner_id AND e.tenant_id = r.tenant_id), 0)\n"
        "FROM sampled AS s\n"
        "CROSS JOIN memory_record AS r\n"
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
        record_digest = str(row[7])
        epoch = int(cast(int, row[8]))
    except (IndexError, TypeError, ValueError) as exc:
        raise MemoryCandidateQueryError("stored candidate metadata is not readable") from exc
    if not 0.0 <= confidence <= 1.0 or match_count < 1:
        raise MemoryCandidateQueryError("stored candidate metadata is out of bounds")
    if epoch < 0 or not record_digest:
        raise MemoryCandidateQueryError("stored candidate evidence is out of bounds")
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
        record_digest=record_digest,
        epoch=epoch,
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

    async def correct(
        self,
        memory_id: UUID,
        record: MemoryRecord,
        text: str,
        *,
        evidence_digest: str,
    ) -> MemoryCorrectionReceipt:
        """Atomically supersede one retained record with a corrected record.

        In one ``BEGIN IMMEDIATE`` writer transaction the old record is
        tombstoned with reason ``"corrected"`` (epoch increment, cleared
        embeddings and removed keyword/content rows, exactly as
        :meth:`invalidate`) and the replacement record is admitted and written
        (exactly as :meth:`write`). Both the deletion authority and the
        write/retention plus payload authorities are sampled after the lock is
        held. Any denial, invalid replacement, tombstoned/foreign/missing old
        record, reused memory id or differing owner/tenant rolls the whole
        transaction back. The replacement must reference the superseded id in
        its ``source_refs`` or provenance lineage. Replaying the identical
        correction returns the same receipt with ``created=False`` and does
        not bump the epoch again.
        """
        if not self.enabled:
            raise MemoryWriteUnavailableError(
                "no host memory clock and retention authority are configured for this store"
            )
        if not self.invalidation_enabled:
            raise MemoryInvalidationUnavailableError(
                "no host memory clock and deletion authority are configured for this store"
            )
        identity = _require_invalidation_id(memory_id)
        declared_evidence = _require_evidence_digest(evidence_digest)
        admitted = _require_record(record)
        content = _bind_content(text)
        if admitted.memory_id == identity:
            raise MemoryWriteInvalidRequest("a correction must use a new memory_id")
        if (
            admitted.owner_id != self._principal.owner_id
            or admitted.tenant_id != self._principal.tenant_id
        ):
            raise MemoryWriteInvalidRequest(
                "a corrected record must belong to the bound owner and tenant"
            )
        if not _references_superseded(admitted, identity):
            raise MemoryWriteInvalidRequest(
                "a corrected record must reference the superseded memory_id "
                "in source_refs or lineage"
            )
        return await self._engine.submit_write(
            lambda connection: self._correct(
                connection, identity, declared_evidence, admitted, content
            )
        )

    def _correct(
        self,
        connection: sqlite3.Connection,
        memory_id: UUID,
        evidence_digest: str,
        record: MemoryRecord,
        content: _BoundContent,
    ) -> MemoryCorrectionReceipt:
        with _immediate_transaction(connection, "correcting memory"):
            invalidation = self._apply_invalidation(
                connection, memory_id, _CORRECTION_REASON, evidence_digest
            )
            write = self._apply_write(connection, record, content)
            if invalidation.created != write.created:
                raise MemoryWriteConflict(
                    "correction does not match a fresh or identically replayed replacement"
                )
            return MemoryCorrectionReceipt(
                memory_id=memory_id,
                replacement_memory_id=record.memory_id,
                invalidation=invalidation,
                write=write,
                created=invalidation.created,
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
        with _immediate_transaction(connection, "invalidating memory"):
            return self._apply_invalidation(connection, memory_id, reason, evidence_digest)

    def _apply_invalidation(
        self,
        connection: sqlite3.Connection,
        memory_id: UUID,
        reason: str,
        evidence_digest: str,
    ) -> MemoryInvalidationReceipt:
        """Apply one invalidation on an already-open immediate transaction."""
        owner_id = self._principal.owner_id
        tenant_id = self._principal.tenant_id
        owner = str(owner_id)
        tenant = str(tenant_id)
        identity = str(memory_id)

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
        with _immediate_transaction(connection, "retaining memory"):
            return self._apply_write(connection, record, content)

    def _apply_write(
        self,
        connection: sqlite3.Connection,
        record: MemoryRecord,
        content: _BoundContent,
    ) -> MemoryWriteReceipt:
        """Apply one admitted write on an already-open immediate transaction."""
        expiry = record.expiry
        owner_id = record.owner_id
        tenant_id = record.tenant_id
        memory_id = record.memory_id
        digest = record.digest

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
    """Private owner/tenant-scoped keyword candidate selection over migrations 5-6.

    This is *not* a serving or hydration surface. It runs one bounded statement
    on the shared reader pool, seeking each bounded query term through the
    covering ``memory_keyword_term_lookup`` index and returning only minimal
    metadata for records a later, separately reviewed hydration unit may fetch.
    Every retained row must match the live policy reference and the sampled
    policy version in both its retention and provider provenance columns, so a
    record retained under a superseded policy can never surface — even for an
    unscoped query. The bounded per-term index prefixes are merged to the same
    global :data:`MAX_CANDIDATE_SAMPLE` prefix before the record join and
    ranking, which bounds the work independently of the result cap. It never
    joins or selects ``memory_content``, never accepts a caller-supplied clock,
    policy version or scope authority, and never advertises a persistence
    capability.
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

        owner_text = str(self._principal.owner_id)
        tenant_text = str(self._principal.tenant_id)
        # Reuse the adapter's short read-transaction seam locally to avoid the
        # module import cycle: the per-term seeks and the final metadata join
        # must observe one consistent WAL snapshot.
        from yantra.storage.sqlite import _read_transaction  # pyright: ignore[reportPrivateUsage]

        with _read_transaction(connection):
            term_prefixes: list[list[tuple[str, str]]] = []
            for term in terms:
                prefix_rows = connection.execute(
                    _TERM_PREFIX_STATEMENT,
                    (owner_text, tenant_text, term, MAX_CANDIDATE_SAMPLE),
                ).fetchall()
                term_prefixes.append([(str(row[0]), str(row[1])) for row in prefix_rows])
            merged_prefix = tuple(
                itertools.islice(heapq.merge(*term_prefixes), MAX_CANDIDATE_SAMPLE)
            )
            if not merged_prefix:
                return MemoryCandidateSelection(decision=decision, terms_used=len(terms))

            statement = _candidate_statement(
                kind_count=len(kinds),
                scope_count=len(scope_refs),
                has_start=start_text is not None,
                has_end=end_text is not None,
            )
            now_text = _utc_text(now)
            policy_version = authority.current_policy_version
            prefix_json = json.dumps(
                [[memory_id, token] for memory_id, token in merged_prefix],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            params: list[object] = [
                prefix_json,
                owner_text,
                tenant_text,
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


# ---------------------------------------------------------------------------
# Protected exact-candidate hydration.
# ---------------------------------------------------------------------------

_METADATA_SELECT: Final = """
SELECT r.record_digest, r.kind, r.created_at, r.updated_at, r.expiry,
       r.state, r.sensitivity, r.confidence, r.retention_consent,
       r.retention_policy_ref, r.retention_policy_version, r.source_refs,
       r.provenance_owner_id, r.provenance_account_id,
       r.provenance_source_kind, r.provenance_source_ref,
       r.provenance_source_version, r.provenance_classification,
       r.provider_policy_version, r.purposes, r.destinations,
       r.provenance_expires_at, r.provenance_content_digest,
       r.deletion_dependency_ids,
       COALESCE((SELECT e.epoch FROM memory_epoch AS e
         WHERE e.owner_id = r.owner_id AND e.tenant_id = r.tenant_id), 0),
       EXISTS (SELECT 1 FROM memory_tombstone AS t
         WHERE t.owner_id = r.owner_id AND t.tenant_id = r.tenant_id
           AND t.memory_id = r.memory_id)
FROM memory_record AS r
WHERE r.owner_id = ? AND r.tenant_id = ? AND r.memory_id = ?
"""

_CONTENT_SELECT: Final = """
SELECT r.state, r.record_digest, r.expiry, r.provenance_expires_at,
       COALESCE((SELECT e.epoch FROM memory_epoch AS e
         WHERE e.owner_id = r.owner_id AND e.tenant_id = r.tenant_id), 0),
       EXISTS (SELECT 1 FROM memory_tombstone AS t
         WHERE t.owner_id = r.owner_id AND t.tenant_id = r.tenant_id
           AND t.memory_id = r.memory_id),
       c.content_text, c.content_bytes, c.content_sha256
FROM memory_record AS r
LEFT JOIN memory_content AS c
  ON c.owner_id = r.owner_id AND c.tenant_id = r.tenant_id
     AND c.memory_id = r.memory_id
WHERE r.owner_id = ? AND r.tenant_id = ? AND r.memory_id = ?
"""

# DB-only form of the post-read recheck: it re-reads scoped exact metadata,
# scope epoch, tombstone presence and the stored content digest/byte evidence
# on a fresh reader snapshot, but never the raw payload text.
_FINAL_SELECT: Final = """
SELECT r.state, r.record_digest, r.expiry, r.provenance_expires_at,
       COALESCE((SELECT e.epoch FROM memory_epoch AS e
         WHERE e.owner_id = r.owner_id AND e.tenant_id = r.tenant_id), 0),
       EXISTS (SELECT 1 FROM memory_tombstone AS t
         WHERE t.owner_id = r.owner_id AND t.tenant_id = r.tenant_id
           AND t.memory_id = r.memory_id),
       c.content_sha256, c.content_bytes
FROM memory_record AS r
LEFT JOIN memory_content AS c
  ON c.owner_id = r.owner_id AND c.tenant_id = r.tenant_id
     AND c.memory_id = r.memory_id
WHERE r.owner_id = ? AND r.tenant_id = ? AND r.memory_id = ?
"""


@dataclass(frozen=True, slots=True)
class _StoredMetadata:
    """Bounded, typed view of one retained record row observed for hydration."""

    record_digest: str
    kind: MemoryKind
    created_at: datetime
    updated_at: datetime
    expiry: datetime | None
    tombstoned: bool
    sensitivity: Classification
    retention_consent: str
    retention_policy_ref: str
    retention_policy_version: int
    source_refs: tuple[str, ...]
    lineage: Lineage
    epoch: int


@dataclass(frozen=True, slots=True)
class _StoredContent:
    """Verified snippet bytes read from one content row."""

    text: str
    sha256: str
    byte_count: int


def _aware_text(value: object, label: str) -> datetime:
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"stored {label} is not timezone-aware")
    return parsed


def _optional_aware_text(value: object, label: str) -> datetime | None:
    return None if value is None else _aware_text(value, label)


def _decoded_terms(value: object, label: str, limit: int) -> tuple[str, ...]:
    """Decode one bounded JSON string list, refusing anything unexpected."""
    decoded = json.loads(str(value))
    if not isinstance(decoded, list):
        raise ValueError(f"stored {label} is malformed")
    items = cast(list[object], decoded)
    if len(items) > limit:
        raise ValueError(f"stored {label} is out of bounds")
    result: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise ValueError(f"stored {label} is malformed")
        result.append(item)
    return tuple(result)


def _stored_metadata(row: tuple[object, ...]) -> _StoredMetadata:
    """Parse one metadata row, failing closed on unreadable stored evidence."""
    try:
        record_digest = str(row[0])
        kind = MemoryKind(str(row[1]))
        created_at = _aware_text(row[2], "created_at")
        updated_at = _aware_text(row[3], "updated_at")
        expiry = _optional_aware_text(row[4], "expiry")
        state = str(row[5])
        sensitivity = Classification(str(row[6]))
        confidence = float(cast(float, row[7]))
        retention_consent = str(row[8])
        retention_policy_ref = str(row[9])
        retention_policy_version = int(cast(int, row[10]))
        source_refs = _decoded_terms(row[11], "source refs", MAX_SOURCE_REFS)
        lineage = Lineage.model_validate(
            {
                "owner_id": UUID(str(row[12])),
                "account_id": None if row[13] is None else str(row[13]),
                "source_kind": SourceKind(str(row[14])),
                "source_ref": str(row[15]),
                "source_version": str(row[16]),
                "classification": Classification(str(row[17])),
                "provider_policy_version": int(cast(int, row[18])),
                "purposes": _decoded_terms(row[19], "purposes", MAX_PURPOSES),
                "destinations": _decoded_terms(row[20], "destinations", MAX_DESTINATIONS),
                "expires_at": _optional_aware_text(row[21], "provenance expiry"),
                "content_digest": None if row[22] is None else str(row[22]),
                "deletion_dependency_ids": _decoded_terms(
                    row[23], "deletion dependencies", MAX_DEPENDENCIES
                ),
            }
        )
        epoch = int(cast(int, row[24]))
        tombstone_row = int(cast(int, row[25]))
    except (IndexError, TypeError, ValueError) as exc:
        raise MemoryHydrationQueryError("stored memory metadata is not readable") from exc
    if not record_digest or epoch < 0:
        raise MemoryHydrationQueryError("stored memory metadata is out of bounds")
    if not 0.0 <= confidence <= 1.0 or not source_refs:
        raise MemoryHydrationQueryError("stored memory metadata is out of bounds")
    return _StoredMetadata(
        record_digest=record_digest,
        kind=kind,
        created_at=created_at,
        updated_at=updated_at,
        expiry=expiry,
        tombstoned=state != "active" or bool(tombstone_row),
        sensitivity=sensitivity,
        retention_consent=retention_consent,
        retention_policy_ref=retention_policy_ref,
        retention_policy_version=retention_policy_version,
        source_refs=source_refs,
        lineage=lineage,
        epoch=epoch,
    )


def _verified_content(row: tuple[object, ...]) -> _StoredContent | None:
    """Return snippet bytes only when both derived and stored evidence agree."""
    try:
        raw_text = row[6]
        declared_bytes = int(cast(int, row[7]))
        declared_sha = str(row[8])
    except (IndexError, TypeError, ValueError):
        return None
    if not isinstance(raw_text, str) or not raw_text:
        return None
    if len(raw_text) > MAX_MEMORY_SNIPPET_CHARS:
        return None
    try:
        encoded = raw_text.encode("utf-8")
    except UnicodeEncodeError:
        return None
    if not 1 <= declared_bytes <= MAX_MEMORY_SNIPPET_BYTES or declared_bytes != len(encoded):
        return None
    if hashlib.sha256(encoded).hexdigest() != declared_sha:
        return None
    return _StoredContent(text=raw_text, sha256=declared_sha, byte_count=declared_bytes)


def _hydration_evidence(
    principal: Principal,
    candidate: MemoryCandidate,
    context: RetrievalContext,
    metadata: _StoredMetadata,
    content: _StoredContent | None = None,
) -> MemoryHydrationEvidence:
    """Bind the exact scope, lineage and (after reading) snippet to one approval."""
    provenance_digest = canonical_json_digest(
        {
            "source_refs": list(metadata.source_refs),
            "provenance": metadata.lineage.model_dump(mode="json"),
        },
        schema_version=PROVENANCE_SCHEMA_VERSION,
    )
    return MemoryHydrationEvidence(
        owner_id=principal.owner_id,
        tenant_id=principal.tenant_id,
        memory_id=candidate.memory_id,
        record_digest=metadata.record_digest,
        epoch=metadata.epoch,
        source_refs=metadata.source_refs,
        purposes=metadata.lineage.purposes,
        destinations=metadata.lineage.destinations,
        purpose=context.purpose,
        destination=context.destination,
        surface=context.surface,
        classification=metadata.lineage.classification,
        provenance_digest=provenance_digest,
        content_sha256=None if content is None else content.sha256,
        content_bytes=None if content is None else content.byte_count,
    )


def _metadata_reasons(
    metadata: _StoredMetadata,
    candidate: MemoryCandidate,
    query: MemoryQuery,
    context: RetrievalContext,
    *,
    now: datetime,
    policy_version: int,
    principal: Principal,
) -> tuple[MemoryDenialReason, ...]:
    """Return every reason this exact stored record may not be disclosed now."""
    reasons: list[MemoryDenialReason] = []

    if metadata.tombstoned:
        reasons.append(MemoryDenialReason.RECORD_INVALIDATED)
    if metadata.record_digest != candidate.record_digest or metadata.epoch != candidate.epoch:
        reasons.append(MemoryDenialReason.STALE_CANDIDATE)
    if metadata.kind not in query.allowed_kinds:
        reasons.append(MemoryDenialReason.KIND_NOT_PERMITTED)
    if metadata.retention_consent != RetentionConsent.EXPLICIT_OPT_IN.value:
        reasons.append(MemoryDenialReason.CONSENT_REQUIRED)
    if metadata.retention_policy_ref != principal.policy_ref:
        reasons.append(MemoryDenialReason.POLICY_REF_MISMATCH)
    if metadata.retention_policy_version != policy_version:
        reasons.append(MemoryDenialReason.POLICY_VERSION_MISMATCH)

    lineage = metadata.lineage
    if lineage.provider_policy_version != policy_version:
        reasons.append(MemoryDenialReason.POLICY_VERSION_MISMATCH)
    if lineage.owner_id != principal.owner_id:
        reasons.append(MemoryDenialReason.PROVENANCE_OWNER_MISMATCH)
    if lineage.source_kind is SourceKind.UNKNOWN:
        reasons.append(MemoryDenialReason.UNKNOWN_PROVENANCE)

    if metadata.expiry is None:
        reasons.append(MemoryDenialReason.EXPIRY_REQUIRED)
    elif now >= metadata.expiry:
        reasons.append(MemoryDenialReason.EXPIRED)
    if lineage.expires_at is not None and now >= lineage.expires_at:
        reasons.append(MemoryDenialReason.EXPIRED)

    if context.purpose not in lineage.purposes:
        reasons.append(MemoryDenialReason.PURPOSE_NOT_PERMITTED)
    if context.destination not in lineage.destinations:
        reasons.append(MemoryDenialReason.DESTINATION_NOT_PERMITTED)

    if metadata.sensitivity is Classification.CREDENTIAL:
        reasons.append(MemoryDenialReason.CREDENTIAL_SENSITIVITY)
    if classification_rank(metadata.sensitivity) < classification_rank(lineage.classification):
        reasons.append(MemoryDenialReason.CLASSIFICATION_DOWNGRADED)
    if (
        lineage.classification is Classification.CREDENTIAL
        and context.surface is not DisclosureSurface.LOCAL
    ):
        reasons.append(MemoryDenialReason.CREDENTIAL_SENSITIVITY)

    if metadata.created_at > now or metadata.updated_at > now:
        reasons.append(MemoryDenialReason.FUTURE_TIMESTAMP)

    time_filter = query.time_filter
    if time_filter is not None:
        if time_filter.start is not None and metadata.updated_at < time_filter.start:
            reasons.append(MemoryDenialReason.OUTSIDE_TIME_FILTER)
        if time_filter.end is not None and metadata.updated_at > time_filter.end:
            reasons.append(MemoryDenialReason.OUTSIDE_TIME_FILTER)

    if query.scope_refs and not set(metadata.source_refs) & set(query.scope_refs):
        reasons.append(MemoryDenialReason.UNAUTHORIZED_SCOPE)

    return tuple(dict.fromkeys(reasons))


def _denied_hydration(*reasons: MemoryDenialReason) -> MemoryHydrationResult:
    """Build a typed denial that can never carry content."""
    return MemoryHydrationResult(
        decision=MemoryDecision(allowed=False, reasons=tuple(dict.fromkeys(reasons)))
    )


class SQLiteMemoryHydrator:
    """Private protected hydration of one exact selected SQLite candidate.

    This is *not* a public serving capability. The caller supplies a
    :class:`MemoryCandidate` previously selected by
    :class:`SQLiteMemoryCandidateReader` plus the typed query and retrieval
    context; the hydrator re-admits the query against the host-bound clock and
    policy, re-reads the exact metadata row and rejects any candidate whose
    record digest, scope epoch, owner/tenant, lineage purpose/destination,
    expiry or policy has changed. Only after a host-bound
    :class:`MemoryHydrationApproval` approves the exact scope, context, purpose,
    destination and lineage is the content row read. The trusted policy and
    authority are then re-sampled, the exact bytes are verified against their
    declared SHA-256 and length and the live clock is rechecked before the
    approval is consulted again. A DB-only recheck of the scoped metadata, epoch,
    tombstone and stored content digest runs after that final callback, so a
    revocation committed while the host decided is observed without re-reading
    the payload. Every denial returns a typed :class:`MemoryDecision` with no
    content, and no stored snippet is ever logged.
    """

    def __init__(
        self,
        engine: MemoryReader,
        principal: Principal,
        *,
        clock: MemoryClockSource | None,
        authority: MemoryHydrationAuthoritySource | None,
    ) -> None:
        self._engine = engine
        self._principal = principal
        self._clock = clock
        self._authority = authority

    @property
    def principal(self) -> Principal:
        """Return the immutable principal this hydrator was bound to."""
        return self._principal

    @property
    def enabled(self) -> bool:
        """Whether the host bound both the trusted clock and hydration authority."""
        return self._clock is not None and self._authority is not None

    async def hydrate(
        self,
        candidate: MemoryCandidate,
        *,
        query: MemoryQuery,
        context: RetrievalContext,
        scope_grant: MemoryScopeGrant | None = None,
        max_chars: int | None = None,
    ) -> MemoryHydrationResult:
        """Return the bounded snippet for one exact, currently authorized candidate.

        A stale, foreign, invalidated, expired, policy-superseded or corrupt
        candidate yields a typed denial and no content. The query is admitted
        against the host-sampled time and policy before any row is read.
        """
        if not self.enabled:
            raise MemoryHydrationUnavailableError(
                "no host memory clock and hydration authority are configured for this store"
            )
        if not isinstance(cast(object, candidate), MemoryCandidate):
            raise MemoryHydrationInvalidRequest("candidate must be a validated MemoryCandidate")
        if not isinstance(cast(object, query), MemoryQuery):
            raise MemoryHydrationInvalidRequest("query must be a validated MemoryQuery")
        if not isinstance(cast(object, context), RetrievalContext):
            raise MemoryHydrationInvalidRequest("context must be a validated RetrievalContext")
        if scope_grant is not None and not isinstance(cast(object, scope_grant), MemoryScopeGrant):
            raise MemoryHydrationInvalidRequest("scope_grant must be a validated MemoryScopeGrant")
        if max_chars is None:
            char_bound = MAX_MEMORY_SNIPPET_CHARS
        else:
            if isinstance(max_chars, bool) or max_chars < 1:
                raise MemoryHydrationInvalidRequest("max_chars must be a positive integer")
            char_bound = min(max_chars, MAX_MEMORY_SNIPPET_CHARS)
        return await self._engine.submit_read(
            lambda connection: self._hydrate(
                connection, candidate, query, context, scope_grant, char_bound
            )
        )

    def _trusted_now(self) -> datetime:
        clock = self._clock
        if clock is None:
            raise MemoryHydrationUnavailableError("no host memory clock is configured")
        value = cast(object, clock.now())
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise MemoryHydrationUnavailableError(
                "the host memory clock did not return timezone-aware time"
            )
        return value.astimezone(UTC)

    def _sample_authority(self) -> MemoryHydrationAuthority:
        source = self._authority
        if source is None:
            raise MemoryHydrationUnavailableError(
                "no host memory hydration authority is configured for this store"
            )
        try:
            value = cast(object, source.sample())
        except Exception:
            raise MemoryHydrationUnavailableError(
                "host memory hydration authority sampling failed"
            ) from None
        if not isinstance(value, MemoryHydrationAuthority):
            raise MemoryHydrationUnavailableError(
                "the host memory hydration authority source returned an invalid sample"
            )
        policy_version = cast(object, value.current_policy_version)
        if (
            isinstance(policy_version, bool)
            or not isinstance(policy_version, int)
            or policy_version < 1
        ):
            raise MemoryHydrationUnavailableError(
                "the live memory policy version is not a positive integer"
            )
        if cast(object, value.approval) is None:
            raise MemoryHydrationUnavailableError(
                "the host memory hydration authority sample has no approval"
            )
        return value

    def _authorize(
        self,
        authority: MemoryHydrationAuthority,
        evidence: MemoryHydrationEvidence,
    ) -> bool:
        """Consult the host approval; an exception fails the hydration closed."""
        try:
            approved = cast(object, authority.approval.authorize_hydration(evidence))
        except Exception:
            raise MemoryHydrationUnavailableError(
                "host memory hydration authorization failed"
            ) from None
        return approved is True

    def _hydrate(
        self,
        connection: sqlite3.Connection,
        candidate: MemoryCandidate,
        query: MemoryQuery,
        context: RetrievalContext,
        scope_grant: MemoryScopeGrant | None,
        char_bound: int,
    ) -> MemoryHydrationResult:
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
            return MemoryHydrationResult(decision=decision)

        identity = (
            str(self._principal.owner_id),
            str(self._principal.tenant_id),
            str(candidate.memory_id),
        )
        row = connection.execute(_METADATA_SELECT, identity).fetchone()
        if row is None:
            return _denied_hydration(MemoryDenialReason.STALE_CANDIDATE)
        metadata = _stored_metadata(row)
        reasons = _metadata_reasons(
            metadata,
            candidate,
            query,
            context,
            now=now,
            policy_version=authority.current_policy_version,
            principal=self._principal,
        )
        if reasons:
            return _denied_hydration(*reasons)

        # No content row may be read until the host approval has authorized the
        # exact scope, context, purpose, destination and lineage.
        if not self._authorize(
            authority, _hydration_evidence(self._principal, candidate, context, metadata)
        ):
            return _denied_hydration(MemoryDenialReason.HYDRATION_UNAUTHORIZED)

        content_row = connection.execute(_CONTENT_SELECT, identity).fetchone()
        if content_row is None:
            return _denied_hydration(MemoryDenialReason.RECORD_INVALIDATED)
        # Sample the live policy/authority again after the content row is read,
        # so a policy superseded since the first sample is observed before any
        # exact payload is trusted.
        live_authority = self._sample_authority()
        reasons = list(
            _metadata_reasons(
                metadata,
                candidate,
                query,
                context,
                now=self._trusted_now(),
                policy_version=live_authority.current_policy_version,
                principal=self._principal,
            )
        )
        reasons.extend(self._recheck(metadata, content_row))
        if content_row[6] is None:
            # Invalidation removes the content row; the record is no longer
            # disclosable regardless of its remaining metadata.
            reasons.append(MemoryDenialReason.RECORD_INVALIDATED)
            return _denied_hydration(*reasons)
        content = _verified_content(content_row)
        if content is None:
            reasons.append(MemoryDenialReason.CONTENT_INTEGRITY_MISMATCH)
            return _denied_hydration(*reasons)
        if reasons:
            return _denied_hydration(*reasons)

        # The exact bytes are now bound into the evidence; the re-sampled live
        # authority is consulted and the query re-admitted on the current clock
        # before use.
        if not self._authorize(
            live_authority,
            _hydration_evidence(self._principal, candidate, context, metadata, content),
        ):
            return _denied_hydration(MemoryDenialReason.HYDRATION_UNAUTHORIZED)
        recheck = admit_memory_query(
            query,
            principal=self._principal,
            current_policy_version=live_authority.current_policy_version,
            now=self._trusted_now(),
            scope_grant=scope_grant,
            authority=live_authority.scope_authority,
        )
        if not recheck.allowed:
            return MemoryHydrationResult(decision=recheck)

        # After the final approval callback, re-read only the scoped metadata,
        # epoch, tombstone and stored content digest on a fresh reader snapshot.
        # A revocation committed inside the callback is observed here without
        # reading the raw payload a second time.
        final_reasons = self._final_recheck(connection, identity, metadata, content)
        if final_reasons:
            return _denied_hydration(*final_reasons)

        truncated = len(content.text) > char_bound
        snippet = content.text[:char_bound]
        if not snippet:
            return _denied_hydration(MemoryDenialReason.EMPTY_HYDRATION)
        return MemoryHydrationResult(
            decision=MemoryDecision(allowed=True),
            hydrated=HydratedMemory(text=snippet),
            receipt=MemoryHydrationReceipt(
                memory_id=candidate.memory_id,
                owner_id=self._principal.owner_id,
                tenant_id=self._principal.tenant_id,
                record_digest=metadata.record_digest,
                content_sha256=content.sha256,
                content_bytes=content.byte_count,
                epoch=metadata.epoch,
                snippet_chars=len(snippet),
                snippet_bytes=len(snippet.encode("utf-8")),
                truncated=truncated,
            ),
        )

    def _recheck(
        self,
        metadata: _StoredMetadata,
        content_row: tuple[object, ...],
    ) -> list[MemoryDenialReason]:
        """Recheck tombstone, digest, epoch and live expiry after reading."""
        try:
            state = str(content_row[0])
            record_digest = str(content_row[1])
            expiry_text = None if content_row[2] is None else str(content_row[2])
            epoch = int(cast(int, content_row[4]))
            tombstone_row = int(cast(int, content_row[5]))
        except (IndexError, TypeError, ValueError) as exc:
            raise MemoryHydrationQueryError("stored hydration evidence is not readable") from exc

        reasons: list[MemoryDenialReason] = []
        if state != "active" or tombstone_row:
            reasons.append(MemoryDenialReason.RECORD_INVALIDATED)
        expected_expiry = None if metadata.expiry is None else _utc_text(metadata.expiry)
        if record_digest != metadata.record_digest or epoch != metadata.epoch:
            reasons.append(MemoryDenialReason.STALE_CANDIDATE)
        if expiry_text != expected_expiry:
            reasons.append(MemoryDenialReason.STALE_CANDIDATE)

        # The clock is sampled again after reading, so a record that expired
        # while the content row was being read is never disclosed.
        now = self._trusted_now()
        if metadata.expiry is not None and now >= metadata.expiry:
            reasons.append(MemoryDenialReason.EXPIRED)
        if metadata.lineage.expires_at is not None and now >= metadata.lineage.expires_at:
            reasons.append(MemoryDenialReason.EXPIRED)
        return reasons

    def _final_recheck(
        self,
        connection: sqlite3.Connection,
        identity: tuple[str, str, str],
        metadata: _StoredMetadata,
        content: _StoredContent,
    ) -> list[MemoryDenialReason]:
        """DB-only exact recheck after the last approval callback.

        The reader connection runs in autocommit mode, so this statement takes a
        fresh read snapshot and observes a tombstone, epoch bump or replacement
        committed while the host callback ran. It never re-reads the raw payload;
        only the stored digest/byte evidence is compared against the bytes that
        were already verified.
        """
        row = connection.execute(_FINAL_SELECT, identity).fetchone()
        if row is None:
            return [MemoryDenialReason.STALE_CANDIDATE]
        try:
            state = str(row[0])
            record_digest = str(row[1])
            expiry_text = None if row[2] is None else str(row[2])
            provenance_expiry_text = None if row[3] is None else str(row[3])
            epoch = int(cast(int, row[4]))
            tombstone_row = int(cast(int, row[5]))
            content_sha = None if row[6] is None else str(row[6])
            content_bytes = None if row[7] is None else int(cast(int, row[7]))
        except (IndexError, TypeError, ValueError) as exc:
            raise MemoryHydrationQueryError("stored hydration evidence is not readable") from exc

        reasons: list[MemoryDenialReason] = []
        if state != "active" or tombstone_row or content_sha is None or content_bytes is None:
            reasons.append(MemoryDenialReason.RECORD_INVALIDATED)
        if record_digest != metadata.record_digest or epoch != metadata.epoch:
            reasons.append(MemoryDenialReason.STALE_CANDIDATE)
        expected_expiry = None if metadata.expiry is None else _utc_text(metadata.expiry)
        if expiry_text != expected_expiry:
            reasons.append(MemoryDenialReason.STALE_CANDIDATE)
        expected_provenance_expiry = (
            None if metadata.lineage.expires_at is None else _utc_text(metadata.lineage.expires_at)
        )
        if provenance_expiry_text != expected_provenance_expiry:
            reasons.append(MemoryDenialReason.STALE_CANDIDATE)
        if (content_sha is not None and content_sha != content.sha256) or (
            content_bytes is not None and content_bytes != content.byte_count
        ):
            reasons.append(MemoryDenialReason.CONTENT_INTEGRITY_MISMATCH)

        # The clock is sampled after the final callback, so a record that
        # expired while the host was deciding is never disclosed.
        now = self._trusted_now()
        if metadata.expiry is not None and now >= metadata.expiry:
            reasons.append(MemoryDenialReason.EXPIRED)
        if metadata.lineage.expires_at is not None and now >= metadata.lineage.expires_at:
            reasons.append(MemoryDenialReason.EXPIRED)
        return reasons


__all__ = [
    "MAX_CANDIDATE_SAMPLE",
    "MAX_CANDIDATE_TERMS",
    "MAX_MEMORY_CANDIDATES",
    "MAX_MEMORY_KEYWORD_TOKENS",
    "MemoryCandidate",
    "MemoryCandidateQueryError",
    "MemoryCandidateSelection",
    "MemoryClockSource",
    "MemoryHydrationApproval",
    "MemoryHydrationAuthority",
    "MemoryHydrationAuthoritySource",
    "MemoryHydrationEvidence",
    "MemoryHydrationInvalidRequest",
    "MemoryHydrationQueryError",
    "MemoryHydrationReceipt",
    "MemoryHydrationResult",
    "MemoryHydrationUnavailableError",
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
    "SQLiteMemoryHydrator",
    "SQLiteMemoryStore",
]
