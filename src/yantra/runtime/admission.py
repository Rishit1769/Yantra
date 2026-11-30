"""Atomic, fair resource admission for the YANTRA runtime (P02).

This module is a pure, in-process scheduler. It owns one reservation ledger,
one bounded fair queue and one generation counter, all guarded by a single
:class:`asyncio.Lock`. Nothing inside the critical section awaits I/O, runs a
user callback or touches persistence: granting a waiter only resolves an
:class:`asyncio.Future`, whose callbacks are scheduled by the event loop after
the lock is released.

Capacity is supplied by the caller (the future host adapter samples the
platform, subtracts OS headroom and passes the effective vector). Deadlines are
absolute values on an injectable monotonic clock, so queue expiry can be driven
deterministically by the adapter's bounded timer instead of a per-waiter timer.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from yantra.core.errors import YantraError

#: Canonical dimension order used by every comparison, error and diagnostic.
DIMENSIONS: Final[tuple[str, ...]] = (
    "execution",
    "memory_bytes",
    "cpu_millicores",
    "disk_bytes",
    "provider_requests",
    "worker_slots",
)

#: Prototype queue bounds from the approved specification (§4.7); callers may
#: override them with explicit numeric configuration.
DEFAULT_GLOBAL_QUEUE_LIMIT: Final = 256
DEFAULT_PER_ROOT_QUEUE_LIMIT: Final = 32

#: Bounded idempotency window: a release repeated after this many newer leases
#: have been retired is reported as an unknown lease instead of a no-op.
MAX_RETIRED_LEASES: Final = 1024

QueueScope = Literal["global", "root"]


class AdmissionError(YantraError):
    """Base class for scheduler admission and lease errors."""

    code = "admission_error"


class DemandNotSatisfiableError(AdmissionError):
    """Demand exceeds effective capacity in at least one dimension.

    The request is rejected immediately and never queued, because no release
    of an existing lease could ever make it feasible.
    """

    code = "demand_not_satisfiable"

    def __init__(
        self,
        message: str,
        *,
        demand: ResourceVector,
        capacity: ResourceVector,
        blocking_dimensions: tuple[str, ...],
    ) -> None:
        self.demand = demand
        self.capacity = capacity
        self.blocking_dimensions = blocking_dimensions
        self.limiting_dimension = blocking_dimensions[0] if blocking_dimensions else None
        super().__init__(message)


class AdmissionQueueSaturatedError(AdmissionError):
    """The bounded admission queue would exceed its global or per-root limit."""

    code = "admission_queue_saturated"

    def __init__(
        self,
        message: str,
        *,
        scope: QueueScope,
        limit: int,
        root_id: UUID | None,
    ) -> None:
        self.scope = scope
        self.limit = limit
        self.root_id = root_id
        super().__init__(message)


class DuplicateAdmissionError(AdmissionError):
    """A task identifier is already queued or already holds a lease."""

    code = "duplicate_admission"

    def __init__(self, message: str, *, task_id: UUID) -> None:
        self.task_id = task_id
        super().__init__(message)


class AdmissionDeadlineExceededError(AdmissionError):
    """A deadline passed before the request was admitted."""

    code = "admission_deadline_exceeded"

    def __init__(self, message: str, *, task_id: UUID, deadline: float | None) -> None:
        self.task_id = task_id
        self.deadline = deadline
        super().__init__(message)


class InvalidLeaseError(AdmissionError):
    """A release refers to a lease the ledger does not know about."""

    code = "invalid_lease"

    def __init__(self, message: str, *, lease_id: UUID) -> None:
        self.lease_id = lease_id
        super().__init__(message)


class StaleLeaseError(InvalidLeaseError):
    """A release presented a generation that is not the active one."""

    code = "stale_lease"

    def __init__(self, message: str, *, lease_id: UUID, generation: int) -> None:
        self.generation = generation
        super().__init__(message, lease_id=lease_id)


class ResourceVector(BaseModel):
    """Immutable, validated nonnegative resource demand or capacity.

    Every dimension is an integer count the scheduler can compare and add
    without rounding. Memory, CPU and disk are expressed in bytes or
    millicores; the scheduler itself never samples them.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    execution: int = Field(default=0, ge=0)
    memory_bytes: int = Field(default=0, ge=0)
    cpu_millicores: int = Field(default=0, ge=0)
    disk_bytes: int = Field(default=0, ge=0)
    provider_requests: int = Field(default=0, ge=0)
    worker_slots: int = Field(default=0, ge=0)

    def to_mapping(self) -> dict[str, int]:
        """Return the vector keyed by the canonical dimension names."""
        return {
            "execution": self.execution,
            "memory_bytes": self.memory_bytes,
            "cpu_millicores": self.cpu_millicores,
            "disk_bytes": self.disk_bytes,
            "provider_requests": self.provider_requests,
            "worker_slots": self.worker_slots,
        }

    def plus(self, other: ResourceVector) -> ResourceVector:
        """Return the componentwise sum."""
        mine = self.to_mapping()
        theirs = other.to_mapping()
        return ResourceVector(**{name: mine[name] + theirs[name] for name in DIMENSIONS})

    def minus(self, other: ResourceVector) -> ResourceVector:
        """Return the componentwise difference; raising if a dimension goes negative."""
        mine = self.to_mapping()
        theirs = other.to_mapping()
        values = {name: mine[name] - theirs[name] for name in DIMENSIONS}
        if any(value < 0 for value in values.values()):
            raise ValueError("resource vector subtraction would be negative")
        return ResourceVector(**values)

    def minus_clamped(self, other: ResourceVector) -> ResourceVector:
        """Return the componentwise difference floored at zero per dimension."""
        mine = self.to_mapping()
        theirs = other.to_mapping()
        return ResourceVector(**{name: max(0, mine[name] - theirs[name]) for name in DIMENSIONS})

    def fits_within(self, other: ResourceVector) -> bool:
        """Return whether every dimension is at most the corresponding one."""
        mine = self.to_mapping()
        theirs = other.to_mapping()
        return all(mine[name] <= theirs[name] for name in DIMENSIONS)

    def exceeds(self, other: ResourceVector) -> tuple[str, ...]:
        """Return the dimensions where this vector is greater, in canonical order."""
        mine = self.to_mapping()
        theirs = other.to_mapping()
        return tuple(name for name in DIMENSIONS if mine[name] > theirs[name])

    def is_zero(self) -> bool:
        """Return whether every dimension is zero."""
        return all(value == 0 for value in self.to_mapping().values())


