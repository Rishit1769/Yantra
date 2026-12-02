"""Host-only coordinator that runs one approved effect through A, B and C.

Status: implemented and unit-tested against local controlled fixtures. It is a
host/boundary seam, not a model tool, CLI command or transport endpoint, and it
performs no network work of its own.

What this module guarantees
---------------------------
``DurableEffectCoordinator.execute`` joins the reviewed journal commands for one
exact, host-approved effect:

* transaction A authorizes the attempt and mints the single-use claim;
* transaction B redeems that exact claim and commits outbound intent;
* the trusted, sealed executor is a natively ``async`` host component invoked
  **outside every SQL transaction**, only after A and B confirmed, only with the
  exact committed claim, and only while the single monotone deadline and the
  cooperative cancellation signal still permit it; its await is bounded by the
  same deadline and a late task is cancelled, drained or observed;
* transaction C settles the receipt, and the caller only sees ``SETTLED`` once
  C returned that exact receipt.

It never dispatches on a claim it did not redeem, never invokes the executor
twice, never retries automatically, never replays a redeemed claim and never
re-mints a claim. A failure, timeout or cancellation *after* B is conservatively
unknown: the coordinator persists a minimal dispatch-uncertain settlement on the
reserved lane when storage still confirms it, and otherwise returns the same
typed unknown with ``uncertainty_recorded`` false rather than guessing an
outcome.

Deadline model
--------------
One absolute monotone deadline (``deadline``, a ``loop.time()`` value) is
supplied per call and must be finite; a NaN or infinite value fails closed
before any write. Authorization, redemption and dispatch admission must start
inside it, and the executor's await is bounded by it too. A journal command that
does not confirm inside its bound is abandoned and raises
:class:`DurableEffectDeadlineExceeded` without claiming what was written.
Terminal settlement (and the pre-dispatch revocation) may use one finite
:data:`DEFAULT_SETTLEMENT_ALLOWANCE_SECONDS` grace beyond the deadline, because
a timeout or cancellation must still be able to record its outcome. The grace is
a persistence allowance, never extra dispatch time. A coroutine is only created
once its own bound is known to be live, so an expired call never leaks an
unawaited coroutine.

Trust boundary
--------------
* The caller supplies typed, frozen evidence only: an ``AuthorizeAttemptRequest``
  (exact proposal, decision, approval, lease and effect binding), a host-generated
  ``invocation_id``/``claim_id``, the deadline and, where the original
  authorization provided one, the host-verified
  :class:`~yantra.storage.effect_sql.OriginalRetryGrant`.
* The executor is a trusted host component with an ``async def execute`` method.
  It receives an immutable :class:`SealedDispatch` that repeats the committed
  claim and the exact target, operation, argument digest and proposal digest,
  plus the same absolute monotone ``deadline`` so it can bound its own I/O. A
  result can only settle through transaction C, which re-validates evidence
  against the persisted intent; a malformed return value is never attributed as
  a result.
* The coordinator has no configuration for real providers or credentials. Tests
  use controlled in-process fixtures.
"""

from __future__ import annotations

import asyncio
import inspect
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Final, Protocol, TypeVar, cast
from uuid import UUID

from yantra.storage.effect_contract import (
    AttemptState,
    AuthorizeAttemptReceipt,
    AuthorizeAttemptRequest,
    DispatchClaim,
    EffectEvidence,
    EffectState,
    EvidenceKind,
    ReceiptOutcome,
    RedeemClaimReceipt,
    RedeemClaimRequest,
    SettleAttemptReceipt,
    SettleAttemptRequest,
    SettlementReceipt,
    UncertaintyReason,
    canonical_operation,
    effect_contract_digest,
)
from yantra.storage.effect_sql import (
    EffectJournalError,
    OriginalRetryGrant,
    PreDispatchFailureReceipt,
    PreDispatchFailureRequest,
)
from yantra.tools.policy import CanonicalResource

