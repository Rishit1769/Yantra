"""Lease store protocol and in-memory reference implementation.

Status: ``InMemoryLeaseStore`` is implemented and unit-tested for single-host
and test use. A PostgreSQL-backed durable store is planned and will implement
the same CAS-oriented :class:`LeaseStore` protocol: every mutation is
conditional on ``(task_id, fence, lease_id)`` and reports a typed
:class:`MutationCode` instead of raising for stale fences.
"""

from __future__ import annotations

import asyncio
from enum import StrEnum
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

from yantra.distributed.errors import DuplicateTaskError
from yantra.distributed.models import (
    DistributedModel,
    EffectRecord,
    EffectState,
    LeaseState,
    LeaseView,
    ReconcileResolution,
    TaskDefinition,
    TaskRecord,
    TaskStatus,
)


class Code(StrEnum):
    """Typed outcome of a CAS mutation attempt."""

    OK = "ok"
    TASK_NOT_FOUND = "task_not_found"
    TASK_NOT_CLAIMABLE = "task_not_claimable"
    DUPLICATE_CLAIM = "duplicate_claim"
    BLOCKED_UNKNOWN_EFFECT = "blocked_unknown_effect"
    STALE_FENCE = "stale_fence"
    LEASE_EXPIRED = "lease_expired"
    TASK_CANCELLED = "task_cancelled"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    DUPLICATE_EFFECT = "duplicate_effect"
    EFFECT_NOT_FOUND = "effect_not_found"
    EFFECT_NOT_IN_FLIGHT = "effect_not_in_flight"
    EFFECT_NOT_UNKNOWN = "effect_not_unknown"
    IN_FLIGHT_EFFECTS = "in_flight_effects"


class ClaimResult(DistributedModel):
    """Typed result of a claim CAS."""

    code: Code
    task: TaskRecord | None = None
    lease: LeaseView | None = None


class LeaseResult(DistributedModel):
    """Typed result of a heartbeat renewal CAS."""

    code: Code
    task: TaskRecord | None = None
    lease: LeaseView | None = None


class EffectResult(DistributedModel):
    """Typed result of an effect authorization or outcome CAS."""

    code: Code
    task: TaskRecord | None = None
    effect: EffectRecord | None = None


class SettleResult(DistributedModel):
    """Typed result of a settle CAS."""

    code: Code
    task: TaskRecord | None = None
    unknown_effects: tuple[EffectRecord, ...] = ()


class CancelResult(DistributedModel):
    """Typed result of cancelling a task."""

    code: Code
    task: TaskRecord | None = None
    cancelled_lease: LeaseView | None = None


class ExpireResult(DistributedModel):
    """Typed result of reaping expired leases."""

    expired_leases: tuple[LeaseView, ...] = ()
    unknown_effects: tuple[EffectRecord, ...] = ()
    tasks: tuple[TaskRecord, ...] = ()


class ReconcileResult(DistributedModel):
    """Typed result of resolving an outcome-unknown effect."""

    code: Code
    task: TaskRecord | None = None
    effect: EffectRecord | None = None


