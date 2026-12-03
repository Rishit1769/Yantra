"""Trusted host seam that dispatches one exactly approved consequential effect.

Status: implemented and unit-tested against local controlled fixtures. This is
a host/boundary seam, not a model tool, CLI command or provider client. It
performs no network work of its own and grants no credentials.

The engine keeps its existing in-process and fixed-worker paths for every
non-consequential tool. Only a call whose trusted exact decision carries the
``VERIFIED_DURABILITY`` condition is routed here, and only for a host-backed run
whose own :class:`~yantra.runtime.host.LocalHost` was opened with durable effect
support *and* an engine configured with a :class:`DurableEffectDispatch`. The
journal and live capability always come from that host; the seam cannot supply
them. This module then:

* samples the host's live durable-effect capability and fails closed when the
  emergency reserve has withdrawn it;
* binds the effect to the exact owner/tenant/run/task/account and the exact
  trusted policy version and authority epoch;
* asks the seam to prepare one operation for this invocation and refuses any
  that does not repeat the approved name, version, target, invocation, proposal
  digest and argument digest;
* provisions the trusted run lease and persists the single-use trusted approval
  through the SQLite effect journal;
* runs transactions A, B and C through the reviewed
  :class:`~yantra.runtime.durable_effects.DurableEffectCoordinator`, rechecking
  the approved registration, decision and arguments before the sealed call.

:class:`EffectDispatchTracker` records, from trusted journal calls only, that a
request may have left the host without a confirmed known receipt. The engine
reads it to terminate the run as ``OUTCOME_UNKNOWN``; no tool result code or
model output takes part in that classification.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from pydantic import JsonValue

from yantra.core.identity import Principal
from yantra.runtime.durable_effects import (
    DurableEffectCoordinator,
    DurableEffectResult,
    DurableEffectStatus,
    EffectJournalCommands,
    ExecutorReceipt,
    SealedDispatch,
    SealedEffectExecutor,
)
from yantra.storage.effect_contract import (
    ApprovalConsumption,
    ApprovalState,
    AuthorizeAttemptReceipt,
    AuthorizeAttemptRequest,
    EffectBinding,
    EffectState,
    LogicalEffect,
    ReceiptOutcome,
    RedeemClaimReceipt,
    RedeemClaimRequest,
    SettleAttemptReceipt,
    SettleAttemptRequest,
    SettlementReceipt,
    canonical_operation,
)
from yantra.storage.effect_sql import (
    EffectJournalError,
    LeaseFence,
    LeaseProvisioningRequest,
    OriginalRetryGrant,
    PreDispatchFailureReceipt,
    PreDispatchFailureRequest,
    TrustedApprovalGrant,
)
from yantra.storage.transitions import PersistenceCapabilities
from yantra.tools.approvals import ApprovalDecision, ApprovalRequest
from yantra.tools.execution import ExactDispatchBinding
from yantra.tools.policy import CanonicalResource, GrantProposal, proposal_digest


class DurableEffectDispatchError(EffectJournalError):
    """A trusted durable dispatch seam could not prove a safe dispatch."""

    code = "durable_effect_dispatch_error"


class DurableEffectUnavailable(DurableEffectDispatchError):
    """The live host capability no longer proves a durable effect journal."""

    code = "durable_effect_unavailable"


class DurableEffectToolStatus(StrEnum):
    """Bounded outcome class surfaced to the run loop for one effect."""

    SETTLED = "settled"
    NOT_DISPATCHED = "not_dispatched"
    UNKNOWN = "unknown"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class DurableEffectToolOutcome:
    """Sanitized, typed result of one durable effect dispatch.

    Only the bounded status and receipt outcome cross back into the run loop;
    provider references, arguments and payloads stay in the journal. An unknown
    or unavailable result is always error-shaped.
    """

    status: DurableEffectToolStatus
    outcome: ReceiptOutcome | None
    error_code: str | None
    message: str
    uncertainty_reason: str | None = None

    @property
    def is_error(self) -> bool:
        """True unless a known, successful receipt was committed."""
        return not (
            self.status is DurableEffectToolStatus.SETTLED
            and self.outcome in {ReceiptOutcome.ACCEPTED, ReceiptOutcome.CONFIRMED}
        )

    def as_tool_payload(self) -> dict[str, JsonValue]:
        """Return the bounded, sanitized tool result payload."""
        payload: dict[str, JsonValue] = {
            "effect": self.status.value,
            "outcome": None if self.outcome is None else self.outcome.value,
        }
        if self.uncertainty_reason is not None:
            payload["uncertainty_reason"] = self.uncertainty_reason
        return payload


class DurableEffectJournalPort(EffectJournalCommands, Protocol):
    """Effect journal commands plus the trusted provisioning writers."""

    async def provision_lease_fence(self, request: LeaseProvisioningRequest) -> LeaseFence:
        """Insert or rotate one live lease fence."""
        ...

    async def persist_trusted_approval(
        self,
        request: ApprovalRequest,
        decision: ApprovalDecision,
        *,
        binding: EffectBinding,
    ) -> TrustedApprovalGrant:
        """Persist one host-approved, single-use approval grant."""
        ...


class DurableEffectAuthority(Protocol):
    """The current run host's durable effect support.

    :class:`~yantra.runtime.host.LocalHostEffectSupport` is the implementation;
    the engine takes it from the host of the run, never from the dispatch seam.
    """

    @property
    def journal(self) -> DurableEffectJournalPort:
        """Return the host's owner-bound effect journal."""
        ...

    async def capability(self) -> PersistenceCapabilities:
        """Return the backend's live guarantees."""
        ...


