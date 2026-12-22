"""Host-composed memory supplements for one model turn (§14.1-§14.4.1).

This adapter is the memory counterpart of the skill supplement adapter. A host
explicitly constructs it with one authenticated principal, the memory ports
that already enforce owner/tenant scope and hydration authority, a trusted host
query provider and the current policy-version source, then installs it as the
run's ``HostSupplementPort``.

Each turn the adapter:

* accepts only the predefined agent-turn purpose and the request's exact
  owner/tenant scope; any other request raises before any port is touched;
* returns an empty tuple without calling any port when disabled or when the
  host query provider declines to supply a query;
* bounds the host query by ``request.remaining_input_tokens`` and the assembled
  supplement ceiling, then runs the existing :func:`retrieve_memory` pipeline
  through the host ports, calling the async ``retrieve`` method when the port
  exposes one instead of running synchronous port calls on the loop thread;
* renders each hit as a lower-trust ``External`` user-role ``memory``
  supplement. It never writes memory, never creates a system/developer message
  and never grants or alters tool authorization.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from typing import cast
from uuid import UUID

from yantra.context.assembly import MAX_HOST_SUPPLEMENTS, HostSupplement
from yantra.context.segments import SegmentKind
from yantra.core.errors import YantraError
from yantra.core.identity import Principal
from yantra.core.lineage import Classification
from yantra.core.messages import ProvenanceSource
from yantra.memory.contracts import MemoryQuery, MemoryRecord
from yantra.memory.retrieval import (
    HydrationAuthority,
    MemoryCandidatePort,
    MemoryHydrationPort,
    MemoryRetrievalResult,
    RetrievalContext,
    retrieve_memory,
)
from yantra.runtime.supplements import (
    SupplementPurpose,
    SupplementRequest,
)


class MemorySupplementError(YantraError):
    """Base class for host-composed memory supplement failures."""

    code = "memory_supplement_error"


class MemorySupplementInvalidError(MemorySupplementError):
    """A configuration, request or port result is invalid or out of bounds."""

    code = "memory_supplement_invalid"


class _RecordingCandidatePort:
    """Pass-through candidate port that captures metadata for the hits."""

    def __init__(self, inner: MemoryCandidatePort) -> None:
        self._inner = inner
        self.records: dict[UUID, MemoryRecord] = {}

    def candidates(
        self,
        query: MemoryQuery,
        *,
        principal: Principal,
        now: datetime,
        limit: int,
    ) -> Iterable[MemoryRecord]:
        selected = self._inner.candidates(query, principal=principal, now=now, limit=limit)
        for record in selected:
            if isinstance(record, MemoryRecord):  # pyright: ignore[reportUnnecessaryIsInstance]
                self.records[record.memory_id] = record
        return selected


def _require_aware_reading(value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise MemorySupplementInvalidError("the trusted clock must return an aware datetime")
    return value


def _require_policy_version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise MemorySupplementInvalidError(
            "the policy version source must return a positive integer"
        )
    return value


def _require_request_scope(request: object, principal: Principal) -> SupplementRequest:
    if not isinstance(request, SupplementRequest):
        raise MemorySupplementInvalidError("a SupplementRequest is required")
    if request.purpose is not SupplementPurpose.AGENT_MODEL_TURN:
        raise MemorySupplementInvalidError("only the predefined agent-turn purpose is accepted")
    if request.owner_id != principal.owner_id or request.tenant_id != principal.tenant_id:
        raise MemorySupplementInvalidError("the supplement request is outside the bound principal")
    return request


class MemorySupplementAdapter:
    """Host-owned, per-turn adapter from ``retrieve_memory`` hits to supplements.

    Construction captures the trusted principal, ports, providers, clock and
    retrieval context. Nothing is retrieved at construction and nothing is
    cached across turns, so revocation or policy loss is observed on the next
    turn.
    """

    def __init__(
        self,
        *,
        principal: object,
        query_provider: Callable[[SupplementRequest], MemoryQuery | None],
        clock: Callable[[], datetime],
        policy_version_provider: Callable[[], int],
        context: object,
        memory: object | None = None,
        candidates: object | None = None,
        hydrator: object | None = None,
        hydration_authority: object | None = None,
        enabled: object = True,
    ) -> None:
        if not isinstance(principal, Principal):
            raise MemorySupplementInvalidError("an authenticated Principal is required")
        if not isinstance(context, RetrievalContext):
            raise MemorySupplementInvalidError("a RetrievalContext is required")
        if not isinstance(enabled, bool):
            raise MemorySupplementInvalidError("enabled must be a boolean")
        if not callable(query_provider):
            raise MemorySupplementInvalidError("query_provider must be callable")
        if not callable(clock):
            raise MemorySupplementInvalidError("clock must be callable")
        if not callable(policy_version_provider):
            raise MemorySupplementInvalidError("policy_version_provider must be callable")

        if memory is not None:
            if candidates is not None or hydrator is not None:
                raise MemorySupplementInvalidError(
                    "provide either one memory port or separate candidate/hydrator ports"
                )
            candidates_port = memory
            hydrator_port = memory
        else:
            if candidates is None or hydrator is None:
                raise MemorySupplementInvalidError(
                    "a candidate port and a hydration port are required"
                )
            candidates_port = candidates
            hydrator_port = hydrator

        if not callable(getattr(candidates_port, "candidates", None)):
            raise MemorySupplementInvalidError("the candidate port must expose candidates")
        if not callable(getattr(hydrator_port, "hydrate", None)):
            raise MemorySupplementInvalidError("the hydration port must expose hydrate")

        authority: object | None
        if hydration_authority is not None:
            authority = hydration_authority
        elif callable(
            getattr(memory if memory is not None else candidates_port, "authorize_hydration", None)
        ):
            authority = memory if memory is not None else candidates_port
        else:
            authority = None
        if authority is not None and not callable(getattr(authority, "authorize_hydration", None)):
            raise MemorySupplementInvalidError(
                "the hydration authority must expose authorize_hydration"
            )

        self._principal = principal
        self._query_provider = query_provider
        self._clock = clock
        self._policy_version_provider = policy_version_provider
        self._context = context
        self._memory = memory
        self._candidates = cast("MemoryCandidatePort", candidates_port)
        self._hydrator = cast("MemoryHydrationPort", hydrator_port)
        self._authority = cast("HydrationAuthority | None", authority)
        self._enabled = enabled

    async def supplements_for_turn(self, request: SupplementRequest) -> tuple[HostSupplement, ...]:
        """Return bounded lower-trust memory supplements for exactly this turn."""
        checked = _require_request_scope(request, self._principal)
        if not self._enabled:
            return ()
        if checked.remaining_input_tokens < 1:
            return ()

        provided = self._query_provider(checked)
        if provided is None:
            return ()
        if not isinstance(provided, MemoryQuery):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise MemorySupplementInvalidError("query_provider must return a MemoryQuery or None")

        token_budget = min(provided.token_budget, checked.remaining_input_tokens)
        max_results = min(provided.max_results, MAX_HOST_SUPPLEMENTS)
        if token_budget < 1:
            return ()
        query = provided.model_copy(
            update={"token_budget": token_budget, "max_results": max_results}
        )

        now = _require_aware_reading(self._clock())
        policy_version = _require_policy_version(self._policy_version_provider())
        result, records = await self._retrieve(query, now=now, policy_version=policy_version)

        retrieved_at = _require_aware_reading(self._clock())
        supplements: list[HostSupplement] = []
        for hit in result.hits[:MAX_HOST_SUPPLEMENTS]:
            record = records.get(hit.record_id)
            if record is not None:
                sensitivity = record.sensitivity
                source_version = record.provenance.source_version
            else:
                # Ports whose async retrieve returns only hits carry no record
                # classification; label conservatively (credentials were
                # already denied by retrieval) so downstream handling never
                # understates sensitivity.
                sensitivity = Classification.SENSITIVE
                source_version = hit.provenance_digest[:16] if hit.provenance_digest else "1"
            if sensitivity is Classification.CREDENTIAL or not hit.snippet:
                continue
            supplements.append(
                HostSupplement(
                    kind=SegmentKind.MEMORY,
                    owner_id=self._principal.owner_id,
                    tenant_id=self._principal.tenant_id,
                    source_ref=f"memory:{hit.record_id}",
                    source_version=source_version,
                    retrieved_at=retrieved_at,
                    sensitivity=sensitivity,
                    provenance=ProvenanceSource.EXTERNAL,
                    text=hit.snippet,
                )
            )
        return tuple(supplements)

    async def _retrieve(
        self, query: MemoryQuery, *, now: datetime, policy_version: int
    ) -> tuple[MemoryRetrievalResult, dict[UUID, MemoryRecord]]:
        """Run the existing retrieval pipeline through the configured ports."""
        retrieve_async = getattr(self._memory, "retrieve", None)
        if callable(retrieve_async):
            async_retrieve = cast("Callable[..., Awaitable[MemoryRetrievalResult]]", retrieve_async)
            result = await async_retrieve(
                query,
                principal=self._principal,
                current_policy_version=policy_version,
                now=now,
                context=self._context,
            )
            if not isinstance(result, MemoryRetrievalResult):  # pyright: ignore[reportUnnecessaryIsInstance]
                raise MemorySupplementInvalidError("memory port returned an invalid result")
            return result, {}

        recorder = _RecordingCandidatePort(self._candidates)

        def _run() -> MemoryRetrievalResult:
            return retrieve_memory(
                query,
                principal=self._principal,
                current_policy_version=policy_version,
                now=now,
                context=self._context,
                candidates=recorder,
                hydrator=self._hydrator,
                hydration_authority=self._authority,
            )

        result = await asyncio.to_thread(_run)
        return result, recorder.records


__all__ = [
    "MemorySupplementAdapter",
    "MemorySupplementError",
    "MemorySupplementInvalidError",
]