#: One terminal settlement may finish inside a short fixed grace after the
#: monotone deadline, so a timeout or cancellation can still record an outcome.
DEFAULT_SETTLEMENT_ALLOWANCE_SECONDS: Final = 5.0
#: Upper bound on that grace; a caller cannot mint an effectively unbounded one.
MAX_SETTLEMENT_ALLOWANCE_SECONDS: Final = 60.0
#: How long an abandoned executor task is drained before it is left observed but
#: detached. This is cleanup, never extra dispatch time.
EXECUTOR_DRAIN_SECONDS: Final = 1.0

#: Stable domain tags for the bounded evidence this module writes itself.
_COORDINATOR_PRE_DISPATCH_TAG: Final = "durable_effect_pre_dispatch"
_COORDINATOR_UNKNOWN_TAG: Final = "durable_effect_unknown"

_ResultT = TypeVar("_ResultT")


class DurableEffectError(EffectJournalError):
    """Coordinator refusal or integrity failure; no executor was invoked."""

    code = "durable_effect_error"


class DurableEffectCancelled(DurableEffectError):
    """Cooperative cancellation was observed before any journal write."""

    code = "durable_effect_cancelled"


class DurableEffectDeadlineExceeded(DurableEffectError):
    """The monotone deadline expired before a journal step could confirm.

    The abandoned writer command may still commit; callers must treat the
    journal, not this error, as the source of truth.
    """

    code = "durable_effect_deadline_exceeded"


class DurableEffectIntegrityError(DurableEffectError):
    """The journal contradicted the approved effect or a dispatched receipt.

    Raised before dispatch when A or B disagree with the approved effect, and
    after transaction C when its committed receipt is not the one just
    submitted. Nothing is guessed in either case; the journal stays
    authoritative.
    """

    code = "durable_effect_integrity_error"


class DurableEffectStatus(StrEnum):
    """Where the coordinated effect finished."""

    #: Transaction C committed a known receipt; read ``settlement.receipt``.
    SETTLED = "settled"
    #: No external request could have left the host; a pre-dispatch proof may
    #: have been recorded.
    NOT_DISPATCHED = "not_dispatched"
    #: A request may have left the host and no known receipt was confirmed.
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class SealedDispatch:
    """The exact committed request a trusted executor may perform.

    Every field is repeated from durable evidence: the redeemed claim digest,
    the effect's immutable proposal digest and idempotency reference, the
    approved canonical target and the proposal's exact tool name. The argument
    digest is the proposal's ``arguments_sha256``; raw arguments never enter
    this layer.
    """

    effect_id: UUID
    invocation_id: UUID
    attempt_sequence: int
    claim_digest: str
    proposal_digest: str
    target: CanonicalResource
    operation: str
    arguments_sha256: str
    idempotency_reference: str | None
    effect_version: int
    intent_digest: str

    def digest(self) -> str:
        """Return a stable digest of this sealed dispatch."""
        return effect_contract_digest(
            {
                "arguments_sha256": self.arguments_sha256,
                "attempt_sequence": self.attempt_sequence,
                "claim_digest": self.claim_digest,
                "effect_id": str(self.effect_id),
                "effect_version": self.effect_version,
                "idempotency_reference": self.idempotency_reference,
                "intent_digest": self.intent_digest,
                "invocation_id": str(self.invocation_id),
                "operation": self.operation,
                "proposal_digest": self.proposal_digest,
                "target_kind": self.target.kind.value,
                "target_identifier": self.target.identifier,
            }
        )


@dataclass(frozen=True, slots=True)
class ExecutorReceipt:
    """One trusted executor outcome, offered to transaction C as evidence.

    Transaction C still validates the outcome/evidence combination and the
    committed outbound intent, so this shape cannot settle an effect the journal
    did not admit.
    """

    outcome: ReceiptOutcome
    evidence: EffectEvidence
    uncertainty_reason: UncertaintyReason | None = None


class SealedEffectExecutor(Protocol):
    """The only component allowed to cross the external boundary.

    ``execute`` is natively asynchronous and runs outside every SQL transaction,
    after transactions A and B committed and after the deadline/cancellation
    checks. It receives the same absolute monotone ``deadline`` so it can bound
    its own I/O. Implementations are supplied by the host and are trusted; the
    coordinator refuses any result that contradicts the committed attempt and
    never blocks the caller past ``deadline`` on a non-cooperative task.
    """

    async def execute(self, dispatch: SealedDispatch, *, deadline: float) -> ExecutorReceipt:
        """Perform exactly one sealed dispatch and return its receipt evidence."""
        ...


