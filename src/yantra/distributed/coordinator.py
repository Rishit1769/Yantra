"""Coordinator for leased, fenced distributed task coordination (YANTRA v1 F20).

Status: in-memory single-host reference implementation backed by
:class:`~yantra.distributed.store.LeaseStore`. A PostgreSQL-backed durable store
is planned and will implement the same CAS-oriented protocol.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID, uuid4

from yantra.distributed.errors import (
    ArtifactExpiredError,
    CredentialExpiredError,
    CredentialRevokedError,
    CredentialScopeError,
    DistributedError,
    DuplicateClaimError,
    DuplicateEffectError,
    DuplicateTaskError,
    EffectNotActiveError,
    EnrollmentError,
    IncompatibleWorkerError,
    InFlightEffectUnknownError,
    InvalidAllocationError,
    LeaseExpiredError,
    QueueSaturatedError,
    ReassignmentBlockedError,
    StaleFenceError,
    TaskCancelledError,
    TaskDeadlineExceededError,
    TaskNotClaimableError,
    TaskNotFoundError,
    UnknownEffectError,
    WorkerAlreadyEnrolledError,
    WorkerNotFoundError,
    WorkerRevokedError,
)
from yantra.distributed.models import (
    CLAIM_SCOPE,
    EFFECT_SCOPE,
    HEARTBEAT_SCOPE,
    SETTLE_SCOPE,
    CapabilityManifest,
    CredentialRef,
    CreditInfo,
    EffectRecord,
    EffectState,
    EnrollmentRequest,
    LeaseView,
    ReconcileResolution,
    SettleReceipt,
    TaskDefinition,
    TaskEnvelope,
    TaskRecord,
    TaskStatus,
    WorkerEnrollment,
    WorkerIdentity,
    WorkerLimits,
)
from yantra.distributed.store import (
    Code,
    EffectResult,
    ExpireResult,
    LeaseResult,
    LeaseStore,
    ReconcileResult,
    SettleResult,
)
from yantra.runtime.admission import ResourceVector


@dataclass
class _WorkerState:
    identity: WorkerIdentity
    manifest: CapabilityManifest
    limits: WorkerLimits
    revoked: bool = False
    credentials: dict[UUID, CreditInfo] = field(default_factory=lambda: dict[UUID, CreditInfo]())
    current_credential_id: UUID | None = None
    generation: int = 0


class WorkerLease:
    """Worker-side view of one claimed lease and its immutable envelope."""

    def __init__(
        self,
        *,
        coordinator: Coordinator,
        envelope: TaskEnvelope,
        lease: LeaseView,
        credential_id: UUID,
    ) -> None:
        self._coordinator = coordinator
        self.envelope = envelope
        self.lease_id = lease.lease_id
        self.task_id = lease.task_id
        self.worker_id = lease.worker_id
        self.fence = lease.fence
        self._credential_id = credential_id
        self._lease = lease

    @property
    def expires_at(self) -> float:
        """Last known lease expiry on the coordinator's clock."""
        return self._lease.expires_at

    @property
    def cancelled(self) -> bool:
        """Whether cancellation has been requested for this task."""
        return self._coordinator.is_cancelled(self.task_id)

    async def wait_for_cancellation(self) -> None:
        """Wait until the coordinator propagates cancellation to this task."""
        await self._coordinator.wait_for_cancellation(self.task_id)

    async def heartbeat(self, *, lease_ttl: float | None = None) -> LeaseView:
        """Renew the lease within the task deadline."""
        renewed = await self._coordinator.heartbeat(
            self.task_id,
            worker_id=self.worker_id,
            credential_id=self._credential_id,
            lease_id=self.lease_id,
            fence=self.fence,
            lease_ttl=lease_ttl,
        )
        self._lease = renewed
        return renewed

    async def authorize_effect(self, effect_id: UUID | None = None) -> EffectRecord:
        """Authorize one externally consequential effect under this lease."""
        return await self._coordinator.authorize_effect(
            self.task_id,
            worker_id=self.worker_id,
            credential_id=self._credential_id,
            lease_id=self.lease_id,
            fence=self.fence,
            effect_id=effect_id or uuid4(),
        )

    async def record_effect_outcome(
        self,
        effect_id: UUID,
        *,
        outcome: Literal["succeeded", "failed"],
    ) -> EffectRecord:
        """Report the known outcome of a previously authorized effect."""
        return await self._coordinator.record_effect_outcome(
            self.task_id,
            worker_id=self.worker_id,
            credential_id=self._credential_id,
            lease_id=self.lease_id,
            fence=self.fence,
            effect_id=effect_id,
            outcome=outcome,
        )

    async def settle(
        self,
        result_digest: str,
        *,
        consumed: ResourceVector | None = None,
    ) -> SettleReceipt:
        """CAS-settle the task under the live lease and fence."""
        return await self._coordinator.settle(
            self.task_id,
            worker_id=self.worker_id,
            credential_id=self._credential_id,
            lease_id=self.lease_id,
            fence=self.fence,
            result_digest=result_digest,
            consumed=consumed,
        )