@dataclass(frozen=True, slots=True)
class DurableEffectInvocation:
    """The one exactly approved invocation a host is asked to prepare.

    ``arguments`` is a private copy of the validated snapshot that was previewed
    and approved. ``arguments_sha256`` is the proposal's argument digest.
    """

    principal: Principal
    run_id: UUID
    invocation_id: UUID
    tool_name: str
    tool_version: int
    proposal: GrantProposal
    proposal_digest: str
    arguments: Mapping[str, JsonValue]
    arguments_sha256: str


@dataclass(frozen=True, slots=True)
class PreparedEffectOperation:
    """A sealed executor prepared for exactly one invocation.

    Every field except ``executor`` must repeat the invocation it was prepared
    for; any difference refuses the dispatch before the journal is written.
    """

    tool_name: str
    tool_version: int
    target: CanonicalResource
    invocation_id: UUID
    proposal_digest: str
    arguments_sha256: str
    executor: SealedEffectExecutor


class DurableEffectDispatch(Protocol):
    """Explicit host configuration for one durable consequential dispatch path.

    The object is constructed by the host composition and never parsed from
    model-visible configuration. The engine validates everything it returns
    against its own exact decision before use.
    """

    def binding(
        self, *, principal: Principal, run_id: UUID, proposal: GrantProposal
    ) -> EffectBinding:
        """Return the trusted exact effect binding for this proposal."""
        ...

    def lease_holder_id(self) -> UUID:
        """Return the trusted lease holder identity for this host."""
        ...

    def utcnow(self) -> datetime:
        """Return the trusted host clock used for authorization evidence."""
        ...

    def prepare(self, invocation: DurableEffectInvocation) -> PreparedEffectOperation:
        """Prepare the sealed operation for this one approved invocation."""
        ...


class EffectDispatchTracker:
    """Whether a request may have left the host without a confirmed receipt."""

    __slots__ = ("unresolved",)

    def __init__(self) -> None:
        self.unresolved = False


class _TrackingJournal:
    """Mark the tracker as soon as transaction B is attempted.

    From that point a lost, late or failed confirmation can no longer prove that
    nothing was sent, so only a confirmed known settlement clears the mark.
    """

    def __init__(self, journal: EffectJournalCommands, tracker: EffectDispatchTracker) -> None:
        self._journal = journal
        self._tracker = tracker

    async def authorize_effect_attempt(
        self,
        request: AuthorizeAttemptRequest,
        *,
        invocation_id: UUID,
        claim_id: UUID,
        original_retry_grant: OriginalRetryGrant | None = None,
    ) -> AuthorizeAttemptReceipt:
        return await self._journal.authorize_effect_attempt(
            request,
            invocation_id=invocation_id,
            claim_id=claim_id,
            original_retry_grant=original_retry_grant,
        )

    async def redeem_effect_claim(self, request: RedeemClaimRequest) -> RedeemClaimReceipt:
        self._tracker.unresolved = True
        return await self._journal.redeem_effect_claim(request)

    async def settle_effect_attempt(self, request: SettleAttemptRequest) -> SettleAttemptReceipt:
        return await self._journal.settle_effect_attempt(request)

    async def record_pre_dispatch_failure(
        self, request: PreDispatchFailureRequest
    ) -> PreDispatchFailureReceipt:
        return await self._journal.record_pre_dispatch_failure(request)