class EffectJournalCommands(Protocol):
    """The journal commands the coordinator needs (structural subset)."""

    async def authorize_effect_attempt(
        self,
        request: AuthorizeAttemptRequest,
        *,
        invocation_id: UUID,
        claim_id: UUID,
        original_retry_grant: OriginalRetryGrant | None = None,
    ) -> AuthorizeAttemptReceipt:
        """Commit transaction A."""
        ...

    async def redeem_effect_claim(self, request: RedeemClaimRequest) -> RedeemClaimReceipt:
        """Commit transaction B."""
        ...

    async def settle_effect_attempt(self, request: SettleAttemptRequest) -> SettleAttemptReceipt:
        """Commit transaction C."""
        ...

    async def record_pre_dispatch_failure(
        self, request: PreDispatchFailureRequest
    ) -> PreDispatchFailureReceipt:
        """Commit a proven before-B non-dispatch."""
        ...


@dataclass(frozen=True, slots=True)
class DurableEffectResult:
    """Typed outcome of one coordinated effect; never implies a hidden retry."""

    status: DurableEffectStatus
    claim: DispatchClaim
    settlement: SettleAttemptReceipt | None = None
    pre_dispatch: PreDispatchFailureReceipt | None = None
    uncertainty_reason: UncertaintyReason | None = None

    def __post_init__(self) -> None:
        if self.status is DurableEffectStatus.SETTLED:
            if self.settlement is None or self.pre_dispatch is not None:
                raise ValueError("a settled result requires exactly one committed receipt")
            if self.settlement.receipt.outcome is ReceiptOutcome.UNKNOWN:
                raise ValueError("an unknown receipt cannot be reported as settled")
            if self.uncertainty_reason is not None:
                raise ValueError("a settled result carries no uncertainty reason")
        elif self.status is DurableEffectStatus.NOT_DISPATCHED:
            if self.settlement is not None or self.uncertainty_reason is not None:
                raise ValueError("a non-dispatched result carries no settlement or uncertainty")
        else:
            if self.pre_dispatch is not None or self.uncertainty_reason is None:
                raise ValueError("an unknown result requires a reason and no pre-dispatch proof")
            if self.settlement is not None and (
                self.settlement.receipt.outcome is not ReceiptOutcome.UNKNOWN
            ):
                raise ValueError("an unknown result may only carry an unknown settlement")

    @property
    def uncertainty_recorded(self) -> bool:
        """True only when transaction C committed the dispatch-uncertain receipt."""
        return self.status is DurableEffectStatus.UNKNOWN and self.settlement is not None


def _consume_task(task: asyncio.Task[object]) -> None:
    """Retrieve an abandoned task's outcome so asyncio never warns about it."""
    if task.cancelled():
        return
    task.exception()


