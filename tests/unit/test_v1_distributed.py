"""Unit tests for YANTRA v1 F20 distributed task coordination core."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from yantra.distributed import (
    CLAIM_SCOPE,
    EFFECT_SCOPE,
    HEARTBEAT_SCOPE,
    SETTLE_SCOPE,
    CapabilityManifest,
    Coordinator,
    CredentialExpiredError,
    CredentialRef,
    CredentialRevokedError,
    CredentialScopeError,
    DuplicateClaimError,
    DuplicateEffectError,
    EnrollmentError,
    EnrollmentRequest,
    IncompatibleWorkerError,
    InFlightEffectUnknownError,
    InMemoryLeaseStore,
    LeaseExpiredError,
    QueueSaturatedError,
    ReassignmentBlockedError,
    ReconcileResolution,
    StaleFenceError,
    TaskCancelledError,
    TaskDefinition,
    TaskEnvelope,
    TaskStatus,
    WorkerIdentity,
    WorkerLimits,
    WorkerRevokedError,
)
from yantra.runtime.admission import ResourceVector


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


TEST_OWNER = uuid4()


def all_scopes() -> frozenset[str]:
    return frozenset({CLAIM_SCOPE, HEARTBEAT_SCOPE, EFFECT_SCOPE, SETTLE_SCOPE})


def make_coordinator(clock: FakeClock, **kwargs: object) -> Coordinator:
    return Coordinator(InMemoryLeaseStore(), clock=clock, **kwargs)  # type: ignore[arg-type]


async def enroll(
    coordinator: Coordinator,
    *,
    worker_id: UUID | None = None,
    capabilities: frozenset[str] = frozenset({"cpu"}),
    tools: frozenset[str] | None = None,
    capacity: ResourceVector | None = None,
    scopes: frozenset[str] | None = None,
    max_concurrent_tasks: int = 1,
    worker_tools: frozenset[str] | None = None,
):
    owner_id = TEST_OWNER
    wid = worker_id or uuid4()
    manifest = CapabilityManifest(
        capabilities=capabilities,
        tools=worker_tools if worker_tools is not None else tools or frozenset({"search"}),
        verified=True,
    )
    request = EnrollmentRequest(
        identity=WorkerIdentity(
            worker_id=wid,
            owner_id=owner_id,
            name=f"worker-{wid.hex[:8]}",
        ),
        manifest=manifest,
        limits=WorkerLimits(
            capacity=capacity or ResourceVector(worker_slots=4, cpu_millicores=4000),
            max_concurrent_tasks=max_concurrent_tasks,
        ),
        credential=CredentialRef(
            uri=f"vault://workers/{wid}/credential",
            scopes=scopes if scopes is not None else all_scopes(),
        ),
        approved_by_owner=True,
    )
    return await coordinator.enroll(request)


def make_definition(
    clock: FakeClock,
    *,
    task_id: UUID | None = None,
    reservation: ResourceVector | None = None,
    capabilities: frozenset[str] = frozenset({"cpu"}),
    tools: frozenset[str] = frozenset(),
    deadline_in: float = 120.0,
) -> TaskDefinition:
    return TaskDefinition(
        owner_id=TEST_OWNER,
        run_id=uuid4(),
        task_id=task_id or uuid4(),
        definition_digest="sha256:" + "0" * 64,
        allowed_tools=tools,
        resource_reservation=reservation or ResourceVector(worker_slots=1, cpu_millicores=500),
        deadline=clock.now + deadline_in,
        policy_epoch=3,
        required_capabilities=capabilities,
    )


async def test_stale_worker_cannot_settle_or_authorize_after_reassignment() -> None:
    clock = FakeClock()
    coordinator = make_coordinator(clock, default_lease_ttl=10.0)
    w1 = await enroll(coordinator)
    w2 = await enroll(coordinator)
    task = make_definition(clock)
    await coordinator.register_task(task)

    lease1 = await coordinator.claim_task(
        task.task_id, worker_id=w1.worker_id, credential_id=w1.credential_id
    )
    assert lease1.fence == 1
    clock.advance(11.0)
    await coordinator.expire_leases()

    lease2 = await coordinator.claim_task(
        task.task_id, worker_id=w2.worker_id, credential_id=w2.credential_id
    )
    assert lease2.fence == 2

    with pytest.raises(StaleFenceError):
        await lease1.authorize_effect()
    with pytest.raises(StaleFenceError):
        await lease1.settle("result-old")
    with pytest.raises(StaleFenceError):
        await lease1.heartbeat()

    receipt = await lease2.settle("result-new")
    assert receipt.fence == 2
    record = await coordinator.get_task(task.task_id)
    assert record is not None
    assert record.status is TaskStatus.COMPLETED
    assert record.result_digest == "result-new"


async def test_split_lease_concurrent_claims_have_one_winner() -> None:
    clock = FakeClock()
    coordinator = make_coordinator(clock)
    w1 = await enroll(coordinator)
    w2 = await enroll(coordinator)
    task = make_definition(clock)
    await coordinator.register_task(task)

    results = await asyncio.gather(
        coordinator.claim_task(
            task.task_id, worker_id=w1.worker_id, credential_id=w1.credential_id
        ),
        coordinator.claim_task(
            task.task_id, worker_id=w2.worker_id, credential_id=w2.credential_id
        ),
        return_exceptions=True,
    )
    winners = [r for r in results if not isinstance(r, Exception)]
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(winners) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], DuplicateClaimError)


async def test_duplicate_claim_is_rejected() -> None:
    clock = FakeClock()
    coordinator = make_coordinator(clock)
    w1 = await enroll(coordinator)
    w2 = await enroll(coordinator)
    task = make_definition(clock)
    await coordinator.register_task(task)

    first = await coordinator.claim_task(
        task.task_id, worker_id=w1.worker_id, credential_id=w1.credential_id
    )
    assert first.fence == 1
    with pytest.raises(DuplicateClaimError):
        await coordinator.claim_task(
            task.task_id, worker_id=w2.worker_id, credential_id=w2.credential_id
        )


async def test_network_partition_missed_heartbeats_expires_lease() -> None:
    clock = FakeClock()
    coordinator = make_coordinator(clock, default_lease_ttl=10.0)
    worker = await enroll(coordinator)
    task = make_definition(clock)
    await coordinator.register_task(task)
    lease = await coordinator.claim_task(
        task.task_id, worker_id=worker.worker_id, credential_id=worker.credential_id
    )

    clock.advance(4.0)
    renewed = await lease.heartbeat()
    assert renewed.expires_at == pytest.approx(clock.now + 10.0)

    clock.advance(10.5)
    result = await coordinator.cleanup()
    assert any(view.lease_id == lease.lease_id for view in result.expired_leases)
    with pytest.raises(LeaseExpiredError):
        await lease.heartbeat()
    record = await coordinator.get_task(task.task_id)
    assert record is not None
    assert record.status is TaskStatus.PENDING


async def test_in_flight_effect_becomes_unknown_and_blocks_reassignment_until_reconciled() -> None:
    clock = FakeClock()
    coordinator = make_coordinator(clock, default_lease_ttl=10.0)
    w1 = await enroll(coordinator)
    w2 = await enroll(coordinator)
    task = make_definition(clock)
    await coordinator.register_task(task)
    lease1 = await coordinator.claim_task(
        task.task_id, worker_id=w1.worker_id, credential_id=w1.credential_id
    )
    effect = await lease1.authorize_effect()
    assert effect.fence == 1

    clock.advance(11.0)
    result = await coordinator.cleanup()
    assert any(e.effect_id == effect.effect_id for e in result.unknown_effects)
    record = await coordinator.get_task(task.task_id)
    assert record is not None
    assert record.status is TaskStatus.RECONCILIATION_REQUIRED
    effects = await coordinator.task_effects(task.task_id)
    assert effects[0].state.value == "outcome_unknown"

    with pytest.raises(ReassignmentBlockedError) as excinfo:
        await coordinator.claim_task(
            task.task_id, worker_id=w2.worker_id, credential_id=w2.credential_id
        )
    assert excinfo.value.effect_ids == (effect.effect_id,)

    # A late outcome report from the stale worker cannot commit.
    with pytest.raises((StaleFenceError, LeaseExpiredError)):
        await lease1.record_effect_outcome(effect.effect_id, outcome="succeeded")

    reconciled = await coordinator.reconcile_effect(
        task.task_id, effect.effect_id, resolution=ReconcileResolution.SUCCEEDED
    )
    assert reconciled.task is not None
    assert reconciled.task.status is TaskStatus.PENDING

    lease2 = await coordinator.claim_task(
        task.task_id, worker_id=w2.worker_id, credential_id=w2.credential_id
    )
    assert lease2.fence == 2
    assert lease2.envelope.fence == 2


async def test_settle_with_in_flight_effect_raises_unknown_and_blocks() -> None:
    clock = FakeClock()
    coordinator = make_coordinator(clock)
    worker = await enroll(coordinator)
    task = make_definition(clock)
    await coordinator.register_task(task)
    lease = await coordinator.claim_task(
        task.task_id, worker_id=worker.worker_id, credential_id=worker.credential_id
    )
    effect = await lease.authorize_effect()

    with pytest.raises(InFlightEffectUnknownError) as excinfo:
        await lease.settle("digest")
    assert excinfo.value.effect_ids == (effect.effect_id,)
    record = await coordinator.get_task(task.task_id)
    assert record is not None
    assert record.status is TaskStatus.RECONCILIATION_REQUIRED


async def test_fences_strictly_increase_across_claims_and_reassignment() -> None:
    clock = FakeClock()
    coordinator = make_coordinator(clock, default_lease_ttl=5.0)
    w1 = await enroll(coordinator)
    w2 = await enroll(coordinator)
    task = make_definition(clock)
    await coordinator.register_task(task)

    fences: list[int] = []
    lease = await coordinator.claim_task(
        task.task_id, worker_id=w1.worker_id, credential_id=w1.credential_id
    )
    fences.append(lease.fence)
    assert lease.envelope.fence == lease.fence == 1
    clock.advance(6.0)
    await coordinator.expire_leases()
    lease = await coordinator.claim_task(
        task.task_id, worker_id=w2.worker_id, credential_id=w2.credential_id
    )
    fences.append(lease.fence)
    clock.advance(6.0)
    await coordinator.expire_leases()
    lease = await coordinator.claim_task(
        task.task_id, worker_id=w1.worker_id, credential_id=w1.credential_id
    )
    fences.append(lease.fence)
    assert fences == sorted(fences)
    assert len(set(fences)) == 3
    assert fences == [1, 2, 3]


def test_task_envelope_has_no_credential_fields() -> None:
    fields = set(TaskEnvelope.model_fields)
    forbidden = {"credential", "credentials", "secret", "secrets", "token", "password"}
    assert fields.isdisjoint(forbidden)
    assert "fence" in fields
    definition = TaskDefinition(
        owner_id=uuid4(),
        run_id=uuid4(),
        task_id=uuid4(),
        definition_digest="sha256:" + "1" * 64,
        allowed_tools=frozenset({"search"}),
        resource_reservation=ResourceVector(worker_slots=1),
        deadline=1000.0,
        policy_epoch=1,
    )
    envelope = TaskEnvelope.from_definition(definition, fence=7)
    assert envelope.fence == 7
    with pytest.raises(ValidationError):
        TaskEnvelope.model_validate({**envelope.model_dump(), "credentials": {"token": "raw"}})
    assert "credential" not in TaskEnvelope.model_json_schema()["properties"]


async def test_incompatible_workers_are_not_assigned() -> None:
    clock = FakeClock()
    coordinator = make_coordinator(clock)
    weak = await enroll(coordinator, capabilities=frozenset({"cpu"}))
    gpu_worker = await enroll(
        coordinator,
        capabilities=frozenset({"cpu", "gpu"}),
        worker_tools=frozenset({"search", "write"}),
    )
    task = make_definition(
        clock,
        capabilities=frozenset({"gpu"}),
        tools=frozenset({"write"}),
        reservation=ResourceVector(worker_slots=1, cpu_millicores=500),
    )
    await coordinator.register_task(task)

    with pytest.raises(IncompatibleWorkerError):
        await coordinator.claim_task(
            task.task_id, worker_id=weak.worker_id, credential_id=weak.credential_id
        )
    assert (
        await coordinator.claim_next(worker_id=weak.worker_id, credential_id=weak.credential_id)
        is None
    )
    assert await coordinator.queued_count() == 1

    lease = await coordinator.claim_next(
        worker_id=gpu_worker.worker_id, credential_id=gpu_worker.credential_id
    )
    assert lease is not None
    assert lease.task_id == task.task_id

    # Resource limits: a reservation larger than the worker capacity is refused.
    big_task = make_definition(
        clock,
        capabilities=frozenset({"cpu"}),
        tools=frozenset({"write"}),
        reservation=ResourceVector(worker_slots=1, cpu_millicores=5000),
    )
    await coordinator.register_task(big_task)
    with pytest.raises(IncompatibleWorkerError) as excinfo:
        await coordinator.claim_task(
            big_task.task_id,
            worker_id=gpu_worker.worker_id,
            credential_id=gpu_worker.credential_id,
        )
    assert "insufficient_resources" in excinfo.value.reasons


async def test_revoked_and_rotated_workers_cannot_claim() -> None:
    clock = FakeClock()
    coordinator = make_coordinator(clock)
    worker = await enroll(coordinator)
    task = make_definition(clock)
    await coordinator.register_task(task)

    rotated = await coordinator.rotate_credential(
        worker.worker_id,
        new_credential=CredentialRef(
            uri=f"vault://workers/{worker.worker_id}/credential-2",
            scopes=all_scopes(),
        ),
    )
    assert rotated.generation == 2
    with pytest.raises(CredentialRevokedError):
        await coordinator.claim_task(
            task.task_id,
            worker_id=worker.worker_id,
            credential_id=worker.credential_id,
        )
    lease = await coordinator.claim_task(
        task.task_id,
        worker_id=worker.worker_id,
        credential_id=rotated.credential_id,
    )
    assert lease.fence == 1
    await lease.settle("done")

    task2 = make_definition(clock)
    await coordinator.register_task(task2)
    await coordinator.revoke_worker(worker.worker_id)
    with pytest.raises(WorkerRevokedError):
        await coordinator.claim_task(
            task2.task_id,
            worker_id=worker.worker_id,
            credential_id=rotated.credential_id,
        )
    with pytest.raises(WorkerRevokedError):
        await coordinator.claim_next(
            worker_id=worker.worker_id, credential_id=rotated.credential_id
        )


async def test_enrollment_requires_owner_approval_verified_manifest_and_reference() -> None:
    clock = FakeClock()
    coordinator = make_coordinator(clock)
    identity = WorkerIdentity(worker_id=uuid4(), owner_id=uuid4(), name="w")
    manifest = CapabilityManifest(capabilities=frozenset({"cpu"}), verified=True)
    limits = WorkerLimits(capacity=ResourceVector(worker_slots=1), max_concurrent_tasks=1)
    credential = CredentialRef(uri="vault://workers/w/credential", scopes=frozenset({CLAIM_SCOPE}))
    with pytest.raises(EnrollmentError):
        await coordinator.enroll(
            EnrollmentRequest(
                identity=identity,
                manifest=manifest,
                limits=limits,
                credential=credential,
                approved_by_owner=False,
            )
        )
    with pytest.raises(EnrollmentError):
        await coordinator.enroll(
            EnrollmentRequest(
                identity=identity,
                manifest=CapabilityManifest(capabilities=frozenset({"cpu"}), verified=False),
                limits=limits,
                credential=credential,
                approved_by_owner=True,
            )
        )
    with pytest.raises(ValidationError):
        CredentialRef(uri="sk-raw-secret-value", scopes=frozenset({CLAIM_SCOPE}))
    with pytest.raises(ValidationError):
        CredentialRef(uri="vault://workers/w/credential", scopes=frozenset({"*"}))

    enrollment = await coordinator.enroll(
        EnrollmentRequest(
            identity=identity,
            manifest=manifest,
            limits=limits,
            credential=credential,
            approved_by_owner=True,
        )
    )
    assert enrollment.generation == 1


async def test_credential_scope_and_expiry_are_enforced() -> None:
    clock = FakeClock()
    coordinator = make_coordinator(clock)
    narrow = await enroll(coordinator, scopes=frozenset({CLAIM_SCOPE, HEARTBEAT_SCOPE}))
    task = make_definition(clock)
    await coordinator.register_task(task)
    lease = await coordinator.claim_task(
        task.task_id, worker_id=narrow.worker_id, credential_id=narrow.credential_id
    )
    with pytest.raises(CredentialScopeError):
        await lease.authorize_effect()
    with pytest.raises(CredentialScopeError):
        await lease.settle("digest")

    expiring = await enroll(
        coordinator,
    )
    # Rotation with a short-lived reference makes expiry observable separately.
    rotated = await coordinator.rotate_credential(
        expiring.worker_id,
        new_credential=CredentialRef(
            uri=f"vault://workers/{expiring.worker_id}/short",
            scopes=all_scopes(),
            expires_at=clock.now + 20.0,
        ),
    )
    task2 = make_definition(clock)
    await coordinator.register_task(task2)
    clock.advance(25.0)
    with pytest.raises(CredentialExpiredError):
        await coordinator.claim_task(
            task2.task_id,
            worker_id=expiring.worker_id,
            credential_id=rotated.credential_id,
        )


async def test_cancellation_propagates_to_worker_and_stops_effects() -> None:
    clock = FakeClock()
    coordinator = make_coordinator(clock)
    worker = await enroll(coordinator)
    task = make_definition(clock)
    await coordinator.register_task(task)
    lease = await coordinator.claim_task(
        task.task_id, worker_id=worker.worker_id, credential_id=worker.credential_id
    )

    waiter = asyncio.create_task(lease.wait_for_cancellation())
    await asyncio.sleep(0)
    assert not waiter.done()
    cancelled = await coordinator.cancel_task(task.task_id)
    assert cancelled.status is TaskStatus.CANCELLED
    await asyncio.wait_for(waiter, timeout=1.0)
    assert lease.cancelled

    with pytest.raises(TaskCancelledError):
        await lease.authorize_effect()
    with pytest.raises(TaskCancelledError):
        await lease.settle("late")


async def test_bounded_queue_applies_backpressure() -> None:
    clock = FakeClock()
    coordinator = make_coordinator(clock, queue_limit=1)
    worker = await enroll(coordinator)
    first = make_definition(clock)
    second = make_definition(clock)
    await coordinator.register_task(first)
    with pytest.raises(QueueSaturatedError) as excinfo:
        await coordinator.register_task(second)
    assert excinfo.value.limit == 1
    lease = await coordinator.claim_task(
        first.task_id, worker_id=worker.worker_id, credential_id=worker.credential_id
    )
    assert lease.fence == 1
    await coordinator.register_task(second)


async def test_cleanup_and_settle_release_allocations() -> None:
    clock = FakeClock()
    coordinator = make_coordinator(clock, default_lease_ttl=5.0)
    worker = await enroll(coordinator)
    reservation = ResourceVector(worker_slots=1, cpu_millicores=500)
    task = make_definition(clock, reservation=reservation)
    await coordinator.register_task(task)
    lease = await coordinator.claim_task(
        task.task_id, worker_id=worker.worker_id, credential_id=worker.credential_id
    )
    assert await coordinator.reserved_for(worker.worker_id) == reservation

    # Settle reports unused allocation released.
    effect = await lease.authorize_effect()
    await lease.record_effect_outcome(effect.effect_id, outcome="succeeded")
    receipt = await lease.settle(
        "digest",
        consumed=ResourceVector(worker_slots=1, cpu_millicores=200),
    )
    assert receipt.released == ResourceVector(cpu_millicores=300)
    assert receipt.reservation == reservation
    assert (await coordinator.reserved_for(worker.worker_id)).is_zero()

    # Expiry cleanup also releases the allocation.
    task2 = make_definition(clock, reservation=reservation)
    await coordinator.register_task(task2)
    lease2 = await coordinator.claim_task(
        task2.task_id, worker_id=worker.worker_id, credential_id=worker.credential_id
    )
    assert await coordinator.reserved_for(worker.worker_id) == reservation
    clock.advance(6.0)
    expired = await coordinator.cleanup()
    assert any(v.lease_id == lease2.lease_id for v in expired.expired_leases)
    assert (await coordinator.reserved_for(worker.worker_id)).is_zero()


async def test_duplicate_effect_authorization_is_rejected() -> None:
    clock = FakeClock()
    coordinator = make_coordinator(clock)
    worker = await enroll(coordinator)
    task = make_definition(clock)
    await coordinator.register_task(task)
    lease = await coordinator.claim_task(
        task.task_id, worker_id=worker.worker_id, credential_id=worker.credential_id
    )
    effect_id = uuid4()
    await lease.authorize_effect(effect_id)
    with pytest.raises(DuplicateEffectError):
        await lease.authorize_effect(effect_id)