@runtime_checkable
class LeaseStore(Protocol):
    """Async, CAS-oriented authoritative lease and effect store."""

    async def register_task(self, definition: TaskDefinition, *, now: float) -> TaskRecord:
        """Persist a new pending task; raise DuplicateTaskError if present."""
        ...

    async def get_task(self, task_id: UUID) -> TaskRecord | None:
        """Return the current task record or ``None``."""
        ...

    async def list_effects(self, task_id: UUID) -> tuple[EffectRecord, ...]:
        """Return all effect records for a task in authorization order."""
        ...

    async def claim(
        self,
        task_id: UUID,
        *,
        worker_id: UUID,
        lease_id: UUID,
        now: float,
        lease_ttl: float,
    ) -> ClaimResult:
        """CAS-claim a pending or expired task with the next fence."""
        ...

    async def renew(
        self,
        task_id: UUID,
        *,
        lease_id: UUID,
        fence: int,
        now: float,
        lease_ttl: float,
    ) -> LeaseResult:
        """CAS-renew a live lease within the task deadline."""
        ...

    async def authorize_effect(
        self,
        task_id: UUID,
        *,
        lease_id: UUID,
        fence: int,
        effect_id: UUID,
        now: float,
    ) -> EffectResult:
        """CAS-record an in-flight effect for the live lease and fence."""
        ...

    async def record_effect_outcome(
        self,
        task_id: UUID,
        *,
        lease_id: UUID,
        fence: int,
        effect_id: UUID,
        outcome: Literal["succeeded", "failed"],
        now: float,
    ) -> EffectResult:
        """CAS-record a known outcome for an in-flight effect."""
        ...

    async def settle(
        self,
        task_id: UUID,
        *,
        lease_id: UUID,
        fence: int,
        result_digest: str,
        now: float,
    ) -> SettleResult:
        """CAS-settle a task, or mark in-flight effects unknown instead."""
        ...

    async def cancel(self, task_id: UUID, *, now: float) -> CancelResult:
        """Cancel a task and revoke its live lease."""
        ...

    async def expire(self, now: float) -> ExpireResult:
        """Expire overdue leases; in-flight effects become outcome-unknown."""
        ...

    async def reconcile_effect(
        self,
        task_id: UUID,
        *,
        effect_id: UUID,
        resolution: ReconcileResolution,
        now: float,
    ) -> ReconcileResult:
        """Resolve an outcome-unknown effect without replaying it."""
        ...