class _BoundExecutor:
    """Call a prepared executor only for the matching, still-current dispatch."""

    def __init__(
        self, operation: PreparedEffectOperation, still_current: Callable[[], bool]
    ) -> None:
        self._operation = operation
        self._still_current = still_current

    async def execute(self, dispatch: SealedDispatch, *, deadline: float) -> ExecutorReceipt:
        operation = self._operation
        if (
            dispatch.operation != operation.tool_name
            or dispatch.target != operation.target
            or dispatch.invocation_id != operation.invocation_id
            or dispatch.proposal_digest != operation.proposal_digest
            or dispatch.arguments_sha256 != operation.arguments_sha256
            or not self._still_current()
        ):
            # B already committed, so the coordinator records a conservative
            # unknown even though the prepared executor is never entered.
            raise DurableEffectDispatchError("sealed dispatch no longer matches its approval")
        return await operation.executor.execute(dispatch, deadline=deadline)


def _map_result(result: DurableEffectResult) -> DurableEffectToolOutcome:
    """Translate one coordinator result into a bounded tool outcome."""
    if result.status is DurableEffectStatus.SETTLED:
        receipt = result.settlement.receipt if result.settlement is not None else None
        if receipt is None or receipt.outcome is ReceiptOutcome.UNKNOWN:
            # Defensive: a settled result must carry a known receipt.
            return DurableEffectToolOutcome(
                status=DurableEffectToolStatus.UNKNOWN,
                outcome=None,
                error_code="tool_effect_uncertain",
                message="effect outcome is unresolved and requires reconciliation",
                uncertainty_reason="receipt_not_recorded",
            )
        if receipt.outcome in {ReceiptOutcome.ACCEPTED, ReceiptOutcome.CONFIRMED}:
            return DurableEffectToolOutcome(
                status=DurableEffectToolStatus.SETTLED,
                outcome=receipt.outcome,
                error_code=None,
                message="effect settled",
            )
        return DurableEffectToolOutcome(
            status=DurableEffectToolStatus.SETTLED,
            outcome=receipt.outcome,
            error_code="tool_effect_failed",
            message="effect was recorded with a non-success outcome",
        )
    if result.status is DurableEffectStatus.NOT_DISPATCHED:
        return DurableEffectToolOutcome(
            status=DurableEffectToolStatus.NOT_DISPATCHED,
            outcome=None,
            error_code="tool_effect_not_dispatched",
            message="effect was not dispatched",
        )
    reason = result.uncertainty_reason
    return DurableEffectToolOutcome(
        status=DurableEffectToolStatus.UNKNOWN,
        outcome=None,
        error_code="tool_effect_uncertain",
        message="effect outcome is unresolved and requires reconciliation",
        uncertainty_reason=None if reason is None else reason.value,
    )


def _require_matching_operation(
    operation: PreparedEffectOperation, invocation: DurableEffectInvocation
) -> None:
    if (
        operation.tool_name != invocation.tool_name
        or operation.tool_version != invocation.tool_version
        or operation.target != invocation.proposal.resource
        or operation.invocation_id != invocation.invocation_id
        or operation.proposal_digest != invocation.proposal_digest
        or operation.arguments_sha256 != invocation.arguments_sha256
    ):
        raise DurableEffectDispatchError(
            "prepared effect operation does not match the approved invocation"
        )


