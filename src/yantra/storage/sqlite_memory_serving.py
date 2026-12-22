"""Opt-in SQLite durable memory serving adapter (§14.2-§14.5).

This module composes the already-verified private SQLite keyword candidate
reader (:class:`~yantra.storage.sqlite_memory.SQLiteMemoryCandidateReader`) and
the exact protected hydrator
(:class:`~yantra.storage.sqlite_memory.SQLiteMemoryHydrator`) into the existing
pure memory retrieval pipeline :func:`~yantra.memory.retrieval.retrieve_memory`
through its ``MemoryCandidatePort``, ``MemoryHydrationPort`` and
``HydrationAuthority`` protocols. It does not change candidate selection,
hydration, the frozen migration schema or any SQL owned by those units.

Trust boundary
--------------
* The adapter is bound once to the authenticated ``Principal``, the trusted
  clock/query/hydration seams and the host's explicit serving opt-in. A
  different principal, a disabled seam or a missing opt-in serves nothing.
* Every candidate is still re-selected and every snippet is still hydrated by
  the existing units, so owner/tenant scope, current policy ref/version, scope
  epoch, expiry, explicit consent, tombstone and host approval checks all run
  as implemented today. Retrieval additionally rechecks the reconstructed
  record metadata before and after hydration.
* Restore fencing is checked at serve time, not only at construction. While an
  unreleased quarantine marker is present (or cannot be inspected) the adapter
  returns no candidates, authorizes no hydration and releases no snippet.
* The adapter is synchronous at the protocol boundary because ``retrieve_memory``
  is pure and synchronous, while the SQLite engine is asyncio based. The
  :meth:`SQLiteMemoryServing.retrieve` helper runs ``retrieve_memory`` in a
  worker thread and schedules the existing async reader/hydrator on the
  storage event loop. Calling a port directly from the storage loop thread is
  refused rather than deadlocking.
* Hydrated text is lower-trust retrieved data with provenance; it is never an
  instruction and never grants tool or policy authority.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Any, Final, Protocol, TypeVar, cast
from uuid import UUID

from yantra.core.errors import StorageError
from yantra.core.identity import Principal
from yantra.core.lineage import (
    MAX_DEPENDENCIES,
    MAX_DESTINATIONS,
    MAX_PURPOSES,
    Classification,
    Lineage,
    PayloadRef,
    SourceKind,
)
from yantra.memory.admission import ScopeAuthority
from yantra.memory.contracts import (
    MAX_SOURCE_REFS,
    MemoryKind,
    MemoryQuery,
    MemoryRecord,
    MemoryScopeGrant,
    RetentionConsent,
    RetentionPolicy,
)
from yantra.memory.retrieval import (
    MAX_CANDIDATES,
    HydratedMemory,
    MemoryRetrievalResult,
    RetrievalContext,
    retrieve_memory,
)
from yantra.storage.sqlite_memory import (
    MemoryCandidate,
    SQLiteMemoryCandidateReader,
    SQLiteMemoryHydrator,
)
from yantra.storage.sqlite_restore_quarantine import (
    SQLiteQuarantineMarkerError,
    inspect_quarantine_path,
)

_ResultT = TypeVar("_ResultT")


#: Error raised when the serving adapter cannot safely execute on the caller's
#: thread, such as a synchronous port call from the storage event-loop thread.
class SQLiteMemoryServingError(StorageError):
    """The opt-in SQLite memory serving adapter refused an unsafe operation."""

    code = "sqlite_memory_serving_error"


class _ServingEngine(Protocol):
    """The bounded reader subset the serving adapter needs for metadata."""

    async def submit_read(self, operation: Callable[[sqlite3.Connection], _ResultT]) -> _ResultT:
        """Run one bounded read on the shared reader pool."""
        ...


# Exact metadata reconstruction for the bounded candidate set. It reads only
# ``memory_record`` plus the scope epoch and tombstone existence; it never joins
# or selects ``memory_content``. The candidate reader already bounded the ids.
_METADATA_SELECT: Final = """
SELECT r.memory_id, r.kind, r.content_ref, r.content_version, r.content_size,
       r.content_media_type, r.content_lineage_id, r.source_refs,
       r.created_at, r.updated_at, r.expiry, r.sensitivity, r.confidence,
       r.retention_consent, r.retention_policy_ref, r.retention_policy_version,
       r.provenance_owner_id, r.provenance_account_id,
       r.provenance_source_kind, r.provenance_source_ref,
       r.provenance_source_version, r.provenance_classification,
       r.provider_policy_version, r.purposes, r.destinations,
       r.provenance_expires_at, r.provenance_content_digest,
       r.deletion_dependency_ids, r.embedding_ref, r.embedding_model,
       r.record_digest, r.state,
       COALESCE((SELECT e.epoch FROM memory_epoch AS e
         WHERE e.owner_id = r.owner_id AND e.tenant_id = r.tenant_id), 0),
       EXISTS (SELECT 1 FROM memory_tombstone AS t
         WHERE t.owner_id = r.owner_id AND t.tenant_id = r.tenant_id
           AND t.memory_id = r.memory_id)