class InMemoryLeaseStore:
    """Single-process reference implementation of :class:`LeaseStore`."""

    def __init__(self) -> None:
        self._tasks: dict[UUID, TaskRecord] = {}
        self._effects: dict[UUID, dict[UUID, EffectRecord]] = {}
        self._lock = asyncio.Lock()

    # -- reads -------------------------------------------------------------

    async def get_task(self, task_id: UUID) -> TaskRecord | None:
        async with self._lock:
            return self._tasks.get(task_id)

    async def list_effects(self, task_id: UUID) -> tuple[EffectRecord, ...]:
        async with self._lock:
            return tuple(self._effects.get(task_id, {}).values())

    async def register_task(self, definition: TaskDefinition, *, now: float) -> TaskRecord:
        async with self._lock:
            if definition.task_id in self._tasks:
                raise DuplicateTaskError(
                    f"task {definition.task_id} is already registered", task_id=definition.task_id
                )
            record = TaskRecord(
                task_id=definition.task_id,
                definition=definition,
                fence=0,
                status=TaskStatus.PENDING,
                created_at=now,
                updated_at=now,
            )
            self._tasks[definition.task_id] = record
            self._effects[definition.task_id] = {}
            return record

    # -- mutations ---------------------------------------------------------

    async def claim(
        self,
        task_id: UUID,
        *,
        worker_id: UUID,
        lease_id: UUID,
        now: float,
        lease_ttl: float,
    ) -> ClaimResult:
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return ClaimResult(code=Code.TASK_NOT_FOUND)
            if task.status in (TaskStatus.COMPLETED, TaskStatus.CANCELLED):
                return ClaimResult(code=Code.TASK_NOT_CLAIMABLE, task=task)
            if task.lease is not None and task.lease.state is LeaseState.ACTIVE:
                if task.lease.expires_at > now:
                    return ClaimResult(code=Code.DUPLICATE_CLAIM, task=task)
                task = self._expire_task_locked(task, now)
            if task.status is TaskStatus.RECONCILIATION_REQUIRED or self._has_unknown_locked(
                task_id
            ):
                return ClaimResult(code=Code.BLOCKED_UNKNOWN_EFFECT, task=task)
            if task.status is not TaskStatus.PENDING:
                return ClaimResult(code=Code.TASK_NOT_CLAIMABLE, task=task)
            if now >= task.definition.deadline:
                return ClaimResult(code=Code.DEADLINE_EXCEEDED, task=task)
            fence = task.fence + 1
            lease = LeaseView(
                lease_id=lease_id,
                task_id=task_id,
                worker_id=worker_id,
                fence=fence,
                state=LeaseState.ACTIVE,
                claimed_at=now,
                expires_at=min(now + lease_ttl, task.definition.deadline),
            )
            updated = task.model_copy(
                update={
                    "fence": fence,
                    "status": TaskStatus.LEASED,
                    "lease": lease,
                    "updated_at": now,
                }
            )
            self._tasks[task_id] = updated
            return ClaimResult(code=Code.OK, task=updated, lease=lease)

    async def renew(
        self,
        task_id: UUID,
        *,
        lease_id: UUID,
        fence: int,
        now: float,
        lease_ttl: float,
    ) -> LeaseResult:
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return LeaseResult(code=Code.TASK_NOT_FOUND)
            rejected = self._reject_if_not_live_locked(
                task, lease_id=lease_id, fence=fence, now=now
            )
            if rejected is not None:
                return LeaseResult(code=rejected, task=task)
            lease = task.lease
            assert lease is not None
            if now >= task.definition.deadline:
                updated = self._expire_task_locked(task, now)
                return LeaseResult(code=Code.DEADLINE_EXCEEDED, task=updated)
            renewed = lease.model_copy(
                update={"expires_at": min(now + lease_ttl, task.definition.deadline)}
            )
            updated = task.model_copy(update={"lease": renewed, "updated_at": now})
            self._tasks[task_id] = updated
            return LeaseResult(code=Code.OK, task=updated, lease=renewed)

    async def authorize_effect(
        self,
        task_id: UUID,
        *,
        lease_id: UUID,
        fence: int,
        effect_id: UUID,
        now: float,
    ) -> EffectResult:
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return EffectResult(code=Code.TASK_NOT_FOUND)
            rejected = self._reject_if_not_live_locked(
                task, lease_id=lease_id, fence=fence, now=now
            )
            if rejected is not None:
                return EffectResult(code=rejected, task=task)
            if now >= task.definition.deadline:
                updated = self._expire_task_locked(task, now)
                return EffectResult(code=Code.DEADLINE_EXCEEDED, task=updated)
            effects = self._effects.setdefault(task_id, {})
            if effect_id in effects:
                return EffectResult(code=Code.DUPLICATE_EFFECT, task=task)
            effect = EffectRecord(
                effect_id=effect_id,
                task_id=task_id,
                lease_id=lease_id,
                fence=fence,
                state=EffectState.IN_FLIGHT,
                authorized_at=now,
            )
            effects[effect_id] = effect
            return EffectResult(code=Code.OK, task=task, effect=effect)

    async def record_effect_outcome(
        self,
        task_id: UUID,
        *,
        lease_id: UUID,
        fence: int,
        effect_id: UUID,
        outcome: Literal["succeeded", "failed"],
        now: float,
    ) -> EffectResult:
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return EffectResult(code=Code.TASK_NOT_FOUND)
            rejected = self._reject_if_not_live_locked(
                task, lease_id=lease_id, fence=fence, now=now
            )
            if rejected is not None:
                return EffectResult(code=rejected, task=task)
            effects = self._effects.setdefault(task_id, {})
            effect = effects.get(effect_id)
            if effect is None:
                return EffectResult(code=Code.EFFECT_NOT_FOUND, task=task)
            if effect.lease_id != lease_id or effect.fence != fence:
                return EffectResult(code=Code.STALE_FENCE, task=task)
            if effect.state is not EffectState.IN_FLIGHT:
                return EffectResult(code=Code.EFFECT_NOT_IN_FLIGHT, task=task, effect=effect)
            terminal = EffectState.SUCCEEDED if outcome == "succeeded" else EffectState.FAILED
            updated = effect.model_copy(update={"state": terminal, "resolved_at": now})
            effects[effect_id] = updated
            return EffectResult(code=Code.OK, task=task, effect=updated)

    async def settle(
        self,
        task_id: UUID,
        *,
        lease_id: UUID,
        fence: int,
        result_digest: str,
        now: float,
    ) -> SettleResult:
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return SettleResult(code=Code.TASK_NOT_FOUND)
            rejected = self._reject_if_not_live_locked(
                task, lease_id=lease_id, fence=fence, now=now
            )
            if rejected is not None:
                return SettleResult(code=rejected, task=task)
            effects = self._effects.setdefault(task_id, {})
            in_flight = tuple(e for e in effects.values() if e.state is EffectState.IN_FLIGHT)
            unknown: list[EffectRecord] = []
            for effect in in_flight:
                marked = effect.model_copy(update={"state": EffectState.OUTCOME_UNKNOWN})
                effects[effect.effect_id] = marked
                unknown.append(marked)
            if unknown:
                lease = task.lease
                assert lease is not None
                updated_lease = lease.model_copy(update={"state": LeaseState.RELEASED})
                updated = task.model_copy(
                    update={
                        "status": TaskStatus.RECONCILIATION_REQUIRED,
                        "lease": updated_lease,
                        "updated_at": now,
                    }
                )
                self._tasks[task_id] = updated
                return SettleResult(
                    code=Code.IN_FLIGHT_EFFECTS,
                    task=updated,
                    unknown_effects=tuple(unknown),
                )
            if self._has_unknown_locked(task_id):
                return SettleResult(code=Code.BLOCKED_UNKNOWN_EFFECT, task=task)
            lease = task.lease
            assert lease is not None
            released_lease = lease.model_copy(update={"state": LeaseState.RELEASED})
            updated = task.model_copy(
                update={
                    "status": TaskStatus.COMPLETED,
                    "lease": released_lease,
                    "result_digest": result_digest,
                    "updated_at": now,
                }
            )
            self._tasks[task_id] = updated
            return SettleResult(code=Code.OK, task=updated)

    async def cancel(self, task_id: UUID, *, now: float) -> CancelResult:
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return CancelResult(code=Code.TASK_NOT_FOUND)
            if task.status is TaskStatus.CANCELLED:
                return CancelResult(code=Code.OK, task=task)
            cancelled_lease: LeaseView | None = None
            lease = task.lease
            if lease is not None and lease.state is LeaseState.ACTIVE:
                cancelled_lease = lease.model_copy(update={"state": LeaseState.CANCELLED})
            effects = self._effects.setdefault(task_id, {})
            for effect_id, effect in tuple(effects.items()):
                if effect.state is EffectState.IN_FLIGHT:
                    effects[effect_id] = effect.model_copy(
                        update={"state": EffectState.OUTCOME_UNKNOWN}
                    )
            updated = task.model_copy(
                update={
                    "status": TaskStatus.CANCELLED,
                    "lease": cancelled_lease if cancelled_lease is not None else task.lease,
                    "updated_at": now,
                }
            )
            self._tasks[task_id] = updated
            return CancelResult(code=Code.OK, task=updated, cancelled_lease=cancelled_lease)

    async def expire(self, now: float) -> ExpireResult:
        async with self._lock:
            expired_leases: list[LeaseView] = []
            unknown_effects: list[EffectRecord] = []
            updated_tasks: list[TaskRecord] = []
            for task_id in sorted(self._tasks, key=str):
                task = self._tasks[task_id]
                lease = task.lease
                if lease is None or lease.state is not LeaseState.ACTIVE or lease.expires_at > now:
                    continue
                before = self._unknown_ids_locked(task_id)
                expired = lease.model_copy(update={"state": LeaseState.EXPIRED})
                updated = self._expire_task_locked(task, now)
                expired_leases.append(expired)
                after = self._unknown_ids_locked(task_id)
                for effect_id in after:
                    if effect_id not in before:
                        effect = self._effects[task_id][effect_id]
                        unknown_effects.append(effect)
                updated_tasks.append(updated)
            return ExpireResult(
                expired_leases=tuple(expired_leases),
                unknown_effects=tuple(unknown_effects),
                tasks=tuple(updated_tasks),
            )

    async def reconcile_effect(
        self,
        task_id: UUID,
        *,
        effect_id: UUID,
        resolution: ReconcileResolution,
        now: float,
    ) -> ReconcileResult:
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return ReconcileResult(code=Code.TASK_NOT_FOUND)
            effects = self._effects.setdefault(task_id, {})
            effect = effects.get(effect_id)
            if effect is None:
                return ReconcileResult(code=Code.EFFECT_NOT_FOUND, task=task)
            if effect.state is not EffectState.OUTCOME_UNKNOWN:
                return ReconcileResult(code=Code.EFFECT_NOT_UNKNOWN, task=task, effect=effect)
            terminal = {
                ReconcileResolution.SUCCEEDED: EffectState.SUCCEEDED,
                ReconcileResolution.FAILED: EffectState.FAILED,
                ReconcileResolution.NOT_EXECUTED: EffectState.NOT_EXECUTED,
            }[resolution]
            updated_effect = effect.model_copy(update={"state": terminal, "resolved_at": now})
            effects[effect_id] = updated_effect
            updated_task = task
            if task.status is TaskStatus.RECONCILIATION_REQUIRED and not self._has_unknown_locked(
                task_id
            ):
                updated_task = task.model_copy(
                    update={"status": TaskStatus.PENDING, "updated_at": now}
                )
                self._tasks[task_id] = updated_task
            return ReconcileResult(code=Code.OK, task=updated_task, effect=updated_effect)

    # -- internals (lock held) --------------------------------------------

    def _has_unknown_locked(self, task_id: UUID) -> bool:
        return any(
            effect.state is EffectState.OUTCOME_UNKNOWN
            for effect in self._effects.get(task_id, {}).values()
        )

    def _unknown_ids_locked(self, task_id: UUID) -> list[UUID]:
        return [
            effect_id
            for effect_id, effect in self._effects.get(task_id, {}).items()
            if effect.state is EffectState.OUTCOME_UNKNOWN
        ]

    def _expire_task_locked(self, task: TaskRecord, now: float) -> TaskRecord:
        """Expire an overdue active lease and mark in-flight effects unknown."""
        lease = task.lease
        if lease is None or lease.state is not LeaseState.ACTIVE:
            return task
        updated_lease = lease.model_copy(update={"state": LeaseState.EXPIRED})
        effects = self._effects.setdefault(task.task_id, {})
        for effect_id, effect in tuple(effects.items()):
            if effect.state is EffectState.IN_FLIGHT:
                effects[effect_id] = effect.model_copy(
                    update={"state": EffectState.OUTCOME_UNKNOWN}
                )
        status = (
            TaskStatus.RECONCILIATION_REQUIRED
            if self._has_unknown_locked(task.task_id)
            else TaskStatus.PENDING
        )
        updated = task.model_copy(
            update={"status": status, "lease": updated_lease, "updated_at": now}
        )
        self._tasks[task.task_id] = updated
        return updated

    def _reject_if_not_live_locked(
        self,
        task: TaskRecord,
        *,
        lease_id: UUID,
        fence: int,
        now: float,
    ) -> Code | None:
        """Validate the presented lease/fence against authoritative state."""
        if task.status is TaskStatus.CANCELLED:
            return Code.TASK_CANCELLED
        if task.status is TaskStatus.COMPLETED:
            return Code.TASK_NOT_CLAIMABLE
        lease = task.lease
        if task.fence != fence or lease is None or lease.lease_id != lease_id:
            return Code.STALE_FENCE
        if lease.state is LeaseState.EXPIRED:
            return Code.LEASE_EXPIRED
        if lease.state is not LeaseState.ACTIVE:
            return Code.STALE_FENCE
        if now >= lease.expires_at:
            self._expire_task_locked(task, now)
            return Code.LEASE_EXPIRED
        if task.status is not TaskStatus.LEASED:
            return Code.STALE_FENCE
        return None


__all__ = [
    "CancelResult",
    "ClaimResult",
    "Code",
    "EffectResult",
    "ExpireResult",
    "InMemoryLeaseStore",
    "LeaseResult",
    "LeaseStore",
    "ReconcileResult",
    "SettleResult",
]
