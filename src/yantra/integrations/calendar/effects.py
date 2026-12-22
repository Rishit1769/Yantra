"""Sealed effect executor adapter for calendar backends.

Wraps one approved ``(CalendarBinding, EventMutation)`` per journal effect id
and translates the normalized :class:`EventResult` into bounded
``ExecutorReceipt`` evidence for ``DurableEffectCoordinator``. An UNKNOWN
outcome is preserved as dispatch-uncertain; it is never converted into a
success. Only a confirmed/updated/cancelled result settles as accepted, and
conflicts/denials/failures settle as provider-rejected.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Final, Protocol
from uuid import UUID

from yantra.runtime.durable_effects import ExecutorReceipt, SealedDispatch
from yantra.storage.effect_contract import (
    EffectEvidence,
    EvidenceKind,
    ReceiptOutcome,
    UncertaintyReason,
)

from .contract import (
    CalendarBinding,
    CalendarContractError,
    EventMutation,
    EventResult,
    EventState,
)

_PROVIDER_REFERENCE_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$")


class CalendarExecutorError(CalendarContractError):
    """The sealed dispatch has no exact approved calendar mutation or output."""


class CalendarBackend(Protocol):
    """Backend surface used by the sealed calendar executor."""

    async def apply_mutation(
        self,
        binding: CalendarBinding,
        mutation: EventMutation,
        *,
        effect_id: UUID | None = None,
    ) -> EventResult:
        """Perform one pre-approved calendar mutation."""

        ...


def _provider_reference(value: str | None) -> str | None:
    if value is None or not _PROVIDER_REFERENCE_PATTERN.fullmatch(value):
        return None
    return value


class CalendarEffectExecutor:
    """Trusted ``SealedEffectExecutor`` for one calendar backend.

    The host supplies the exact pre-approved binding and mutation keyed by the
    committed effect id; the executor never invents, widens or replays an
    effect and never retries automatically.
    """

    def __init__(
        self,
        backend: CalendarBackend,
        plan: Mapping[UUID, tuple[CalendarBinding, EventMutation]],
        *,
        utcnow: Callable[[], datetime] | None = None,
    ) -> None:
        self._backend = backend
        self._plan = dict(plan)
        self._utcnow = utcnow or (lambda: datetime.now(UTC))

    async def execute(self, dispatch: SealedDispatch, *, deadline: float) -> ExecutorReceipt:
        """Apply exactly the approved mutation and report bounded evidence."""

        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("calendar dispatch started after its deadline")
        entry = self._plan.get(dispatch.effect_id)
        if entry is None:
            raise CalendarExecutorError("no approved calendar mutation for this effect")
        binding, mutation = entry
        result = await self._backend.apply_mutation(binding, mutation, effect_id=dispatch.effect_id)
        observed_at = self._utcnow()
        digest_source = (
            f"calendar-event:{dispatch.effect_id}:{result.state.value}:"
            f"{result.provider_event_id or ''}:{result.version or ''}"
        )
        evidence_digest = hashlib.sha256(digest_source.encode("utf-8")).hexdigest()
        if result.state in {EventState.CONFIRMED, EventState.UPDATED, EventState.CANCELLED}:
            return ExecutorReceipt(
                outcome=ReceiptOutcome.ACCEPTED,
                evidence=EffectEvidence(
                    kind=EvidenceKind.PROVIDER_ACKNOWLEDGED,
                    evidence_digest=evidence_digest,
                    observed_at=observed_at,
                    provider_reference=_provider_reference(result.provider_event_id),
                ),
            )
        if result.state is EventState.UNKNOWN:
            return ExecutorReceipt(
                outcome=ReceiptOutcome.UNKNOWN,
                evidence=EffectEvidence(
                    kind=EvidenceKind.DISPATCH_UNCERTAIN,
                    evidence_digest=evidence_digest,
                    observed_at=observed_at,
                    provider_reference=None,
                ),
                uncertainty_reason=UncertaintyReason.OUTBOUND_ACCEPTANCE_UNKNOWN,
            )
        return ExecutorReceipt(
            outcome=ReceiptOutcome.FAILED,
            evidence=EffectEvidence(
                kind=EvidenceKind.PROVIDER_REJECTED,
                evidence_digest=evidence_digest,
                observed_at=observed_at,
                provider_reference=_provider_reference(result.provider_event_id),
            ),
        )


__all__ = [
    "CalendarBackend",
    "CalendarEffectExecutor",
    "CalendarExecutorError",
]
