"""Focused tests for the P02 atomic resource admission scheduler."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from yantra.runtime.admission import (
    DIMENSIONS,
    AdmissionDeadlineExceededError,
    AdmissionLease,
    AdmissionQueueSaturatedError,
    AdmissionRequest,
    AdmissionScheduler,
    DemandNotSatisfiableError,
    DuplicateAdmissionError,
    InvalidLeaseError,
    ResourceVector,
    StaleLeaseError,
)

OWNER = UUID("123e4567-e89b-12d3-a456-426614174000")
OTHER_OWNER = UUID("0f8fad5b-d9cb-469f-a165-70867728950e")
ROOT_A = UUID("aaaaaaaa-1111-4111-8111-111111111111")
ROOT_B = UUID("bbbbbbbb-2222-4222-8222-222222222222")


class FakeClock:
    """Injectable monotonic clock so deadline tests never sleep."""

    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _vector(**values: int) -> ResourceVector:
    return ResourceVector(**values)


def _request(
    *,
    task_id: UUID | None = None,
    root_id: UUID = ROOT_A,
    owner_id: UUID = OWNER,
    demand: ResourceVector | None = None,
    deadline: float | None = None,
) -> AdmissionRequest:
    return AdmissionRequest(
        task_id=task_id if task_id is not None else uuid4(),
        root_id=root_id,
        owner_id=owner_id,
        demand=demand if demand is not None else ResourceVector(execution=1),
        deadline=deadline,
    )


async def _wait_queued(scheduler: AdmissionScheduler, expected: int) -> None:
    for _ in range(200):
        if (await scheduler.snapshot()).queued == expected:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"queue never reached {expected} waiting task(s)")


def test_vector_accepts_only_named_nonnegative_integers() -> None:
    assert ResourceVector().is_zero()
    assert tuple(ResourceVector().to_mapping()) == DIMENSIONS
    with pytest.raises(ValidationError):
        ResourceVector(execution=-1)
    with pytest.raises(ValidationError):
        ResourceVector(unknown_dimension=1)  # type: ignore[call-arg]


def test_request_rejects_non_finite_deadline() -> None:
    with pytest.raises(ValidationError):
        AdmissionRequest(
            task_id=uuid4(),
            root_id=ROOT_A,
            owner_id=OWNER,
            demand=ResourceVector(execution=1),
            deadline=float("nan"),
        )


async def test_multi_resource_vector_is_acquired_atomically() -> None:
    scheduler = AdmissionScheduler(_vector(execution=2, memory_bytes=10))
    held = await scheduler.acquire(_request(demand=_vector(execution=1, memory_bytes=10)))
    assert (await scheduler.snapshot()).reserved == _vector(execution=1, memory_bytes=10)

    waiting = asyncio.create_task(
        scheduler.acquire(_request(demand=_vector(execution=1, memory_bytes=1)))
    )
    await _wait_queued(scheduler, 1)
    # Execution capacity is free but memory is not; no partial reservation is taken.
    snapshot = await scheduler.snapshot()
    assert snapshot.reserved == _vector(execution=1, memory_bytes=10)
    assert not waiting.done()

    await held.release()
    lease = await waiting
    assert (await scheduler.snapshot()).reserved == _vector(execution=1, memory_bytes=1)
    await lease.release()
    assert (await scheduler.snapshot()).reserved.is_zero()


async def test_impossible_demand_is_rejected_without_queueing() -> None:
    scheduler = AdmissionScheduler(_vector(execution=2, memory_bytes=10))
    with pytest.raises(DemandNotSatisfiableError) as caught:
        await scheduler.acquire(_request(demand=_vector(execution=3)))
    assert caught.value.limiting_dimension == "execution"
    assert caught.value.code == "demand_not_satisfiable"
    snapshot = await scheduler.snapshot()
    assert snapshot.queued == 0
    assert snapshot.active_leases == 0
    assert snapshot.reserved.is_zero()


def test_request_rejects_zero_demand() -> None:
    with pytest.raises(ValidationError, match="must reserve at least one resource"):
        _request(demand=ResourceVector())


async def test_duplicate_task_identifier_is_rejected_while_held_and_while_queued() -> None:
    scheduler = AdmissionScheduler(_vector(execution=1))
    task_id = uuid4()
    lease = await scheduler.acquire(_request(task_id=task_id))
    with pytest.raises(DuplicateAdmissionError):
        await scheduler.acquire(_request(task_id=task_id))
    await lease.release()

    blocker = await scheduler.acquire(_request())
    waiting = asyncio.create_task(scheduler.acquire(_request(task_id=task_id)))
    await _wait_queued(scheduler, 1)
    with pytest.raises(DuplicateAdmissionError):
        await scheduler.acquire(_request(task_id=task_id))
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await blocker.release()
    assert (await scheduler.snapshot()).reserved.is_zero()


async def test_queue_bounds_are_explicit_global_and_per_root() -> None:
    scheduler = AdmissionScheduler(
        _vector(execution=1), global_queue_limit=2, per_root_queue_limit=1
    )
    holder = await scheduler.acquire(_request(root_id=ROOT_B, owner_id=OTHER_OWNER))

    first = asyncio.create_task(scheduler.acquire(_request(root_id=ROOT_A)))
    await _wait_queued(scheduler, 1)

    with pytest.raises(AdmissionQueueSaturatedError) as root_error:
        await scheduler.acquire(_request(root_id=ROOT_A))
    assert root_error.value.scope == "root"
    assert root_error.value.limit == 1

    second = asyncio.create_task(scheduler.acquire(_request(root_id=ROOT_B, owner_id=OWNER)))
    await _wait_queued(scheduler, 2)
    with pytest.raises(AdmissionQueueSaturatedError) as global_error:
        await scheduler.acquire(_request(root_id=uuid4()))
    assert global_error.value.scope == "global"
    assert global_error.value.limit == 2

    for task in (first, second):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await holder.release()
    assert (await scheduler.snapshot()).reserved.is_zero()


async def test_fifo_within_root_and_rotation_across_roots() -> None:
    scheduler = AdmissionScheduler(_vector(execution=1))
    holder = await scheduler.acquire(_request(root_id=ROOT_A))

    a1 = asyncio.create_task(scheduler.acquire(_request(root_id=ROOT_A)))
    await _wait_queued(scheduler, 1)
    a2 = asyncio.create_task(scheduler.acquire(_request(root_id=ROOT_A)))
    await _wait_queued(scheduler, 2)
    b1 = asyncio.create_task(scheduler.acquire(_request(root_id=ROOT_B, owner_id=OTHER_OWNER)))
    await _wait_queued(scheduler, 3)

    await holder.release()
    lease_a1 = await a1
    assert isinstance(lease_a1, AdmissionLease)
    await lease_a1.release()

    # Root A still has a backlog, but rotation lets root B run next.
    lease_b1 = await b1
    await lease_b1.release()
    lease_a2 = await a2
    await lease_a2.release()

    assert (await scheduler.snapshot()).reserved.is_zero()


async def test_blocked_root_does_not_stall_another_owner() -> None:
    scheduler = AdmissionScheduler(_vector(execution=1, memory_bytes=10))
    holder = await scheduler.acquire(_request(demand=_vector(memory_bytes=9)))

    blocked = asyncio.create_task(
        scheduler.acquire(_request(demand=_vector(execution=1, memory_bytes=10)))
    )
    await _wait_queued(scheduler, 1)
    assert not blocked.done()

    other = await scheduler.acquire(
        _request(root_id=ROOT_B, owner_id=OTHER_OWNER, demand=_vector(execution=1, memory_bytes=1))
    )
    assert (await scheduler.snapshot()).queued == 1

    await other.release()
    await holder.release()
    blocked_lease = await blocked
    assert blocked_lease.demand == _vector(execution=1, memory_bytes=10)
    await blocked_lease.release()
    assert (await scheduler.snapshot()).reserved.is_zero()


async def test_nested_parent_release_child_then_parent_re_admission_at_capacity_one() -> None:
    scheduler = AdmissionScheduler(_vector(execution=1))
    parent_id = uuid4()
    parent = await scheduler.acquire(_request(task_id=parent_id))

    child = asyncio.create_task(scheduler.acquire(_request(root_id=ROOT_B, owner_id=OTHER_OWNER)))
    await _wait_queued(scheduler, 1)
    assert not child.done()

    await parent.release()  # suspended parent releases the only execution slot
    child_lease = await child
    assert (await scheduler.snapshot()).queued == 0

    parent_again = asyncio.create_task(scheduler.acquire(_request(task_id=parent_id)))
    await _wait_queued(scheduler, 1)
    assert not parent_again.done()

    await child_lease.release()
    re_admitted = await parent_again
    assert re_admitted.task_id == parent_id
    await re_admitted.release()
    snapshot = await scheduler.snapshot()
    assert snapshot.reserved.is_zero()
    assert snapshot.active_leases == 0
    assert snapshot.grants_total == 3


async def test_cancelling_a_queued_task_removes_it_and_wakes_the_next_one() -> None:
    scheduler = AdmissionScheduler(_vector(execution=1))
    holder = await scheduler.acquire(_request())

    first = asyncio.create_task(scheduler.acquire(_request()))
    await _wait_queued(scheduler, 1)
    second = asyncio.create_task(scheduler.acquire(_request(root_id=ROOT_B)))
    await _wait_queued(scheduler, 2)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert (await scheduler.snapshot()).queued == 1

    await holder.release()
    lease = await second
    await lease.release()
    snapshot = await scheduler.snapshot()
    assert snapshot.reserved.is_zero()
    assert snapshot.queued == 0


async def test_cancellation_racing_a_grant_releases_the_reservation() -> None:
    scheduler = AdmissionScheduler(_vector(execution=1))
    holder = await scheduler.acquire(_request())
    waiting = asyncio.create_task(scheduler.acquire(_request()))
    await _wait_queued(scheduler, 1)

    # Release grants the waiter and schedules its resumption; cancel before it runs.
    await holder.release()
    assert not waiting.done()
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    snapshot = await scheduler.snapshot()
    assert snapshot.grants_total == 2  # the racing grant did happen
    assert snapshot.reserved.is_zero()
    assert snapshot.active_leases == 0
    assert snapshot.queued == 0

    replacement = await scheduler.acquire(_request())
    await replacement.release()
    assert (await scheduler.snapshot()).reserved.is_zero()


async def test_expired_deadline_leaves_no_reservation_and_wakes_eligible_waiters() -> None:
    clock = FakeClock()
    scheduler = AdmissionScheduler(_vector(execution=1), clock=clock)
    holder = await scheduler.acquire(_request())

    expiring_id = uuid4()
    expiring = asyncio.create_task(
        scheduler.acquire(_request(task_id=expiring_id, deadline=clock.now + 5))
    )
    survivor_id = uuid4()
    survivor = asyncio.create_task(
        scheduler.acquire(_request(task_id=survivor_id, root_id=ROOT_B, deadline=clock.now + 500))
    )
    await _wait_queued(scheduler, 2)

    clock.advance(6)
    expired = await scheduler.expire_deadlines()
    assert expired == (expiring_id,)
    with pytest.raises(AdmissionDeadlineExceededError):
        await expiring

    snapshot = await scheduler.snapshot()
    assert snapshot.queued == 1
    assert snapshot.reserved == holder.demand
    assert snapshot.expired_total == 1

    await holder.release()
    lease = await survivor
    await lease.release()
    snapshot = await scheduler.snapshot()
    assert snapshot.reserved.is_zero()
    assert snapshot.queued == 0


async def test_already_expired_deadline_is_rejected_before_queueing() -> None:
    clock = FakeClock()
    scheduler = AdmissionScheduler(_vector(execution=1), clock=clock)
    with pytest.raises(AdmissionDeadlineExceededError):
        await scheduler.acquire(_request(deadline=clock.now))
    snapshot = await scheduler.snapshot()
    assert snapshot.queued == 0
    assert snapshot.reserved.is_zero()


async def test_stale_generation_and_double_release() -> None:
    scheduler = AdmissionScheduler(_vector(execution=1))
    lease = await scheduler.acquire(_request())

    stale = replace(lease, generation=lease.generation - 1)
    with pytest.raises(StaleLeaseError):
        await stale.release()
    assert (await scheduler.snapshot()).reserved == lease.demand

    unknown = replace(lease, lease_id=uuid4())
    with pytest.raises(InvalidLeaseError):
        await unknown.release()

    assert await lease.release() is True
    assert await lease.release() is False
    assert (await scheduler.snapshot()).reserved.is_zero()


async def test_lease_context_manager_releases_exactly_once() -> None:
    scheduler = AdmissionScheduler(_vector(execution=1, worker_slots=1))
    request = _request(demand=_vector(execution=1, worker_slots=1))
    async with await scheduler.acquire(request) as lease:
        assert lease.released is False
        assert (await scheduler.snapshot()).reserved == request.demand
    snapshot = await scheduler.snapshot()
    assert lease.released is True
    assert snapshot.reserved.is_zero()
    assert snapshot.releases_total == 1


async def test_capacity_update_never_reclaims_existing_leases() -> None:
    scheduler = AdmissionScheduler(_vector(execution=2))
    lease = await scheduler.acquire(_request())
    await scheduler.set_capacity(_vector(execution=0))

    snapshot = await scheduler.snapshot()
    assert snapshot.capacity == _vector(execution=0)
    assert snapshot.reserved == _vector(execution=1)
    assert snapshot.available.is_zero()
    assert snapshot.active_leases == 1
    assert lease.released is False

    with pytest.raises(DemandNotSatisfiableError):
        await scheduler.acquire(_request())

    await lease.release()
    assert (await scheduler.snapshot()).reserved.is_zero()


async def test_split_never_exposes_transient_capacity_and_keeps_memory_accounted() -> None:
    scheduler = AdmissionScheduler(_vector(execution=1, memory_bytes=12))
    lease = await scheduler.acquire(_request(demand=_vector(execution=1, memory_bytes=10)))

    small = asyncio.create_task(
        scheduler.acquire(
            _request(
                root_id=ROOT_B,
                owner_id=OTHER_OWNER,
                demand=_vector(execution=1, memory_bytes=1),
            )
        )
    )
    await _wait_queued(scheduler, 1)
    full = asyncio.create_task(
        scheduler.acquire(
            _request(
                root_id=uuid4(),
                owner_id=OTHER_OWNER,
                demand=_vector(execution=1, memory_bytes=10),
            )
        )
    )
    await _wait_queued(scheduler, 2)

    active, retained = await scheduler.split(
        lease.lease_id,
        lease.generation,
        retained_task_id=uuid4(),
        retained=_vector(memory_bytes=10),
    )

    # The split itself frees nothing: the retained vector stays reserved, so no
    # waiter may observe transient capacity or be granted during the operation.
    snapshot = await scheduler.snapshot()
    assert snapshot.reserved == _vector(execution=1, memory_bytes=10)
    assert snapshot.queued == 2
    assert snapshot.active_leases == 2
    assert snapshot.grants_total == 3  # original grant plus the two fresh segments
    assert not small.done()
    assert not full.done()
    assert active.demand == _vector(execution=1)
    assert retained.demand == _vector(memory_bytes=10)

    # Releasing the active segment frees only the execution slot: a task that
    # needs the memory still cannot run, while a small one can.
    assert await active.release() is True
    small_lease = await small
    assert (await scheduler.snapshot()).queued == 1
    assert not full.done()

    await small_lease.release()
    assert not full.done()  # retained memory still blocks the full vector

    assert await retained.release() is True
    full_lease = await full
    await full_lease.release()

    final = await scheduler.snapshot()
    assert final.reserved.is_zero()
    assert final.queued == 0
    assert final.active_leases == 0


async def test_split_preserves_identity_owner_root_and_acquisition_time() -> None:
    scheduler = AdmissionScheduler(_vector(execution=1, memory_bytes=16, worker_slots=1))
    original = await scheduler.acquire(
        _request(demand=_vector(execution=1, memory_bytes=16, worker_slots=1))
    )
    retained_id = uuid4()

    active, retained = await scheduler.split(
        original.lease_id,
        original.generation,
        retained_task_id=retained_id,
        retained=_vector(memory_bytes=6, worker_slots=1),
    )

    assert active.task_id == original.task_id
    assert retained.task_id == retained_id
    assert active.demand == _vector(execution=1, memory_bytes=10)
    assert retained.demand == _vector(memory_bytes=6, worker_slots=1)
    assert active.demand.plus(retained.demand) == original.demand
    for segment in (active, retained):
        assert segment.lease_id != original.lease_id
        assert segment.root_id == original.root_id
        assert segment.owner_id == original.owner_id
        assert segment.acquired_at == original.acquired_at
        assert segment.generation > original.generation
    assert active.generation != retained.generation
    assert original.released is True
    assert (await scheduler.snapshot()).reserved == original.demand

    await active.release()
    await retained.release()
    assert (await scheduler.snapshot()).reserved.is_zero()


async def test_split_rejects_invalid_requests_without_touching_the_ledger() -> None:
    scheduler = AdmissionScheduler(_vector(execution=1, memory_bytes=10))
    lease = await scheduler.acquire(_request(demand=_vector(execution=1, memory_bytes=10)))
    retained_id = uuid4()
    before = await scheduler.snapshot()

    with pytest.raises(StaleLeaseError):
        await scheduler.split(
            lease.lease_id,
            lease.generation - 1,
            retained_task_id=retained_id,
            retained=_vector(memory_bytes=1),
        )
    with pytest.raises(InvalidLeaseError):
        await scheduler.split(
            uuid4(),
            lease.generation,
            retained_task_id=retained_id,
            retained=_vector(memory_bytes=1),
        )
    with pytest.raises(ValueError, match="at least one resource"):
        await scheduler.split(
            lease.lease_id,
            lease.generation,
            retained_task_id=retained_id,
            retained=ResourceVector(),
        )
    with pytest.raises(ValueError, match="strict subset"):
        await scheduler.split(
            lease.lease_id,
            lease.generation,
            retained_task_id=retained_id,
            retained=_vector(execution=1, memory_bytes=10),
        )
    with pytest.raises(ValueError, match="subset"):
        await scheduler.split(
            lease.lease_id,
            lease.generation,
            retained_task_id=retained_id,
            retained=_vector(memory_bytes=11),
        )
    with pytest.raises(DuplicateAdmissionError):
        await scheduler.split(
            lease.lease_id,
            lease.generation,
            retained_task_id=lease.task_id,
            retained=_vector(memory_bytes=1),
        )

    after = await scheduler.snapshot()
    assert after.reserved == before.reserved
    assert after.active_leases == before.active_leases == 1
    assert after.grants_total == before.grants_total
    assert after.releases_total == before.releases_total
    assert after.queued == 0
    assert lease.released is False

    await lease.release()
    assert (await scheduler.snapshot()).reserved.is_zero()


async def test_split_rejects_a_retained_task_id_that_is_already_queued() -> None:
    scheduler = AdmissionScheduler(_vector(execution=1, memory_bytes=1))
    lease = await scheduler.acquire(_request(demand=_vector(execution=1, memory_bytes=1)))

    queued_id = uuid4()
    queued = asyncio.create_task(
        scheduler.acquire(
            _request(
                task_id=queued_id,
                root_id=ROOT_B,
                owner_id=OTHER_OWNER,
                demand=_vector(execution=1, memory_bytes=1),
            )
        )
    )
    await _wait_queued(scheduler, 1)

    with pytest.raises(DuplicateAdmissionError) as caught:
        await scheduler.split(
            lease.lease_id,
            lease.generation,
            retained_task_id=queued_id,
            retained=_vector(memory_bytes=1),
        )
    assert caught.value.task_id == queued_id
    assert (await scheduler.snapshot()).reserved == lease.demand

    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued
    await lease.release()
    assert (await scheduler.snapshot()).reserved.is_zero()


async def test_split_retires_original_and_both_segments_release_idempotently() -> None:
    scheduler = AdmissionScheduler(_vector(execution=1, memory_bytes=8))
    lease = await scheduler.acquire(_request(demand=_vector(execution=1, memory_bytes=8)))
    active, retained = await scheduler.split(
        lease.lease_id,
        lease.generation,
        retained_task_id=uuid4(),
        retained=_vector(memory_bytes=8),
    )

    # The original lease is retired by the split: its own release is a no-op.
    assert await lease.release() is False
    with pytest.raises(InvalidLeaseError):
        await scheduler.split(
            lease.lease_id,
            lease.generation,
            retained_task_id=uuid4(),
            retained=_vector(memory_bytes=1),
        )

    stale = replace(active, generation=active.generation - 1)
    with pytest.raises(StaleLeaseError):
        await stale.release()

    assert await active.release() is True
    assert await active.release() is False
    assert await retained.release() is True
    assert await retained.release() is False
    snapshot = await scheduler.snapshot()
    assert snapshot.reserved.is_zero()
    assert snapshot.active_leases == 0