class DurableEffectCoordinator:
    """Run one host-approved effect through A, B, the executor and C."""

    def __init__(
        self,
        journal: EffectJournalCommands,
        executor: SealedEffectExecutor,
        *,
        settlement_allowance_seconds: float = DEFAULT_SETTLEMENT_ALLOWANCE_SECONDS,
        cancellation: Callable[[], bool] | None = None,
        monotone: Callable[[], float] | None = None,
        utcnow: Callable[[], datetime] | None = None,
    ) -> None:
        if not 0.0 < settlement_allowance_seconds <= MAX_SETTLEMENT_ALLOWANCE_SECONDS:
            raise ValueError(
                "settlement allowance must be greater than 0 and at most "
                f"{MAX_SETTLEMENT_ALLOWANCE_SECONDS} seconds"
            )
        self._journal = journal
        self._executor = executor
        self._settlement_allowance = settlement_allowance_seconds
        self._cancellation = cancellation
        self._monotone = monotone or (lambda: asyncio.get_running_loop().time())
        self._utcnow = utcnow or (lambda: datetime.now(UTC))

    async def execute(
        self,
        request: AuthorizeAttemptRequest,
        *,
        invocation_id: UUID,
        claim_id: UUID,
        deadline: float,
        original_retry_grant: OriginalRetryGrant | None = None,
    ) -> DurableEffectResult:
        """Run A, B, the sealed executor and C for one exact approved effect.

        ``deadline`` is an absolute monotone value (``loop.time()`` based) and
        must be finite. The executor is only invoked after A and B confirm,
        only while ``deadline`` and the cancellation signal still permit
        dispatch, and its await is bounded by that same deadline.
        """
        self._require_finite_deadline(deadline)
        if self._cancelled():
            raise DurableEffectCancelled("effect was cancelled before authorization")
        self._require_live_deadline(deadline, "authorization")

        authorized = await self._commit_bounded(
            lambda: self._journal.authorize_effect_attempt(
                request,
                invocation_id=invocation_id,
                claim_id=claim_id,
                original_retry_grant=original_retry_grant,
            ),
            bound=deadline,
            what="authorization",
        )
        claim = authorized.claim
        self._require_authorized_claim(
            request,
            authorized,
            invocation_id=invocation_id,
            claim_id=claim_id,
        )
        if self._cancelled() or self._monotone() >= deadline:
            return await self._record_not_dispatched(
                authorized,
                reason="deadline" if not self._cancelled() else "cancellation",
                bound=deadline,
            )

        redeemed = await self._commit_bounded(
            lambda: self._journal.redeem_effect_claim(self._redeem_request(request, claim)),
            bound=deadline,
            what="redemption",
        )
        self._require_redeemed_intent(request, claim, redeemed)

        if self._cancelled() or self._monotone() >= deadline:
            return await self._record_unknown(
                request,
                claim,
                redeemed,
                reason=UncertaintyReason.OUTBOUND_ACCEPTANCE_UNKNOWN,
                bound=deadline,
            )

        dispatch = SealedDispatch(
            effect_id=claim.effect_id,
            invocation_id=claim.invocation_id,
            attempt_sequence=claim.attempt_sequence,
            claim_digest=claim.digest(),
            proposal_digest=request.effect.proposal_digest,
            target=request.proposal.resource,
            operation=canonical_operation(request.proposal),
            arguments_sha256=request.proposal.arguments_sha256,
            idempotency_reference=request.effect.idempotency_reference,
            effect_version=redeemed.committed_version,
            intent_digest=redeemed.outbound_intent.digest(),
        )
        try:
            executed = await self._dispatch(dispatch, deadline=deadline)
        except asyncio.CancelledError:
            # A caller cancellation cannot undo a committed outbound intent.
            # Record the conservative unknown, then preserve cancellation.
            await self._record_unknown(
                request,
                claim,
                redeemed,
                reason=UncertaintyReason.OUTBOUND_ACCEPTANCE_UNKNOWN,
                bound=deadline,
            )
            raise

        if executed is None:
            # Timeout, executor exception, or a malformed async return value: no
            # trustworthy evidence, so the outcome is conservatively unknown.
            return await self._record_unknown(
                request,
                claim,
                redeemed,
                reason=UncertaintyReason.OUTBOUND_ACCEPTANCE_UNKNOWN,
                bound=deadline,
            )
        receipt = self._known_receipt(claim, executed)
        if receipt is None:
            return await self._record_unknown(
                request,
                claim,
                redeemed,
                reason=UncertaintyReason.OUTBOUND_ACCEPTANCE_UNKNOWN,
                bound=deadline,
            )
        if receipt.outcome is ReceiptOutcome.UNKNOWN:
            # The executor supplied valid unknown evidence. Record it on the
            # reserved lane and report UNKNOWN; never construct SETTLED from an
            # unknown receipt.
            return await self._record_unknown(
                request,
                claim,
                redeemed,
                reason=receipt.uncertainty_reason or UncertaintyReason.OUTBOUND_ACCEPTANCE_UNKNOWN,
                bound=deadline,
                receipt=receipt,
            )
        try:
            settled = await self._commit_bounded(
                lambda: self._journal.settle_effect_attempt(
                    SettleAttemptRequest(
                        binding=request.effect.binding,
                        effect_id=claim.effect_id,
                        invocation_id=claim.invocation_id,
                        attempt_sequence=claim.attempt_sequence,
                        claim_digest=claim.digest(),
                        expected_attempt_state=AttemptState.REDEEMED,
                        receipt=receipt,
                        expected_version=redeemed.committed_version,
                        continuation=None,
                    )
                ),
                bound=deadline + self._settlement_allowance,
                what="settlement",
                settlement=True,
            )
            self._require_settled_receipt(receipt, settled)
        except asyncio.CancelledError:
            raise
        except Exception:
            return DurableEffectResult(
                status=DurableEffectStatus.UNKNOWN,
                claim=claim,
                uncertainty_reason=UncertaintyReason.RECEIPT_NOT_RECORDED,
            )
        return DurableEffectResult(
            status=DurableEffectStatus.SETTLED,
            claim=claim,
            settlement=settled,
        )

    # ------------------------------------------------------------------
    # Bounded writer waits, async dispatch and deadline handling
    # ------------------------------------------------------------------

    def _cancelled(self) -> bool:
        return self._cancellation is not None and self._cancellation()

    def _require_finite_deadline(self, deadline: object) -> None:
        """Fail closed on a NaN, infinite or non-numeric monotone deadline."""
        if isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
            raise DurableEffectError("deadline must be a finite absolute monotone value")
        if not math.isfinite(deadline):
            raise DurableEffectError("deadline must be a finite absolute monotone value")

    def _require_live_deadline(self, deadline: float, what: str) -> None:
        if self._monotone() >= deadline:
            raise DurableEffectDeadlineExceeded(f"{what} did not start before the deadline")

    def _remaining(self, bound: float) -> float:
        return bound - self._monotone()

    async def _commit_bounded(
        self,
        factory: Callable[[], Awaitable[_ResultT]],
        *,
        bound: float,
        what: str,
        settlement: bool = False,
    ) -> _ResultT:
        """Confirm one writer command inside an absolute monotone bound.

        The coroutine is built only once its bound is known to be live, so an
        already-expired wait can never leak an unawaited coroutine. The command
        runs in its own task so a queue or writer stall cannot hold the caller
        past its bound. An abandoned command may still commit, so the raised
        error never claims what was (not) written.
        """
        remaining = self._remaining(bound)
        if remaining <= 0:
            raise DurableEffectDeadlineExceeded(f"{what} did not start before its bound")
        task: asyncio.Task[_ResultT] = asyncio.ensure_future(factory())
        try:
            try:
                done, _ = await asyncio.wait({task}, timeout=remaining)
            except asyncio.CancelledError:
                if settlement:
                    # Give the terminal commit its documented allowance to
                    # confirm before propagating the cancellation.
                    await self._drain_commit(task, bound)
                raise
            if not done:
                raise DurableEffectDeadlineExceeded(f"{what} did not confirm before its bound")
            return task.result()
        finally:
            if not task.done():
                task.cancel()
                task.add_done_callback(_consume_task)

    async def _drain_commit(self, task: asyncio.Task[_ResultT], bound: float) -> None:
        """Wait one bounded grace for a settlement commit after cancellation.

        A second cancellation ends the grace immediately: the journal, not the
        caller, remains the source of truth for what committed.
        """
        remaining = self._remaining(bound)
        if remaining <= 0:
            task.add_done_callback(_consume_task)
            return
        try:
            await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError:
            task.add_done_callback(_consume_task)

    async def _dispatch(
        self,
        dispatch: SealedDispatch,
        *,
        deadline: float,
    ) -> ExecutorReceipt | None:
        """Await the trusted executor inside the same dispatch deadline.

        Returns a receipt only when the executor finished before ``deadline``
        and returned the contract type. A timeout, executor exception,
        cancellation of the executor's own task, or a malformed async return
        value all yield ``None`` so the caller records a conservative unknown.
        Cancellation of *this* call is propagated only after the executor task
        is cancelled and drained or safely observed.
        """
        remaining = self._remaining(deadline)
        if remaining <= 0:
            # Do not even build the coroutine: nothing was scheduled, so there
            # is nothing to leak.
            return None
        coroutine = self._executor.execute(dispatch, deadline=deadline)
        if not inspect.iscoroutine(coroutine):
            # A synchronous or otherwise malformed executor may already have
            # crossed the boundary; no evidence can be attributed to it.
            return None
        task: asyncio.Task[ExecutorReceipt] = asyncio.ensure_future(coroutine)
        try:
            done, _ = await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError:
            await self._abandon_executor(task)
            raise
        if not done:
            await self._abandon_executor(task)
            return None
        if task.cancelled():
            return None
        try:
            raw: object = cast(object, task.result())
        except asyncio.CancelledError:
            return None
        except Exception:
            # The trusted executor failed. No trustworthy evidence exists, so
            # the caller must record a conservative unknown rather than guess.
            return None
        if not isinstance(raw, ExecutorReceipt):
            return None
        return raw

    async def _abandon_executor(self, task: asyncio.Task[ExecutorReceipt]) -> None:
        """Cancel a late executor task and drain it briefly; never past the drain bound.

        A task that ignores cancellation is left observed and detached rather
        than blocking the run past its absolute deadline; the bounded evidence
        already recorded by transaction B remains authoritative.
        """
        task.cancel()
        try:
            await asyncio.wait({task}, timeout=EXECUTOR_DRAIN_SECONDS)
        except asyncio.CancelledError:
            task.add_done_callback(_consume_task)
            raise
        if not task.done():
            task.add_done_callback(_consume_task)
        else:
            _consume_task(task)

    # ------------------------------------------------------------------
    # Commit validation
    # ------------------------------------------------------------------

    def _require_authorized_claim(
        self,
        request: AuthorizeAttemptRequest,
        authorized: AuthorizeAttemptReceipt,
        *,
        invocation_id: UUID,
        claim_id: UUID,
    ) -> None:
        """Refuse a committed claim that is not the exact approved claim."""
        claim = authorized.claim
        if authorized.effect_state is not EffectState.AUTHORIZED:
            raise DurableEffectIntegrityError("authorization did not commit an authorized effect")
        if claim.invocation_id != invocation_id:
            raise DurableEffectIntegrityError(
                "committed claim does not match the passed invocation id"
            )
        if claim.claim_id != claim_id:
            raise DurableEffectIntegrityError("committed claim does not match the passed claim id")
        if claim.binding != request.effect.binding:
            raise DurableEffectIntegrityError("committed claim belongs to a different binding")
        if claim.effect_id != request.effect.effect_id:
            raise DurableEffectIntegrityError("committed claim belongs to a different effect")
        if claim.invocation_id != authorized.attempt.invocation_id:
            raise DurableEffectIntegrityError("committed claim does not match its attempt")
        if claim.attempt_sequence != authorized.attempt.sequence:
            raise DurableEffectIntegrityError("committed claim does not match its attempt")
        if claim.proposal_digest != request.effect.proposal_digest:
            raise DurableEffectIntegrityError("committed claim does not bind the approved proposal")
        if claim.attempt_sequence != request.effect.current_attempt_sequence + 1:
            raise DurableEffectIntegrityError("committed claim is not the next attempt")

    def _require_redeemed_intent(
        self,
        request: AuthorizeAttemptRequest,
        claim: DispatchClaim,
        redeemed: RedeemClaimReceipt,
    ) -> None:
        """Refuse to dispatch unless B committed the exact claim and an intent."""
        intent = redeemed.outbound_intent
        if redeemed.claim_digest != claim.digest():
            raise DurableEffectIntegrityError("redemption committed a different claim")
        if intent.effect_id != claim.effect_id or intent.invocation_id != claim.invocation_id:
            raise DurableEffectIntegrityError("outbound intent belongs to a different attempt")
        if intent.attempt_sequence != claim.attempt_sequence:
            raise DurableEffectIntegrityError("outbound intent belongs to a different attempt")
        if intent.claim_digest != claim.digest():
            raise DurableEffectIntegrityError("outbound intent does not bind the redeemed claim")
        if intent.target != request.proposal.resource:
            raise DurableEffectIntegrityError("outbound intent targets a different resource")
        if intent.operation != canonical_operation(request.proposal):
            raise DurableEffectIntegrityError("outbound intent names a different operation")
        if intent.idempotency_reference != request.effect.idempotency_reference:
            raise DurableEffectIntegrityError(
                "outbound intent has a different idempotency reference"
            )

    def _require_settled_receipt(
        self,
        submitted: SettlementReceipt,
        committed: SettleAttemptReceipt,
    ) -> None:
        """Only report SETTLED when C returned exactly the submitted receipt.

        A journal response that cannot be re-derived from what was submitted is
        a conflict, not a success; the journal stays authoritative and no
        substituted outcome is reported.
        """
        if committed.attempt_state is not AttemptState.RECEIPT_RECORDED:
            raise DurableEffectIntegrityError(
                "settlement did not commit a receipt-recorded attempt"
            )
        if committed.receipt.digest() != submitted.digest():
            raise DurableEffectIntegrityError(
                "settlement committed a different receipt than the executor evidence"
            )
        if committed.receipt.outcome is ReceiptOutcome.UNKNOWN:
            raise DurableEffectIntegrityError("an unknown receipt cannot be reported as settled")

    # ------------------------------------------------------------------
    # Receipt construction and conservative fallbacks
    # ------------------------------------------------------------------

    def _known_receipt(
        self,
        claim: DispatchClaim,
        executed: object,
    ) -> SettlementReceipt | None:
        """Build a settlement receipt, or None when the result cannot be trusted.

        The trusted executor is still untrusted about *shape*: anything that is
        not the exact contract type is refused before its evidence is read. The
        executor is also never allowed to claim pre-dispatch failure: once
        transaction B committed outbound intent, the journal cannot prove the
        request never left the host. A malformed outcome/evidence combination is
        equally untrustworthy, so both fall back to a dispatch-uncertain
        settlement instead of inventing a result. A valid ``UNKNOWN`` receipt is
        preserved as unknown evidence, never converted to success.
        """
        if not isinstance(executed, ExecutorReceipt):
            return None
        outcome: object = cast(object, executed.outcome)
        evidence: object = cast(object, executed.evidence)
        if type(outcome) is not ReceiptOutcome or not isinstance(evidence, EffectEvidence):
            return None
        reason: object = cast(object, executed.uncertainty_reason)
        if reason is not None and type(reason) is not UncertaintyReason:
            return None
        if evidence.kind is EvidenceKind.PRE_DISPATCH_FAILED:
            return None
        try:
            return SettlementReceipt(
                effect_id=claim.effect_id,
                invocation_id=claim.invocation_id,
                attempt_sequence=claim.attempt_sequence,
                claim_digest=claim.digest(),
                outcome=outcome,
                evidence=evidence,
                uncertainty_reason=reason,
                settled_at=self._utcnow(),
            )
        except ValueError:
            return None

    def _redeem_request(
        self,
        request: AuthorizeAttemptRequest,
        claim: DispatchClaim,
    ) -> RedeemClaimRequest:
        return RedeemClaimRequest(
            effect_id=claim.effect_id,
            invocation_id=claim.invocation_id,
            attempt_sequence=claim.attempt_sequence,
            claim=claim,
            lease_fence=claim.lease_fence,
            expected_policy_version=request.effect.binding.policy_version,
            redeemed_at=self._utcnow(),
        )

    async def _record_not_dispatched(
        self,
        authorized: AuthorizeAttemptReceipt,
        *,
        reason: str,
        bound: float,
    ) -> DurableEffectResult:
        """Revoke an unredeemed claim with a bounded, trusted non-dispatch proof.

        Only the after-A/before-B boundary is provable, so this runs before
        redemption. If the proof cannot be committed, the claim simply remains
        ``CLAIMED`` for recovery; the caller still knows no dispatch happened.
        """
        claim = authorized.claim
        proof = PreDispatchFailureRequest(
            binding=claim.binding,
            effect_id=claim.effect_id,
            invocation_id=claim.invocation_id,
            attempt_sequence=claim.attempt_sequence,
            claim_digest=claim.digest(),
            expected_version=authorized.committed_version,
            lease_fence=claim.lease_fence,
            evidence=EffectEvidence(
                kind=EvidenceKind.PRE_DISPATCH_FAILED,
                evidence_digest=self._evidence_digest(
                    _COORDINATOR_PRE_DISPATCH_TAG,
                    claim,
                    reason,
                ),
                observed_at=self._utcnow(),
                provider_reference=None,
                trusted_executor=True,
            ),
        )
        try:
            receipt = await self._commit_bounded(
                lambda: self._journal.record_pre_dispatch_failure(proof),
                bound=bound + self._settlement_allowance,
                what="pre-dispatch proof",
                settlement=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            return DurableEffectResult(status=DurableEffectStatus.NOT_DISPATCHED, claim=claim)
        return DurableEffectResult(
            status=DurableEffectStatus.NOT_DISPATCHED,
            claim=claim,
            pre_dispatch=receipt,
        )

    async def _record_unknown(
        self,
        request: AuthorizeAttemptRequest,
        claim: DispatchClaim,
        redeemed: RedeemClaimReceipt,
        *,
        reason: UncertaintyReason,
        bound: float,
        receipt: SettlementReceipt | None = None,
    ) -> DurableEffectResult:
        """Persist a dispatch-uncertain settlement, or surface typed unknown.

        After transaction B the journal can no longer prove that no external
        request occurred. The coordinator therefore records the conservative
        ``unknown`` outcome with bounded evidence when the reserved lane still
        confirms it, reusing a validated executor-supplied unknown receipt when
        one is available. Otherwise it returns the same typed unknown without
        claiming a persisted receipt.
        """
        if receipt is None:
            observed_at = self._utcnow()
            receipt = SettlementReceipt(
                effect_id=claim.effect_id,
                invocation_id=claim.invocation_id,
                attempt_sequence=claim.attempt_sequence,
                claim_digest=claim.digest(),
                outcome=ReceiptOutcome.UNKNOWN,
                evidence=EffectEvidence(
                    kind=EvidenceKind.DISPATCH_UNCERTAIN,
                    evidence_digest=self._evidence_digest(
                        _COORDINATOR_UNKNOWN_TAG,
                        claim,
                        reason.value,
                    ),
                    observed_at=observed_at,
                    provider_reference=None,
                    trusted_executor=True,
                ),
                uncertainty_reason=reason,
                settled_at=observed_at,
            )
        try:
            settled = await self._commit_bounded(
                lambda: self._journal.settle_effect_attempt(
                    SettleAttemptRequest(
                        binding=request.effect.binding,
                        effect_id=claim.effect_id,
                        invocation_id=claim.invocation_id,
                        attempt_sequence=claim.attempt_sequence,
                        claim_digest=claim.digest(),
                        expected_attempt_state=AttemptState.REDEEMED,
                        receipt=receipt,
                        expected_version=redeemed.committed_version,
                        continuation=None,
                    )
                ),
                bound=bound + self._settlement_allowance,
                what="uncertainty settlement",
                settlement=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            settled = None
        if settled is not None and (
            settled.attempt_state is not AttemptState.RECEIPT_RECORDED
            or settled.receipt.digest() != receipt.digest()
            or settled.receipt.outcome is not ReceiptOutcome.UNKNOWN
        ):
            # A different settlement already exists for this attempt. The
            # effect remains unknown; this call must not claim it recorded one.
            settled = None
        return DurableEffectResult(
            status=DurableEffectStatus.UNKNOWN,
            claim=claim,
            settlement=settled,
            uncertainty_reason=receipt.uncertainty_reason or reason,
        )

    def _evidence_digest(self, tag: str, claim: DispatchClaim, reason: str) -> str:
        """Return bounded coordinator evidence with no payload content."""
        return effect_contract_digest(
            {
                "attempt_sequence": claim.attempt_sequence,
                "claim_digest": claim.digest(),
                "effect_id": str(claim.effect_id),
                "reason": reason,
                "transaction": tag,
            }
        )


__all__ = [
    "DEFAULT_SETTLEMENT_ALLOWANCE_SECONDS",
    "EXECUTOR_DRAIN_SECONDS",
    "MAX_SETTLEMENT_ALLOWANCE_SECONDS",
    "DurableEffectCancelled",
    "DurableEffectCoordinator",
    "DurableEffectDeadlineExceeded",
    "DurableEffectError",
    "DurableEffectIntegrityError",
    "DurableEffectResult",
    "DurableEffectStatus",
    "EffectJournalCommands",
    "ExecutorReceipt",
    "SealedDispatch",
    "SealedEffectExecutor",
]