class AdmissionRequest(BaseModel):
    """One immutable admission attempt.

    ``deadline`` is an absolute instant on the scheduler's monotonic clock, not
    a duration; ``None`` means the caller applies no admission deadline.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: UUID
    root_id: UUID
    owner_id: UUID
    demand: ResourceVector
    deadline: float | None = Field(default=None, allow_inf_nan=False)

    @field_validator("demand")
    @classmethod
    def demand_reserves_a_resource(cls, value: ResourceVector) -> ResourceVector:
        if value.is_zero():
            raise ValueError("admission demand must reserve at least one resource")
        return value

    @field_validator("deadline")
    @classmethod
    def deadline_is_nonnegative(cls, value: float | None) -> float | None:
        if value is not None and (not math.isfinite(value) or value < 0):
            raise ValueError("deadline must be a finite nonnegative monotonic instant")
        return value


class AdmissionSnapshot(BaseModel):
    """Read-only view of ledger and queue state for diagnostics and tests."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    capacity: ResourceVector
    reserved: ResourceVector
    available: ResourceVector
    queued: int = Field(ge=0)
    active_leases: int = Field(ge=0)
    queued_task_ids: tuple[UUID, ...] = ()
    grants_total: int = Field(default=0, ge=0)
    releases_total: int = Field(default=0, ge=0)
    expired_total: int = Field(default=0, ge=0)