class Coordinator:
    """Lease coordinator with compatibility checks and a bounded pending queue."""

    def __init__(
        self,
        store: LeaseStore,
        *,
        clock: Callable[[], float] | None = None,
        default_lease_ttl: float = 30.0,
        queue_limit: int = 64,
    ) -> None:
        if not math.isfinite(default_lease_ttl) or default_lease_ttl <= 0:
            raise ValueError("default_lease_ttl must be a finite positive duration")
        if queue_limit < 1:
            raise ValueError("queue_limit must be at least 1")
        self._store = store
        self._clock = clock or time.monotonic
        self._default_lease_ttl = default_lease_ttl
        self._queue_limit = queue_limit
        self._lock = asyncio.Lock()
        self._workers: dict[UUID, _WorkerState] = {}
        self._queued: deque[UUID] = deque()
        self._reserved: dict[UUID, ResourceVector] = {}
        self._lease_allocations: dict[UUID, tuple[UUID, UUID, ResourceVector]] = {}
        self._cancel_events: dict[UUID, asyncio.Event] = {}

    # -- enrollment and credential lifecycle -------------------------------

    async def enroll(self, request: EnrollmentRequest) -> WorkerEnrollment:
        """Enroll an owner-approved worker with verified capabilities and a ref."""
        if not request.approved_by_owner:
            raise EnrollmentError("owner approval is required to enroll a worker")
        if not request.manifest.verified:
            raise EnrollmentError("capability manifest must be verified before enrollment")
        now = self._clock()
        self._require_live_credential_ref(request.credential, now=now)
        worker_id = request.identity.worker_id
        async with self._lock:
            if worker_id in self._workers:
                raise WorkerAlreadyEnrolledError(
                    f"worker {worker_id} is already enrolled", worker_id=worker_id
                )
            credential_id = uuid4()
            state = _WorkerState(
                identity=request.identity,
                manifest=request.manifest,
                limits=request.limits,
                generation=1,
                current_credential_id=credential_id,
            )
            state.credentials[credential_id] = CreditInfo(
                credential_id=credential_id,
                worker_id=worker_id,
                generation=1,
                ref=request.credential,
                issued_at=now,
            )
            self._workers[worker_id] = state
            self._reserved.setdefault(worker_id, ResourceVector())
            return WorkerEnrollment(
                worker_id=worker_id,
                owner_id=request.identity.owner_id,
                credential_id=credential_id,
                credential_ref=request.credential,
                generation=1,
                manifest_digest=request.manifest.digest(),
                enrolled_at=now,
            )

    async def rotate_credential(
        self,
        worker_id: UUID,
        *,
        new_credential: CredentialRef,
    ) -> WorkerEnrollment:
        """Rotate the scoped credential reference and revoke the old one."""
        now = self._clock()
        self._require_live_credential_ref(new_credential, now=now)
        async with self._lock:
            worker = self._workers.get(worker_id)
            if worker is None:
                raise WorkerNotFoundError(
                    f"worker {worker_id} is not enrolled", worker_id=worker_id
                )
            if worker.revoked:
                raise WorkerRevokedError(f"worker {worker_id} is revoked", worker_id=worker_id)
            for existing_id, existing in tuple(worker.credentials.items()):
                if existing_id == worker.current_credential_id and not existing.revoked:
                    worker.credentials[existing_id] = existing.model_copy(update={"revoked": True})
            worker.generation += 1
            credential_id = uuid4()
            worker.credentials[credential_id] = CreditInfo(
                credential_id=credential_id,
                worker_id=worker_id,
                generation=worker.generation,
                ref=new_credential,
                issued_at=now,
            )
            worker.current_credential_id = credential_id
            return WorkerEnrollment(
                worker_id=worker_id,
                owner_id=worker.identity.owner_id,
                credential_id=credential_id,
                credential_ref=new_credential,
                generation=worker.generation,
                manifest_digest=worker.manifest.digest(),
                enrolled_at=now,
            )

    async def revoke_worker(self, worker_id: UUID) -> None:
        """Revoke a worker; it can no longer claim, renew, authorize or settle."""
        async with self._lock:
            worker = self._workers.get(worker_id)
            if worker is None:
                raise WorkerNotFoundError(
                    f"worker {worker_id} is not enrolled", worker_id=worker_id
                )
            worker.revoked = True
            for credential_id, credential in tuple(worker.credentials.items()):
                if not credential.revoked:
                    worker.credentials[credential_id] = credential.model_copy(
                        update={"revoked": True}
                    )

    # -- task registration and queue ---------------------------------------

    async def register_task(self, definition: TaskDefinition) -> TaskRecord:
        """Register a pending task in the bounded queue."""
        now = self._clock()
        if now >= definition.deadline:
            raise TaskDeadlineExceededError(
                f"task {definition.task_id} deadline already passed",
                task_id=definition.task_id,
                deadline=definition.deadline,
            )
        self._require_unexpired_artifacts(definition, now=now)
        async with self._lock:
            existing = await self._store.get_task(definition.task_id)
            if existing is not None:
                raise DuplicateTaskError(
                    f"task {definition.task_id} is already registered",
                    task_id=definition.task_id,
                )
            if len(self._queued) >= self._queue_limit:
                raise QueueSaturatedError(
                    "pending task queue is saturated", limit=self._queue_limit
                )
            record = await self._store.register_task(definition, now=now)
            self._queued.append(definition.task_id)
            self._cancel_events.setdefault(definition.task_id, asyncio.Event())
            return record

    # -- claiming ----------------------------------------------------------

    async def claim_task(
        self,
        task_id: UUID,
        *,
        worker_id: UUID,
        credential_id: UUID,
        lease_ttl: float | None = None,
    ) -> WorkerLease:
        """Assign and claim one specific task for a compatible worker."""
        async with self._lock:
            self._require_worker(worker_id, credential_id, CLAIM_SCOPE)
            ttl = self._validate_lease_ttl(lease_ttl)
            now = self._clock()
            await self._reap_expired_locked(now)
            return await self._claim_locked(
                task_id,
                worker_id=worker_id,
                credential_id=credential_id,
                now=now,
                ttl=ttl,
            )

    async def claim_next(
        self,
        *,
        worker_id: UUID,
        credential_id: UUID,
        lease_ttl: float | None = None,
    ) -> WorkerLease | None:
        """Claim the first pending task compatible with this worker, or None."""
        async with self._lock:
            self._require_worker(worker_id, credential_id, CLAIM_SCOPE)
            ttl = self._validate_lease_ttl(lease_ttl)
            now = self._clock()
            await self._reap_expired_locked(now)
            for task_id in tuple(self._queued):
                record = await self._store.get_task(task_id)
                if record is None or record.status is not TaskStatus.PENDING:
                    continue
                try:
                    return await self._claim_locked(
                        task_id,
                        worker_id=worker_id,
                        credential_id=credential_id,
                        now=now,
                        ttl=ttl,
                    )
                except (
                    IncompatibleWorkerError,
                    TaskDeadlineExceededError,
                    ArtifactExpiredError,
                    DuplicateClaimError,
                    TaskNotClaimableError,
                    ReassignmentBlockedError,
                ):
                    continue
            return None

    # -- worker lease operations -------------------------------------------

    async def heartbeat(
        self,
        task_id: UUID,
        *,
        worker_id: UUID,
        credential_id: UUID,
        lease_id: UUID,
        fence: int,
        lease_ttl: float | None = None,
    ) -> LeaseView:
        """Renew a live lease within the task deadline."""
        async with self._lock:
            self._require_worker(worker_id, credential_id, HEARTBEAT_SCOPE)
            ttl = self._validate_lease_ttl(lease_ttl)
            now = self._clock()
            await self._reap_expired_locked(now)
            result: LeaseResult = await self._store.renew(
                task_id,
                lease_id=lease_id,
                fence=fence,
                now=now,
                lease_ttl=ttl,
            )
            await self._raise_for_code(
                result.code,
                task_id=task_id,
                lease_id=lease_id,
                fence=fence,
                task=result.task,
            )
            assert result.lease is not None
            return result.lease

    async def authorize_effect(
        self,
        task_id: UUID,
        *,
        worker_id: UUID,
        credential_id: UUID,
        lease_id: UUID,
        fence: int,
        effect_id: UUID,
    ) -> EffectRecord:
        """Authorize a new effect only under the live lease and current fence."""
        async with self._lock:
            self._require_worker(worker_id, credential_id, EFFECT_SCOPE)
            now = self._clock()
            await self._reap_expired_locked(now)
            result: EffectResult = await self._store.authorize_effect(
                task_id,
                lease_id=lease_id,
                fence=fence,
                effect_id=effect_id,
                now=now,
            )
            await self._raise_for_code(
                result.code,
                task_id=task_id,
                lease_id=lease_id,
                fence=fence,
                task=result.task,
                effect_id=effect_id,
            )
            assert result.effect is not None
            return result.effect

    async def record_effect_outcome(
        self,
        task_id: UUID,
        *,
        worker_id: UUID,
        credential_id: UUID,
        lease_id: UUID,
        fence: int,
        effect_id: UUID,
        outcome: Literal["succeeded", "failed"],
    ) -> EffectRecord:
        """Record a known outcome for an in-flight effect under a live lease."""
        async with self._lock:
            self._require_worker(worker_id, credential_id, EFFECT_SCOPE)
            now = self._clock()
            await self._reap_expired_locked(now)
            result: EffectResult = await self._store.record_effect_outcome(
                task_id,
                lease_id=lease_id,
                fence=fence,
                effect_id=effect_id,
                outcome=outcome,
                now=now,
            )
            await self._raise_for_code(
                result.code,
                task_id=task_id,
                lease_id=lease_id,
                fence=fence,
                task=result.task,
                effect_id=effect_id,
            )
            assert result.effect is not None
            return result.effect

    async def settle(
        self,
        task_id: UUID,
        *,
        worker_id: UUID,
        credential_id: UUID,
        lease_id: UUID,
        fence: int,
        result_digest: str,
        consumed: ResourceVector | None = None,
    ) -> SettleReceipt:
        """CAS-settle the task and release the unused allocation."""
        async with self._lock:
            self._require_worker(worker_id, credential_id, SETTLE_SCOPE)
            now = self._clock()
            await self._reap_expired_locked(now)
            current = await self._store.get_task(task_id)
            applied = consumed if consumed is not None else ResourceVector()
            if current is not None and not applied.fits_within(
                current.definition.resource_reservation
            ):
                raise InvalidAllocationError("consumed allocation exceeds the task reservation")
            result: SettleResult = await self._store.settle(
                task_id,
                lease_id=lease_id,
                fence=fence,
                result_digest=result_digest,
                now=now,
            )
            if result.code is Code.IN_FLIGHT_EFFECTS:
                self._release_lease_allocation(lease_id)
                self._queued_discard(task_id)
                effect_ids = tuple(e.effect_id for e in result.unknown_effects)
                raise InFlightEffectUnknownError(
                    "in-flight effects became outcome-unknown; reconcile before reassignment",
                    task_id=task_id,
                    effect_ids=effect_ids,
                )
            await self._raise_for_code(
                result.code,
                task_id=task_id,
                lease_id=lease_id,
                fence=fence,
                task=result.task,
            )
            assert result.task is not None
            reservation = result.task.definition.resource_reservation
            released = reservation.minus(applied)
            self._release_lease_allocation(lease_id)
            self._queued_discard(task_id)
            return SettleReceipt(
                task_id=task_id,
                lease_id=lease_id,
                fence=fence,
                result_digest=result_digest,
                reservation=reservation,
                consumed=applied,
                released=released,
                completed_at=now,
            )

    # -- cancellation, expiry, reconciliation ------------------------------

    async def cancel_task(self, task_id: UUID) -> TaskRecord:
        """Cancel a task, revoke its lease and propagate cancellation to the worker."""
        async with self._lock:
            now = self._clock()
            result = await self._store.cancel(task_id, now=now)
            if result.code is Code.TASK_NOT_FOUND:
                raise TaskNotFoundError(f"task {task_id} is not registered", task_id=task_id)
            assert result.task is not None
            if result.cancelled_lease is not None:
                self._release_lease_allocation(result.cancelled_lease.lease_id)
            self._queued_discard(task_id)
            event = self._cancel_events.setdefault(task_id, asyncio.Event())
            event.set()
            return result.task

    async def expire_leases(self) -> ExpireResult:
        """Expire overdue leases, release their allocations and report unknowns."""
        async with self._lock:
            return await self._reap_expired_locked(self._clock())

    async def cleanup(self) -> ExpireResult:
        """Reap expired leases, release allocations and report unknowns."""
        return await self.expire_leases()

    async def reconcile_effect(
        self,
        task_id: UUID,
        effect_id: UUID,
        *,
        resolution: ReconcileResolution,
    ) -> ReconcileResult:
        """Resolve an outcome-unknown effect; task becomes reassignable when clear."""
        async with self._lock:
            now = self._clock()
            result = await self._store.reconcile_effect(
                task_id,
                effect_id=effect_id,
                resolution=resolution,
                now=now,
            )
            if result.code is Code.TASK_NOT_FOUND:
                raise TaskNotFoundError(f"task {task_id} is not registered", task_id=task_id)
            if result.code is Code.EFFECT_NOT_FOUND:
                raise UnknownEffectError(
                    f"effect {effect_id} is not recorded for task {task_id}",
                    task_id=task_id,
                    effect_id=effect_id,
                )
            if result.code is Code.EFFECT_NOT_UNKNOWN:
                raise EffectNotActiveError(
                    f"effect {effect_id} is not outcome-unknown",
                    task_id=task_id,
                    effect_id=effect_id,
                )
            assert result.task is not None
            if result.task.status is TaskStatus.PENDING:
                self._requeue(task_id)
            return result

    # -- cancellation signal helpers ---------------------------------------

    def is_cancelled(self, task_id: UUID) -> bool:
        """Whether cancellation has been requested for the task."""
        event = self._cancel_events.get(task_id)
        return event is not None and event.is_set()

    async def wait_for_cancellation(self, task_id: UUID) -> None:
        """Wait until cancellation is requested for the task."""
        event = self._cancel_events.setdefault(task_id, asyncio.Event())
        await event.wait()

    # -- inspection --------------------------------------------------------

    async def reserved_for(self, worker_id: UUID) -> ResourceVector:
        """Return the currently reserved resource vector for a worker."""
        async with self._lock:
            return self._reserved.get(worker_id, ResourceVector())

    async def get_task(self, task_id: UUID) -> TaskRecord | None:
        """Return the authoritative task record or ``None``."""
        async with self._lock:
            return await self._store.get_task(task_id)

    async def task_effects(self, task_id: UUID) -> tuple[EffectRecord, ...]:
        """Return all effect records for a task."""
        async with self._lock:
            return await self._store.list_effects(task_id)

    async def queued_count(self) -> int:
        """Return the number of pending tasks waiting in the bounded queue."""
        async with self._lock:
            return len(self._queued)

    # -- internals ---------------------------------------------------------

    def _validate_lease_ttl(self, lease_ttl: float | None) -> float:
        ttl = self._default_lease_ttl if lease_ttl is None else lease_ttl
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("lease_ttl must be a finite positive duration")
        return ttl

    def _require_live_credential_ref(self, credential: CredentialRef, *, now: float) -> None:
        if credential.expires_at is not None and now >= credential.expires_at:
            raise EnrollmentError("credential reference is already expired")

    def _require_worker(
        self,
        worker_id: UUID,
        credential_id: UUID,
        required_scope: str,
    ) -> _WorkerState:
        worker = self._workers.get(worker_id)
        if worker is None:
            raise WorkerNotFoundError(f"worker {worker_id} is not enrolled", worker_id=worker_id)
        if worker.revoked:
            raise WorkerRevokedError(f"worker {worker_id} is revoked", worker_id=worker_id)
        credential = worker.credentials.get(credential_id)
        if (
            credential is None
            or credential.revoked
            or worker.current_credential_id != credential_id
        ):
            raise CredentialRevokedError(
                f"credential for worker {worker_id} is not active", worker_id=worker_id
            )
        expires_at = credential.ref.expires_at
        if expires_at is not None and self._clock() >= expires_at:
            raise CredentialExpiredError(
                f"credential for worker {worker_id} expired", worker_id=worker_id
            )
        if required_scope not in credential.ref.scopes:
            raise CredentialScopeError(
                f"credential for worker {worker_id} lacks scope {required_scope}",
                worker_id=worker_id,
            )
        return worker

    async def _claim_locked(
        self,
        task_id: UUID,
        *,
        worker_id: UUID,
        credential_id: UUID,
        now: float,
        ttl: float,
    ) -> WorkerLease:
        worker = self._workers[worker_id]
        record = await self._store.get_task(task_id)
        if record is None:
            raise TaskNotFoundError(f"task {task_id} is not registered", task_id=task_id)
        reasons = self._incompatibility_reasons(worker, record.definition, now=now)
        if reasons:
            raise IncompatibleWorkerError(
                f"worker {worker_id} cannot claim task {task_id}: {', '.join(reasons)}",
                reasons=reasons,
            )
        if now >= record.definition.deadline:
            raise TaskDeadlineExceededError(
                f"task {task_id} deadline passed",
                task_id=task_id,
                deadline=record.definition.deadline,
            )
        self._require_unexpired_artifacts(record.definition, now=now)
        lease_id = uuid4()
        result = await self._store.claim(
            task_id,
            worker_id=worker_id,
            lease_id=lease_id,
            now=now,
            lease_ttl=ttl,
        )
        if result.code is Code.DUPLICATE_CLAIM:
            raise DuplicateClaimError(
                f"task {task_id} already has a live lease",
                task_id=task_id,
                worker_id=worker_id,
            )
        if result.code is Code.BLOCKED_UNKNOWN_EFFECT:
            effects = await self._store.list_effects(task_id)
            effect_ids = tuple(
                e.effect_id for e in effects if e.state is EffectState.OUTCOME_UNKNOWN
            )
            raise ReassignmentBlockedError(
                f"task {task_id} has unreconciled unknown effects",
                task_id=task_id,
                effect_ids=effect_ids,
            )
        if result.code is Code.DEADLINE_EXCEEDED:
            raise TaskDeadlineExceededError(
                f"task {task_id} deadline passed",
                task_id=task_id,
                deadline=record.definition.deadline,
            )
        if result.code is Code.TASK_NOT_CLAIMABLE:
            raise TaskNotClaimableError(f"task {task_id} is not claimable", task_id=task_id)
        if result.code is Code.TASK_NOT_FOUND:
            raise TaskNotFoundError(f"task {task_id} is not registered", task_id=task_id)
        if result.code is not Code.OK:
            raise DistributedError(f"claim failed with code {result.code.value}")
        assert result.lease is not None and result.task is not None
        lease = result.lease
        reservation = result.task.definition.resource_reservation
        self._lease_allocations[lease.lease_id] = (worker_id, task_id, reservation)
        self._reserved[worker_id] = self._reserved.get(worker_id, ResourceVector()).plus(
            reservation
        )
        self._queued_discard(task_id)
        return WorkerLease(
            coordinator=self,
            envelope=TaskEnvelope.from_definition(result.task.definition, fence=lease.fence),
            lease=lease,
            credential_id=credential_id,
        )

    def _incompatibility_reasons(
        self,
        worker: _WorkerState,
        definition: TaskDefinition,
        *,
        now: float,
    ) -> tuple[str, ...]:
        del now
        reasons: list[str] = []
        if worker.identity.owner_id != definition.owner_id:
            reasons.append("owner_mismatch")
        if definition.required_capabilities - worker.manifest.capabilities:
            reasons.append("missing_capabilities")
        if definition.allowed_tools - worker.manifest.tools:
            reasons.append("missing_tools")
        worker_id = worker.identity.worker_id
        reserved = self._reserved.get(worker_id, ResourceVector())
        available = worker.limits.capacity.minus_clamped(reserved)
        if not definition.resource_reservation.fits_within(available):
            reasons.append("insufficient_resources")
        active_for_worker = sum(
            1
            for owner_worker, _task, _res in self._lease_allocations.values()
            if owner_worker == worker_id
        )
        if active_for_worker >= worker.limits.max_concurrent_tasks:
            reasons.append("concurrency_limit")
        return tuple(reasons)

    def _require_unexpired_artifacts(self, definition: TaskDefinition, *, now: float) -> None:
        for artifact in definition.artifact_refs:
            if now >= artifact.expires_at:
                raise ArtifactExpiredError(
                    f"artifact {artifact.artifact_id} reference expired",
                    artifact_id=artifact.artifact_id,
                )

    async def _raise_for_code(
        self,
        code: Code,
        *,
        task_id: UUID,
        lease_id: UUID,
        fence: int,
        task: TaskRecord | None,
        effect_id: UUID | None = None,
    ) -> None:
        if code is Code.OK:
            return
        if code is Code.STALE_FENCE:
            current = task.fence if task is not None else fence
            raise StaleFenceError(
                f"stale fence {fence} for task {task_id}",
                task_id=task_id,
                lease_id=lease_id,
                fence=fence,
                current_fence=current,
            )
        if code is Code.LEASE_EXPIRED:
            raise LeaseExpiredError(
                f"lease {lease_id} for task {task_id} expired",
                task_id=task_id,
                lease_id=lease_id,
                fence=fence,
            )
        if code is Code.TASK_CANCELLED:
            raise TaskCancelledError(f"task {task_id} was cancelled", task_id=task_id)
        if code is Code.DEADLINE_EXCEEDED:
            deadline = task.definition.deadline if task is not None else 0.0
            raise TaskDeadlineExceededError(
                f"task {task_id} deadline passed", task_id=task_id, deadline=deadline
            )
        if code is Code.DUPLICATE_EFFECT:
            assert effect_id is not None
            raise DuplicateEffectError(
                f"effect {effect_id} was already authorized for task {task_id}",
                task_id=task_id,
                effect_id=effect_id,
            )
        if code is Code.EFFECT_NOT_FOUND:
            assert effect_id is not None
            raise UnknownEffectError(
                f"effect {effect_id} is not recorded for task {task_id}",
                task_id=task_id,
                effect_id=effect_id,
            )
        if code is Code.EFFECT_NOT_IN_FLIGHT:
            assert effect_id is not None
            raise EffectNotActiveError(
                f"effect {effect_id} is not in flight",
                task_id=task_id,
                effect_id=effect_id,
            )
        if code is Code.BLOCKED_UNKNOWN_EFFECT:
            effects = await self._store.list_effects(task_id)
            effect_ids = tuple(
                e.effect_id for e in effects if e.state is EffectState.OUTCOME_UNKNOWN
            )
            raise ReassignmentBlockedError(
                f"task {task_id} has unreconciled unknown effects",
                task_id=task_id,
                effect_ids=effect_ids,
            )
        if code is Code.TASK_NOT_CLAIMABLE:
            raise TaskNotClaimableError(f"task {task_id} is not claimable", task_id=task_id)
        if code is Code.TASK_NOT_FOUND:
            raise TaskNotFoundError(f"task {task_id} is not registered", task_id=task_id)
        raise DistributedError(f"operation failed with code {code.value}")

    async def _reap_expired_locked(self, now: float) -> ExpireResult:
        result = await self._store.expire(now)
        for lease in result.expired_leases:
            self._release_lease_allocation(lease.lease_id)
        for expired_task in result.tasks:
            if expired_task.status is TaskStatus.PENDING:
                self._requeue(expired_task.task_id)
            elif expired_task.status is TaskStatus.RECONCILIATION_REQUIRED:
                self._queued_discard(expired_task.task_id)
        return result

    def _release_lease_allocation(self, lease_id: UUID) -> None:
        entry = self._lease_allocations.pop(lease_id, None)
        if entry is None:
            return
        worker_id, _task_id, reservation = entry
        current = self._reserved.get(worker_id, ResourceVector())
        self._reserved[worker_id] = current.minus_clamped(reservation)

    def _queued_discard(self, task_id: UUID) -> None:
        try:
            self._queued.remove(task_id)
        except ValueError:
            pass

    def _requeue(self, task_id: UUID) -> None:
        if task_id not in self._queued:
            self._queued.append(task_id)


__all__ = ["Coordinator", "WorkerLease"]