FROM memory_record AS r
WHERE r.owner_id = ? AND r.tenant_id = ?
  AND r.memory_id IN (SELECT value FROM json_each(?))
"""


def _parse_aware(value: object, label: str) -> datetime:
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"stored {label} is not timezone-aware")
    return parsed


def _parse_optional_aware(value: object, label: str) -> datetime | None:
    return None if value is None else _parse_aware(value, label)


def _parse_terms(value: object, label: str, limit: int) -> tuple[str, ...]:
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


def _record_from_row(
    row: tuple[object, ...], principal: Principal
) -> tuple[MemoryRecord, str, int, str, bool] | None:
    """Rebuild one bounded MemoryRecord or return ``None`` when unreadable."""
    try:
        record = MemoryRecord(
            memory_id=UUID(str(row[0])),
            owner_id=principal.owner_id,
            tenant_id=principal.tenant_id,
            kind=MemoryKind(str(row[1])),
            content_ref=PayloadRef(
                ref=str(row[2]),
                version=int(cast(int, row[3])),
                size=int(cast(int, row[4])),
                media_type=str(row[5]),
                lineage_id=str(row[6]),
            ),
            source_refs=_parse_terms(row[7], "source refs", MAX_SOURCE_REFS),
            created_at=_parse_aware(row[8], "created_at"),
            updated_at=_parse_aware(row[9], "updated_at"),
            expiry=_parse_optional_aware(row[10], "expiry"),
            sensitivity=Classification(str(row[11])),
            confidence=float(cast(float, row[12])),
            retention_policy=RetentionPolicy(
                consent=RetentionConsent(str(row[13])),
                policy_ref=str(row[14]),
                policy_version=int(cast(int, row[15])),
            ),
            provenance=Lineage.model_validate(
                {
                    "owner_id": UUID(str(row[16])),
                    "account_id": None if row[17] is None else str(row[17]),
                    "source_kind": SourceKind(str(row[18])),
                    "source_ref": str(row[19]),
                    "source_version": str(row[20]),
                    "classification": Classification(str(row[21])),
                    "provider_policy_version": int(cast(int, row[22])),
                    "purposes": _parse_terms(row[23], "purposes", MAX_PURPOSES),
                    "destinations": _parse_terms(row[24], "destinations", MAX_DESTINATIONS),
                    "expires_at": _parse_optional_aware(row[25], "provenance expiry"),
                    "content_digest": None if row[26] is None else str(row[26]),
                    "deletion_dependency_ids": _parse_terms(
                        row[27], "deletion dependencies", MAX_DEPENDENCIES
                    ),
                }
            ),
            embedding_ref=None if row[28] is None else str(row[28]),
            embedding_model=None if row[29] is None else str(row[29]),
        )
        record_digest = str(row[30])
        state = str(row[31])
        epoch = int(cast(int, row[32]))
        tombstoned = bool(int(cast(int, row[33])))
    except (IndexError, TypeError, ValueError):
        return None
    if not record_digest or epoch < 0:
        return None
    return record, record_digest, epoch, state, tombstoned


class SQLiteMemoryServing:
    """Sync protocol adapter over the existing async SQLite memory units.

    Construct through ``SQLiteStorage.memory_serving`` only. The adapter is
    enabled only when the host opted into serving and bound the same clock,
    query authority and hydration authority the private reader and hydrator
    require. Otherwise every port call serves nothing.
    """

    def __init__(
        self,
        *,
        engine: _ServingEngine,
        principal: Principal,
        reader: SQLiteMemoryCandidateReader,
        hydrator: SQLiteMemoryHydrator,
        path: str,
        loop: asyncio.AbstractEventLoop,
        configured: bool,
    ) -> None:
        self._engine = engine
        self._principal = principal
        self._reader = reader
        self._hydrator = hydrator
        self._path = path
        self._loop = loop
        self._configured = configured
        self._local = threading.local()

    @property
    def principal(self) -> Principal:
        """Return the immutable principal this serving adapter is bound to."""
        return self._principal

    @property
    def enabled(self) -> bool:
        """Whether serving is opted in and every required host seam is bound."""
        return self._configured and self._reader.enabled and self._hydrator.enabled

    def _same_principal(self, principal: Principal) -> bool:
        return (
            principal.owner_id == self._principal.owner_id
            and principal.tenant_id == self._principal.tenant_id
            and principal.policy_ref == self._principal.policy_ref
        )

    def _quarantined(self) -> bool:
        """Fail closed when an unreleased restore marker is present or unreadable."""
        try:
            marker = inspect_quarantine_path(self._path)
        except (SQLiteQuarantineMarkerError, OSError):
            return True
        return marker is not None

    def _run(self, coroutine: Coroutine[Any, Any, _ResultT]) -> _ResultT:
        """Run one async storage operation from a non-loop thread."""
        if not self._loop.is_running():
            coroutine.close()
            raise SQLiteMemoryServingError("sqlite storage event loop is not running")
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            coroutine.close()
            raise SQLiteMemoryServingError(
                "sqlite memory serving requires an async retrieve call or a worker thread"
            )
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        return future.result()

    def _load_rows(self, connection: sqlite3.Connection, ids_json: str) -> list[tuple[object, ...]]:
        rows = connection.execute(
            _METADATA_SELECT,
            (str(self._principal.owner_id), str(self._principal.tenant_id), ids_json),
        ).fetchall()
        return [tuple(row) for row in rows]

    async def _select_records(
        self, query: MemoryQuery, limit: int
    ) -> tuple[tuple[MemoryRecord, MemoryCandidate], ...]:
        local = self._local
        grant = getattr(local, "scope_grant", None)
        if not isinstance(grant, MemoryScopeGrant):
            grant = None
        selection = await self._reader.select(query, scope_grant=grant)
        if not selection.decision.allowed:
            return ()
        candidates = selection.candidates[:limit]
        if not candidates:
            return ()
        by_id = {candidate.memory_id: candidate for candidate in candidates}
        ids_json = json.dumps(
            [str(candidate.memory_id) for candidate in candidates],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        rows = await self._engine.submit_read(
            lambda connection: self._load_rows(connection, ids_json)
        )
        results: list[tuple[MemoryRecord, MemoryCandidate]] = []
        for row in rows:
            parsed = _record_from_row(row, self._principal)
            if parsed is None:
                continue
            record, record_digest, epoch, state, tombstoned = parsed
            candidate = by_id.get(record.memory_id)
            if candidate is None:
                continue
            if state != "active" or tombstoned:
                continue
            if record_digest != candidate.record_digest or epoch != candidate.epoch:
                continue
            results.append((record, candidate))
        order = {candidate.memory_id: index for index, candidate in enumerate(candidates)}
        results.sort(key=lambda item: order[item[0].memory_id])
        return tuple(results)

    def candidates(
        self,
        query: MemoryQuery,
        *,
        principal: Principal,
        now: datetime,
        limit: int,
    ) -> tuple[MemoryRecord, ...]:
        """Return bounded owner-scoped candidate records, never content."""
        del now  # The trusted reader clock is the only clock candidate selection uses.
        local = self._local
        local.records = {}
        local.candidates = {}
        local.contexts = {}
        if not self.enabled or limit < 1 or not self._same_principal(principal):
            return ()
        if self._quarantined():
            return ()
        try:
            selected = self._run(self._select_records(query, limit))
        except SQLiteMemoryServingError:
            raise
        except Exception:
            return ()
        if self._quarantined():
            return ()
        records: dict[UUID, MemoryRecord] = {}
        candidates: dict[UUID, MemoryCandidate] = {}
        result: list[MemoryRecord] = []
        for record, candidate in selected:
            records[record.memory_id] = record
            candidates[record.memory_id] = candidate
            result.append(record)
        local.records = records
        local.candidates = candidates
        return tuple(result)

    def hydrate(
        self,
        record: MemoryRecord,
        *,
        principal: Principal,
        now: datetime,
        max_chars: int,
    ) -> HydratedMemory:
        """Hydrate only the exact record object this adapter just selected."""
        del now  # The trusted hydrator clock is re-sampled inside hydration.
        if (
            not self.enabled
            or max_chars < 1
            or not self._same_principal(principal)
            or self._quarantined()
        ):
            return HydratedMemory(text="")
        local = self._local
        stored = getattr(local, "records", {}).get(record.memory_id)
        candidate = getattr(local, "candidates", {}).get(record.memory_id)
        if stored is not record or candidate is None:
            return HydratedMemory(text="")
        authorization = getattr(local, "contexts", {}).get(record.memory_id)
        if authorization is None:
            return HydratedMemory(text="")
        query, context = authorization
        grant = getattr(local, "scope_grant", None)
        if not isinstance(grant, MemoryScopeGrant):
            grant = None
        try:
            hydrated = self._run(
                self._hydrator.hydrate(
                    candidate,
                    query=query,
                    context=context,
                    scope_grant=grant,
                    max_chars=max_chars,
                )
            )
        except Exception:
            return HydratedMemory(text="")
        if not hydrated.decision.allowed or hydrated.hydrated is None:
            return HydratedMemory(text="")
        if self._quarantined():
            return HydratedMemory(text="")
        return HydratedMemory(text=hydrated.hydrated.text[:max_chars])

    def authorize_hydration(
        self,
        record: MemoryRecord,
        query: MemoryQuery,
        context: RetrievalContext,
        *,
        principal: Principal,
        now: datetime,
    ) -> bool:
        """Approve only the exact current record with matching provenance scope."""
        if (
            not self.enabled
            or not self._same_principal(principal)
            or now.tzinfo is None
            or now.utcoffset() is None
            or self._quarantined()
        ):
            return False
        local = self._local
        stored = getattr(local, "records", {}).get(record.memory_id)
        if stored is not record:
            return False
        if record.owner_id != principal.owner_id or record.tenant_id != principal.tenant_id:
            return False
        if record.expiry is None or now >= record.expiry:
            return False
        if record.retention_policy.consent is not RetentionConsent.EXPLICIT_OPT_IN:
            return False
        if record.retention_policy.policy_ref != principal.policy_ref:
            return False
        if context.purpose not in record.provenance.purposes:
            return False
        if context.destination not in record.provenance.destinations:
            return False
        contexts = getattr(local, "contexts", None)
        if not isinstance(contexts, dict):
            contexts = {}
            local.contexts = contexts
        contexts[record.memory_id] = (query, context)
        return True

    async def retrieve(
        self,
        query: MemoryQuery,
        *,
        principal: Principal,
        current_policy_version: int,
        now: datetime,
        context: RetrievalContext,
        scope_grant: MemoryScopeGrant | None = None,
        scope_authority: ScopeAuthority | None = None,
        max_candidates: int = MAX_CANDIDATES,
    ) -> MemoryRetrievalResult:
        """Serve one keyword query through ``retrieve_memory`` off the loop."""
        if scope_grant is not None and not isinstance(cast(object, scope_grant), MemoryScopeGrant):
            raise SQLiteMemoryServingError("scope_grant must be a validated MemoryScopeGrant")

        def _run() -> MemoryRetrievalResult:
            local = self._local
            local.scope_grant = scope_grant
            local.records = {}
            local.candidates = {}
            local.contexts = {}
            return retrieve_memory(
                query,
                principal=principal,
                current_policy_version=current_policy_version,
                now=now,
                context=context,
                candidates=self,
                hydrator=self,
                scope_grant=scope_grant,
                scope_authority=scope_authority,
                hydration_authority=self,
                max_candidates=max_candidates,
            )

        return await asyncio.to_thread(_run)


__all__ = [
    "SQLiteMemoryServing",
    "SQLiteMemoryServingError",
]