@dataclass(slots=True)
class _Waiter:
    """Queued admission attempt. Only mutated under the scheduler lock."""

    request: AdmissionRequest
    future: asyncio.Future[AdmissionLease]
    lease: AdmissionLease | None = None


@dataclass(frozen=True, slots=True)
class AdmissionLease:
    """A generation-bound grant of exactly one resource vector.

    Release is idempotent by ``(lease_id, generation)``: repeating it after a
    successful release returns ``False``. A lease whose generation does not
    match the ledger raises :class:`StaleLeaseError` and leaves the active
    reservation untouched.
    """

    lease_id: UUID
    task_id: UUID
    root_id: UUID
    owner_id: UUID
    demand: ResourceVector
    generation: int
    acquired_at: float
    _scheduler: AdmissionScheduler = field(repr=False, compare=False)

    @property
    def released(self) -> bool:
        """Advisory read: whether this lease has already been released."""
        return self._scheduler.is_released(self.lease_id)

    async def release(self) -> bool:
        """Release the reservation; return ``True`` only for the first release."""
        return await self._scheduler.release(self.lease_id, self.generation)

    async def __aenter__(self) -> AdmissionLease:
        return self

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        await self.release()


class AdmissionScheduler:
    """Atomic resource reservation ledger with a bounded, fair queue.

    Invariants, all enforced while holding ``self._lock``:

    * a task identifier is either queued or holding at most one lease;
    * ``_reserved`` equals the componentwise sum of the active leases;
    * a waiter is removed from the queue before its future resolves;
    * capacity changes never reclaim an existing lease.
    """

    def __init__(
        self,
        capacity: ResourceVector,
        *,
        global_queue_limit: int = DEFAULT_GLOBAL_QUEUE_LIMIT,
        per_root_queue_limit: int = DEFAULT_PER_ROOT_QUEUE_LIMIT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if global_queue_limit < 1:
            raise ValueError("global_queue_limit must be at least 1")
        if per_root_queue_limit < 1:
            raise ValueError("per_root_queue_limit must be at least 1")
        self._capacity = capacity
        self._global_queue_limit = global_queue_limit
        self._per_root_queue_limit = per_root_queue_limit
        self._clock = clock
        self._lock = asyncio.Lock()
        self._reserved = ResourceVector()
        self._held: dict[UUID, AdmissionLease] = {}
        self._held_tasks: dict[UUID, UUID] = {}
        self._retired: dict[UUID, int] = {}
        self._waiting: dict[UUID, _Waiter] = {}
        self._queues: dict[tuple[UUID, UUID], deque[_Waiter]] = {}
        self._rotation: deque[tuple[UUID, UUID]] = deque()
        self._root_waiting: dict[UUID, int] = {}
        self._queued_count = 0
        self._generation = 0
        self._grants_total = 0
        self._releases_total = 0
        self._expired_total = 0

    # -- public API ---------------------------------------------------------

    @property
    def capacity(self) -> ResourceVector:
        """The current effective capacity (read without the lock)."""
        return self._capacity

    async def acquire(self, request: AdmissionRequest) -> AdmissionLease:
        """Grant the request atomically or wait in the bounded fair queue.

        Raises a typed error instead of waiting when the demand can never fit,
        the task identifier is already in flight, the queue is saturated or the
        deadline has already passed.
        """
        waiter: _Waiter | None = None
        async with self._lock:
            self._reject_duplicate_locked(request.task_id)
            blocking = request.demand.exceeds(self._capacity)
            if blocking:
                raise DemandNotSatisfiableError(
                    f"demand for task {request.task_id} exceeds capacity on {blocking[0]}",
                    demand=request.demand,
                    capacity=self._capacity,
                    blocking_dimensions=blocking,
                )
            now = self._clock()
            if request.deadline is not None and request.deadline <= now:
                raise AdmissionDeadlineExceededError(
                    f"deadline for task {request.task_id} already passed",
                    task_id=request.task_id,
                    deadline=request.deadline,
                )
            if self._queued_count == 0 and request.demand.fits_within(self._available_locked()):
                return self._grant_locked(request, now)

            waiter = _Waiter(request=request, future=asyncio.get_running_loop().create_future())
            self._enqueue_locked(waiter)
            self._drain_locked()
            granted = waiter.lease
        if granted is not None:
            return granted

        assert waiter is not None
        try:
            return await waiter.future
        except BaseException:
            async with self._lock:
                if waiter.lease is not None:
                    self._release_active_locked(waiter.lease)
                else:
                    self._remove_waiter_locked(waiter)
                self._consume_future_outcome(waiter)
                self._drain_locked()
            raise

    async def release(self, lease_id: UUID, generation: int) -> bool:
        """Release a lease by identifier and generation.

        Returns ``False`` for a repeat release of the same generation and raises
        :class:`InvalidLeaseError` for an unknown lease or
        :class:`StaleLeaseError` when the generation is not the active one.
        """
        async with self._lock:
            active = self._held.get(lease_id)
            if active is None:
                retired = self._retired.get(lease_id)
                if retired is None:
                    raise InvalidLeaseError(f"unknown lease {lease_id}", lease_id=lease_id)
                if retired != generation:
                    raise StaleLeaseError(
                        f"stale lease generation for {lease_id}",
                        lease_id=lease_id,
                        generation=generation,
                    )
                return False
            if active.generation != generation:
                raise StaleLeaseError(
                    f"stale lease generation for {lease_id}",
                    lease_id=lease_id,
                    generation=generation,
                )
            self._release_active_locked(active)
            self._drain_locked()
            return True

    async def split(
        self,
        lease_id: UUID,
        generation: int,
        *,
        retained_task_id: UUID,
        retained: ResourceVector,
    ) -> tuple[AdmissionLease, AdmissionLease]:
        """Partition one live lease into an active and a retained lease.

        The original lease is retired and replaced, in a single critical
        section, by two fresh generation-bound leases whose demands sum to the
        original. The active lease keeps the original task identity; the
        retained lease belongs to the caller-provided ``retained_task_id``.
        Owner, root and acquisition time are preserved on both.

        The ledger total does not change, so no waiter is granted and no
        intermediate capacity is observable while the split runs. Both new
        leases are released independently and idempotently.

        Raises :class:`InvalidLeaseError` for an unknown or already retired
        lease, :class:`StaleLeaseError` for a generation that is not the active
        one, :class:`DuplicateAdmissionError` when ``retained_task_id`` is
        already queued or leased, and :class:`ValueError` when ``retained`` is
        zero, equal to the demand or not a strict subset of it. Nothing is
        mutated on rejection.
        """
        async with self._lock:
            lease = self._require_active_lease_locked(lease_id, generation)
            active_demand = self._partition_demand_locked(lease.demand, retained)
            self._reject_duplicate_locked(retained_task_id)
            self._retire_lease_locked(lease)
            active_lease = self._issue_lease_locked(
                task_id=lease.task_id,
                root_id=lease.root_id,
                owner_id=lease.owner_id,
                demand=active_demand,
                acquired_at=lease.acquired_at,
            )
            retained_lease = self._issue_lease_locked(
                task_id=retained_task_id,
                root_id=lease.root_id,
                owner_id=lease.owner_id,
                demand=retained,
                acquired_at=lease.acquired_at,
            )
            # ``_reserved`` is intentionally untouched: the two fresh demands
            # sum to the retired demand, so no capacity becomes available and
            # waiters must not be re-evaluated.
        return active_lease, retained_lease

    async def expire_deadlines(self, *, now: float | None = None) -> tuple[UUID, ...]:
        """Reap queued requests whose deadline passed and wake eligible waiters.

        The host adapter drives this from its bounded timer and on every
        admission/completion event; no reservation is ever created for an
        expired waiter.
        """
        async with self._lock:
            expired = self._expire_locked(self._clock() if now is None else now)
            self._drain_locked()
        return expired

    async def set_capacity(self, capacity: ResourceVector) -> None:
        """Replace effective capacity without retroactively reclaiming leases."""
        async with self._lock:
            self._capacity = capacity
            self._drain_locked()

    async def snapshot(self) -> AdmissionSnapshot:
        """Return a consistent ledger and queue view."""
        async with self._lock:
            return AdmissionSnapshot(
                capacity=self._capacity,
                reserved=self._reserved,
                available=self._available_locked(),
                queued=self._queued_count,
                active_leases=len(self._held),
                queued_task_ids=tuple(self._waiting),
                grants_total=self._grants_total,
                releases_total=self._releases_total,
                expired_total=self._expired_total,
            )

    def is_released(self, lease_id: UUID) -> bool:
        """Advisory check used by the lease handle; not a synchronization point."""
        return lease_id not in self._held and lease_id in self._retired

    # -- ledger and queue internals (lock held by the caller) ---------------

    def _available_locked(self) -> ResourceVector:
        return self._capacity.minus_clamped(self._reserved)

    def _reject_duplicate_locked(self, task_id: UUID) -> None:
        if task_id in self._held_tasks or task_id in self._waiting:
            raise DuplicateAdmissionError(
                f"task {task_id} is already queued or holds a lease", task_id=task_id
            )

    def _issue_lease_locked(
        self,
        *,
        task_id: UUID,
        root_id: UUID,
        owner_id: UUID,
        demand: ResourceVector,
        acquired_at: float,
    ) -> AdmissionLease:
        """Register a new generation-bound lease against an already reserved vector."""
        self._generation += 1
        lease = AdmissionLease(
            lease_id=uuid4(),
            task_id=task_id,
            root_id=root_id,
            owner_id=owner_id,
            demand=demand,
            generation=self._generation,
            acquired_at=acquired_at,
            _scheduler=self,
        )
        self._held[lease.lease_id] = lease
        self._held_tasks[task_id] = lease.lease_id
        self._grants_total += 1
        return lease

    def _grant_locked(self, request: AdmissionRequest, now: float) -> AdmissionLease:
        lease = self._issue_lease_locked(
            task_id=request.task_id,
            root_id=request.root_id,
            owner_id=request.owner_id,
            demand=request.demand,
            acquired_at=now,
        )
        self._reserved = self._reserved.plus(request.demand)
        return lease

    def _retire_lease_locked(self, lease: AdmissionLease) -> None:
        """Drop an active lease from the ledger and record its generation."""
        self._held.pop(lease.lease_id, None)
        self._held_tasks.pop(lease.task_id, None)
        self._retired[lease.lease_id] = lease.generation
        if len(self._retired) > MAX_RETIRED_LEASES:
            self._retired.pop(next(iter(self._retired)))
        self._releases_total += 1

    def _release_active_locked(self, lease: AdmissionLease) -> None:
        if lease.lease_id not in self._held:
            return
        self._retire_lease_locked(lease)
        self._reserved = self._reserved.minus(lease.demand)

    def _require_active_lease_locked(self, lease_id: UUID, generation: int) -> AdmissionLease:
        """Return the live lease for exactly this identity and generation."""
        active = self._held.get(lease_id)
        if active is None:
            retired = self._retired.get(lease_id)
            if retired is None:
                raise InvalidLeaseError(f"unknown lease {lease_id}", lease_id=lease_id)
            if retired != generation:
                raise StaleLeaseError(
                    f"stale lease generation for {lease_id}",
                    lease_id=lease_id,
                    generation=generation,
                )
            raise InvalidLeaseError(f"lease {lease_id} is not active", lease_id=lease_id)
        if active.generation != generation:
            raise StaleLeaseError(
                f"stale lease generation for {lease_id}",
                lease_id=lease_id,
                generation=generation,
            )
        return active

    def _partition_demand_locked(
        self, demand: ResourceVector, retained: ResourceVector
    ) -> ResourceVector:
        """Validate the retained vector and return the residual active demand."""
        if retained.is_zero():
            raise ValueError("retained split vector must reserve at least one resource")
        if not retained.fits_within(demand):
            raise ValueError("retained split vector must be a subset of the lease demand")
        active = demand.minus(retained)
        if active.is_zero():
            raise ValueError("retained split vector must be a strict subset of the lease demand")
        return active

    def _enqueue_locked(self, waiter: _Waiter) -> None:
        request = waiter.request
        if self._queued_count >= self._global_queue_limit:
            raise AdmissionQueueSaturatedError(
                "admission queue is at its global limit",
                scope="global",
                limit=self._global_queue_limit,
                root_id=request.root_id,
            )
        if self._root_waiting.get(request.root_id, 0) >= self._per_root_queue_limit:
            raise AdmissionQueueSaturatedError(
                "admission queue is at its per-root limit",
                scope="root",
                limit=self._per_root_queue_limit,
                root_id=request.root_id,
            )
        key = (request.owner_id, request.root_id)
        queue = self._queues.get(key)
        if queue is None:
            queue = deque[_Waiter]()
            self._queues[key] = queue
            self._rotation.append(key)
        queue.append(waiter)
        self._waiting[request.task_id] = waiter
        self._root_waiting[request.root_id] = self._root_waiting.get(request.root_id, 0) + 1
        self._queued_count += 1

    def _remove_waiter_locked(self, waiter: _Waiter) -> None:
        request = waiter.request
        if self._waiting.get(request.task_id) is not waiter:
            return
        del self._waiting[request.task_id]
        key = (request.owner_id, request.root_id)
        queue = self._queues.get(key)
        if queue is not None:
            try:
                queue.remove(waiter)
            except ValueError:
                pass
            if not queue:
                del self._queues[key]
                try:
                    self._rotation.remove(key)
                except ValueError:
                    pass
        remaining_root = self._root_waiting.get(request.root_id, 0) - 1
        if remaining_root > 0:
            self._root_waiting[request.root_id] = remaining_root
        else:
            self._root_waiting.pop(request.root_id, None)
        self._queued_count -= 1

    def _rotate_past(self, key: tuple[UUID, UUID]) -> None:
        if key not in self._rotation:
            return
        while self._rotation[0] != key:
            self._rotation.rotate(-1)
        self._rotation.rotate(-1)

    def _expire_locked(self, now: float) -> tuple[UUID, ...]:
        expired: list[UUID] = []
        for waiter in tuple(self._waiting.values()):
            deadline = waiter.request.deadline
            if deadline is None or deadline > now:
                continue
            self._remove_waiter_locked(waiter)
            self._expired_total += 1
            expired.append(waiter.request.task_id)
            if not waiter.future.done():
                waiter.future.set_exception(
                    AdmissionDeadlineExceededError(
                        f"deadline for task {waiter.request.task_id} passed while queued",
                        task_id=waiter.request.task_id,
                        deadline=deadline,
                    )
                )
        return tuple(expired)

    def _drain_locked(self) -> None:
        """Grant feasible waiters, rotating roots so one backlog cannot stall others.

        Within one owner/root queue the scan is FIFO, but a vector that cannot
        fit today is skipped so it never blocks smaller or already-feasible work.
        """
        now = self._clock()
        self._expire_locked(now)
        while self._queued_count:
            available = self._available_locked()
            if available.is_zero():
                return
            granted = False
            for key in tuple(self._rotation):
                queue = self._queues.get(key)
                if not queue:
                    continue
                selected: _Waiter | None = None
                for waiter in queue:
                    if waiter.future.done():
                        continue
                    if waiter.request.demand.fits_within(available):
                        selected = waiter
                        break
                if selected is None:
                    continue
                lease = self._grant_locked(selected.request, now)
                self._remove_waiter_locked(selected)
                selected.lease = lease
                selected.future.set_result(lease)
                self._rotate_past(key)
                granted = True
                break
            if not granted:
                return

    def _consume_future_outcome(self, waiter: _Waiter) -> None:
        """Retrieve a pending exception after cancellation so it is never orphaned."""
        future = waiter.future
        if future.done() and not future.cancelled():
            try:
                future.exception()
            except BaseException:
                pass