async def run_durable_effect(
    seam: DurableEffectDispatch,
    authority: DurableEffectAuthority,
    *,
    principal: Principal,
    run_id: UUID,
    approval_request: ApprovalRequest,
    approval_decision: ApprovalDecision,
    exact_binding: ExactDispatchBinding,
    arguments: Mapping[str, JsonValue],
    still_current: Callable[[], bool],
    tracker: EffectDispatchTracker,
    deadline: float,
    cancellation: Callable[[], bool] | None,
    settlement_allowance_seconds: float,
) -> DurableEffectToolOutcome:
    """Run one exactly approved consequential effect through A, B, C.

    Fails closed before any journal write when the live capability, exact
    binding, prepared operation or trusted input is not provable. Transaction A,
    not the in-memory approval store, is the authoritative single-use
    consumption. ``tracker.unresolved`` stays set after this returns or raises
    whenever a request may have left the host without a confirmed receipt.
    """
    proposal = exact_binding.proposal
    async with asyncio.timeout_at(deadline):
        capability = await authority.capability()
    if not capability.durable_effect_journal:
        raise DurableEffectUnavailable(
            "durable effect journal is unavailable under current reserve pressure"
        )

    binding = seam.binding(principal=principal, run_id=run_id, proposal=proposal)
    if (
        binding.owner_id != principal.owner_id
        or binding.tenant_id != principal.tenant_id
        or binding.run_id != run_id
        or binding.policy_version != exact_binding.policy_version
        or binding.authority_epoch != exact_binding.authority_epoch
        or binding.account != proposal.account
    ):
        raise DurableEffectDispatchError(
            "trusted effect binding does not match the exact dispatch binding"
        )

    invocation = DurableEffectInvocation(
        principal=principal,
        run_id=run_id,
        invocation_id=approval_request.invocation_id,
        tool_name=proposal.tool_name,
        tool_version=proposal.tool_version,
        proposal=proposal,
        proposal_digest=proposal_digest(proposal, binding.policy_version),
        arguments=arguments,
        arguments_sha256=proposal.arguments_sha256,
    )
    operation = seam.prepare(invocation)
    _require_matching_operation(operation, invocation)
    if not still_current():
        raise DurableEffectDispatchError("approved invocation changed before authorization")

    journal = authority.journal
    async with asyncio.timeout_at(deadline):
        lease = await journal.provision_lease_fence(
            LeaseProvisioningRequest(
                binding=binding,
                holder_id=seam.lease_holder_id(),
                expected_fence=0,
                expires_at=approval_request.expires_at,
            )
        )
        grant = await journal.persist_trusted_approval(
            approval_request, approval_decision, binding=binding
        )

    effect = LogicalEffect(
        effect_id=uuid4(),
        binding=binding,
        effect_class=proposal.effect_class,
        target=proposal.resource,
        operation=canonical_operation(proposal),
        proposal_digest=invocation.proposal_digest,
        idempotency_reference=None,
        state=EffectState.PROPOSED,
        current_attempt_sequence=0,
    )
    request = AuthorizeAttemptRequest(
        principal_id=principal.owner_id,
        effect=effect,
        proposal=proposal,
        decision=exact_binding.decision,
        approval=ApprovalConsumption(
            approval_id=approval_request.request_id,
            version=grant.version,
            expires_at=grant.expires_at,
            state=ApprovalState.GRANTED,
        ),
        lease_fence=lease,
        expected_version=0,
        authorized_at=seam.utcnow(),
    )

    coordinator = DurableEffectCoordinator(
        _TrackingJournal(journal, tracker),
        _BoundExecutor(operation, still_current),
        settlement_allowance_seconds=settlement_allowance_seconds,
        cancellation=cancellation,
        utcnow=seam.utcnow,
    )
    result = await coordinator.execute(
        request,
        invocation_id=approval_request.invocation_id,
        claim_id=uuid4(),
        deadline=deadline,
    )
    if result.status is not DurableEffectStatus.UNKNOWN:
        tracker.unresolved = False
    return _map_result(result)


def settled_receipt(result: DurableEffectResult) -> SettlementReceipt | None:
    """Return the committed known receipt of a settled result, if any."""
    if result.status is not DurableEffectStatus.SETTLED or result.settlement is None:
        return None
    return result.settlement.receipt


__all__ = [
    "DurableEffectAuthority",
    "DurableEffectDispatch",
    "DurableEffectDispatchError",
    "DurableEffectInvocation",
    "DurableEffectJournalPort",
    "DurableEffectToolOutcome",
    "DurableEffectToolStatus",
    "DurableEffectUnavailable",
    "EffectDispatchTracker",
    "PreparedEffectOperation",
    "run_durable_effect",
    "settled_receipt",
]
