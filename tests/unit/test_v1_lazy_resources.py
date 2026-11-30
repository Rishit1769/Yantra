"""Lifecycle tests for the keyed lazy resource pool (single flight, leases, shutdown)."""

from __future__ import annotations

import asyncio
import math

import pytest

from yantra.runtime.resources import (
    ResourceCapacityError,
    ResourceClosedError,
    ResourceInitializationError,
    ResourceKey,
    ResourcePool,
    ResourceShutdownError,
    ResourceState,
    ShutdownReport,
)

KEY_A = ResourceKey(
    account_ref="account-a",
    trust_domain="local",
    transport="stdio",
    config_version="cfg-1",
)
KEY_B = ResourceKey(
    account_ref="account-b",
    trust_domain="local",
    transport="stdio",
    config_version="cfg-1",
)


class FakeClock:
    """Deterministic monotonic clock for idle and cooldown checks."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class CapacityGate:
    """Instrumented initialization-capacity context manager."""

    def __init__(self) -> None:
        self.entered = 0
        self.exited = 0
        self.active = 0
        self.peak = 0
        self._lock = asyncio.Lock()

    def __call__(self) -> CapacityGate:
        return self

    async def __aenter__(self) -> None:
        async with self._lock:
            self.active += 1
            self.entered += 1
            self.peak = max(self.peak, self.active)

    async def __aexit__(self, *_: object) -> None:
        async with self._lock:
            self.active -= 1
            self.exited += 1


class Recorder:
    def __init__(self) -> None:
        self.closed: list[str] = []

    async def close(self, value: str) -> None:
        self.closed.append(value)


async def test_same_key_acquisitions_share_one_initialization() -> None:
    gate = CapacityGate()
    recorder = Recorder()
    started = asyncio.Event()
    unblock = asyncio.Event()
    created: list[ResourceKey] = []

    async def factory(key: ResourceKey) -> str:
        created.append(key)
        started.set()
        await unblock.wait()
        return f"client:{key.account_ref}"

    pool: ResourcePool[str] = ResourcePool(factory=factory, close=recorder.close, capacity=gate)

    first = asyncio.create_task(pool.acquire(KEY_A))
    await started.wait()
    second = asyncio.create_task(pool.acquire(KEY_A))
    await asyncio.sleep(0)
    assert pool.snapshot()[KEY_A] is ResourceState.INITIALIZING
    unblock.set()

    lease_one, lease_two = await asyncio.gather(first, second)
    assert lease_one.value == lease_two.value == "client:account-a"
    assert lease_one.generation == lease_two.generation
    assert created == [KEY_A]
    assert gate.entered == 1 and gate.exited == 1 and gate.peak == 1

    await lease_one.release()
    await lease_two.release()
    report = await pool.shutdown()
    assert report.closed == (KEY_A,)
    assert report.unresolved == ()


async def test_different_keys_initialize_independently() -> None:
    gate = CapacityGate()
    recorder = Recorder()
    created: list[ResourceKey] = []

    async def factory(key: ResourceKey) -> str:
        created.append(key)
        await asyncio.sleep(0)
        return f"client:{key.account_ref}"

    pool: ResourcePool[str] = ResourcePool(factory=factory, close=recorder.close, capacity=gate)
    lease_a, lease_b = await asyncio.gather(pool.acquire(KEY_A), pool.acquire(KEY_B))

    assert lease_a.value == "client:account-a"
    assert lease_b.value == "client:account-b"
    assert set(created) == {KEY_A, KEY_B}
    assert gate.entered == 2 and gate.exited == 2

    await lease_a.release()
    await lease_b.release()
    await pool.shutdown()


async def test_cancelled_waiter_leaves_shared_initialization_and_peer_lease_safe() -> None:
    gate = CapacityGate()
    recorder = Recorder()
    started = asyncio.Event()
    unblock = asyncio.Event()
    cancelled_factory = False

    async def factory(key: ResourceKey) -> str:
        nonlocal cancelled_factory
        started.set()
        try:
            await unblock.wait()
        except asyncio.CancelledError:
            cancelled_factory = True
            raise
        return "shared-client"

    pool: ResourcePool[str] = ResourcePool(factory=factory, close=recorder.close, capacity=gate)

    doomed = asyncio.create_task(pool.acquire(KEY_A))
    await started.wait()
    survivor = asyncio.create_task(pool.acquire(KEY_A))
    await asyncio.sleep(0)

    doomed.cancel()
    with pytest.raises(asyncio.CancelledError):
        await doomed

    unblock.set()
    lease = await survivor
    assert lease.value == "shared-client"
    assert cancelled_factory is False
    assert gate.entered == 1 and gate.exited == 1

    await lease.release()
    report = await pool.shutdown()
    assert report.closed == (KEY_A,)


async def test_failed_initialization_propagates_releases_capacity_and_retries() -> None:
    clock = FakeClock()
    gate = CapacityGate()
    recorder = Recorder()
    attempts = 0

    async def factory(key: ResourceKey) -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("boom")
        return "recovered-client"

    pool: ResourcePool[str] = ResourcePool(
        factory=factory,
        close=recorder.close,
        capacity=gate,
        retry_cooldown=5.0,
        clock=clock,
    )

    first = asyncio.create_task(pool.acquire(KEY_A))
    second = asyncio.create_task(pool.acquire(KEY_A))
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert all(isinstance(item, ResourceInitializationError) for item in results)
    failures = [item for item in results if isinstance(item, ResourceInitializationError)]
    assert all(item.key == KEY_A for item in failures)
    assert attempts == 1
    assert gate.entered == 1 and gate.exited == 1 and gate.active == 0
    assert pool.snapshot()[KEY_A] is ResourceState.FAILED

    with pytest.raises(ResourceInitializationError) as cooling:
        await pool.acquire(KEY_A)
    assert cooling.value.retry_after == pytest.approx(5.0)
    assert attempts == 1

    clock.advance(5.0)
    lease = await pool.acquire(KEY_A)
    assert attempts == 2
    assert lease.value == "recovered-client"

    await lease.release()
    await pool.shutdown()
    assert recorder.closed == ["recovered-client"]


async def test_idle_eviction_requires_zero_references_and_rechecks_generation() -> None:
    clock = FakeClock(0.0)
    gate = CapacityGate()
    recorder = Recorder()
    created: list[str] = []

    async def factory(key: ResourceKey) -> str:
        created.append(key.account_ref)
        return f"client:{key.account_ref}"

    pool: ResourcePool[str] = ResourcePool(
        factory=factory,
        close=recorder.close,
        capacity=gate,
        idle_timeout=10.0,
        clock=clock,
    )
    busy = await pool.acquire(KEY_A)
    idle = await pool.acquire(KEY_B)
    idle_generation = idle.generation
    await idle.release()

    clock.advance(10.0)
    assert await pool.evict_idle() == (KEY_B,)
    assert recorder.closed == ["client:account-b"]
    assert busy.value == "client:account-a"

    clock.advance(100.0)
    assert await pool.evict_idle() == ()

    again = await pool.acquire(KEY_B)
    assert again.generation > idle_generation
    await again.release()
    await busy.release()
    await idle.release()  # stale lease release must not close the new instance
    assert recorder.closed == ["client:account-b"]

    report = await pool.shutdown()
    assert set(report.closed) == {KEY_A, KEY_B}


async def test_pending_idle_close_retains_capacity_until_actual_settlement() -> None:
    finish = asyncio.Event()
    closed = asyncio.Event()

    async def factory(key: ResourceKey) -> str:
        return key.account_ref

    async def closer(value: str) -> None:
        await finish.wait()
        closed.set()

    pool = ResourcePool(
        factory=factory,
        close=closer,
        capacity=CapacityGate(),
        max_entries=1,
        idle_timeout=0,
        close_timeout=0.01,
    )
    lease = await pool.acquire(KEY_A)
    await lease.release()
    try:
        assert await pool.evict_idle() == ()
        with pytest.raises(ResourceCapacityError):
            await pool.acquire(KEY_A)
        with pytest.raises(ResourceCapacityError):
            await pool.acquire(KEY_B)
    finally:
        finish.set()
    await asyncio.wait_for(closed.wait(), 1)
    replacement = await pool.acquire(KEY_B)
    await replacement.release()
    await pool.shutdown()


async def test_shutdown_denies_acquisition_and_reports_active_lease() -> None:
    gate = CapacityGate()
    recorder = Recorder()

    async def factory(key: ResourceKey) -> str:
        return f"client:{key.account_ref}"

    pool: ResourcePool[str] = ResourcePool(
        factory=factory, close=recorder.close, capacity=gate, idle_timeout=None
    )
    lease = await pool.acquire(KEY_A)

    report: ShutdownReport = await pool.shutdown(drain_timeout=0.05, settle_timeout=0.05)
    assert report.unresolved == (KEY_A,)
    assert report.closed == ()
    assert pool.closed is True
    assert recorder.closed == []

    with pytest.raises(ResourceClosedError):
        await pool.acquire(KEY_A)

    await lease.release()
    assert recorder.closed == ["client:account-a"]


async def test_shutdown_reports_cancellation_resistant_initializer() -> None:
    gate = CapacityGate()
    recorder = Recorder()
    started = asyncio.Event()
    release_late = asyncio.Event()
    late_cancelled = 0

    async def factory(key: ResourceKey) -> str:
        nonlocal late_cancelled
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            late_cancelled += 1
            await release_late.wait()
        return "late-client"

    pool: ResourcePool[str] = ResourcePool(
        factory=factory,
        close=recorder.close,
        capacity=gate,
        idle_timeout=None,
    )
    waiter = asyncio.create_task(pool.acquire(KEY_A))
    await started.wait()

    loop = asyncio.get_running_loop()
    before = loop.time()
    report = await pool.shutdown(drain_timeout=0.05, settle_timeout=0.05)
    elapsed = loop.time() - before

    assert elapsed < 5.0
    assert late_cancelled == 1
    assert report.cancelled_initializations == 1
    assert report.unresolved == (KEY_A,)
    assert report.closed == ()

    with pytest.raises(ResourceShutdownError):
        await waiter

    release_late.set()
    for _ in range(200):
        if recorder.closed:
            break
        await asyncio.sleep(0)
    assert recorder.closed == ["late-client"]
    assert gate.exited == 1 and gate.active == 0


class SwallowingCapacity:
    """Capacity gate that blocks until released and ignores task cancellation."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.exits = 0

    def __call__(self) -> SwallowingCapacity:
        return self

    async def __aenter__(self) -> None:
        self.entered.set()
        while True:
            try:
                await self.release.wait()
                return
            except asyncio.CancelledError:
                continue

    async def __aexit__(self, *_: object) -> None:
        self.exits += 1


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("initialization_timeout", math.inf),
        ("initialization_timeout", math.nan),
        ("close_timeout", math.inf),
        ("close_timeout", math.nan),
        ("retry_cooldown", math.inf),
        ("retry_cooldown", math.nan),
        ("idle_timeout", math.inf),
        ("idle_timeout", math.nan),
    ],
)
def test_non_finite_configuration_is_rejected(field: str, value: float) -> None:
    async def factory(key: ResourceKey) -> str:
        return f"client:{key.account_ref}"

    async def close(value: str) -> None:
        return None

    with pytest.raises(ValueError):
        ResourcePool(
            factory=factory,
            close=close,
            capacity=CapacityGate(),
            **{field: value},
        )


async def test_shutdown_rejects_non_finite_bounds() -> None:
    gate = CapacityGate()
    recorder = Recorder()

    async def factory(key: ResourceKey) -> str:
        return f"client:{key.account_ref}"

    pool: ResourcePool[str] = ResourcePool(factory=factory, close=recorder.close, capacity=gate)

    with pytest.raises(ValueError):
        await pool.shutdown(drain_timeout=math.inf)
    with pytest.raises(ValueError):
        await pool.shutdown(settle_timeout=math.nan)

    report = await asyncio.wait_for(pool.shutdown(drain_timeout=0.01, settle_timeout=0.01), 2.0)
    assert isinstance(report, ShutdownReport)


async def test_initialization_capacity_wait_is_deadline_bounded() -> None:
    capacity = SwallowingCapacity()
    recorder = Recorder()
    attempts = 0

    async def factory(key: ResourceKey) -> str:
        nonlocal attempts
        attempts += 1
        return f"client:{key.account_ref}"

    pool: ResourcePool[str] = ResourcePool(
        factory=factory,
        close=recorder.close,
        capacity=capacity,
        initialization_timeout=0.05,
        retry_cooldown=0.0,
        idle_timeout=None,
    )

    loop = asyncio.get_running_loop()
    before = loop.time()
    with pytest.raises(ResourceInitializationError):
        await asyncio.wait_for(pool.acquire(KEY_A), timeout=2.0)
    assert loop.time() - before < 1.0
    assert capacity.entered.is_set()
    assert attempts == 0  # the factory was never reached inside the deadline

    capacity.release.set()
    for _ in range(500):
        if recorder.closed:
            break
        await asyncio.sleep(0)
    assert recorder.closed == ["client:account-a"]
    assert attempts == 1
    await asyncio.wait_for(pool.shutdown(drain_timeout=0.01, settle_timeout=0.01), 2.0)


async def test_timeout_closes_cancellation_resistant_late_result_once() -> None:
    gate = CapacityGate()
    recorder = Recorder()
    started = asyncio.Event()
    release_late = asyncio.Event()
    attempts = 0

    async def factory(key: ResourceKey) -> str:
        nonlocal attempts
        attempts += 1
        started.set()
        while True:
            try:
                await release_late.wait()
                return "late-client"
            except asyncio.CancelledError:
                continue

    pool: ResourcePool[str] = ResourcePool(
        factory=factory,
        close=recorder.close,
        capacity=gate,
        initialization_timeout=0.05,
        retry_cooldown=0.0,
        idle_timeout=None,
    )

    with pytest.raises(ResourceInitializationError):
        await asyncio.wait_for(pool.acquire(KEY_A), timeout=2.0)
    assert started.is_set()
    assert attempts == 1

    # While the abandoned initializer is still settling, reuse must not start a second factory.
    with pytest.raises(ResourceInitializationError):
        await asyncio.wait_for(pool.acquire(KEY_A), timeout=2.0)
    assert attempts == 1

    release_late.set()
    for _ in range(1000):
        if recorder.closed:
            break
        await asyncio.sleep(0)
    for _ in range(20):
        await asyncio.sleep(0)
    assert recorder.closed == ["late-client"]

    report = await asyncio.wait_for(pool.shutdown(drain_timeout=0.01, settle_timeout=0.01), 2.0)
    assert isinstance(report, ShutdownReport)
    assert gate.exited == 1 and gate.active == 0


async def test_shutdown_reports_cancellation_resistant_closer_by_deadline() -> None:
    gate = CapacityGate()
    closed: list[str] = []
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    cancelled = 0

    async def factory(key: ResourceKey) -> str:
        return f"client:{key.account_ref}"

    async def closer(value: str) -> None:
        nonlocal cancelled
        close_started.set()
        while True:
            try:
                await release_close.wait()
                closed.append(value)
                return
            except asyncio.CancelledError:
                cancelled += 1
                continue

    pool: ResourcePool[str] = ResourcePool(
        factory=factory,
        close=closer,
        capacity=gate,
        close_timeout=0.05,
        idle_timeout=None,
    )
    lease = await pool.acquire(KEY_A)
    await lease.release()

    loop = asyncio.get_running_loop()
    before = loop.time()
    report = await asyncio.wait_for(pool.shutdown(drain_timeout=0.01, settle_timeout=0.01), 2.0)
    elapsed = loop.time() - before

    assert elapsed < 1.0
    assert close_started.is_set()
    assert report.cleanup_failures == (KEY_A,)
    assert report.closed == ()
    assert cancelled == 0  # the deadline must not cancel the closer's own task

    release_close.set()
    for _ in range(1000):
        if closed:
            break
        await asyncio.sleep(0)
    for _ in range(20):
        await asyncio.sleep(0)
    assert closed == ["client:account-a"]


async def test_concurrent_shutdown_calls_share_one_operation_and_report() -> None:
    gate = CapacityGate()
    closed: list[str] = []

    async def factory(key: ResourceKey) -> str:
        return f"client:{key.account_ref}"

    async def closer(value: str) -> None:
        closed.append(value)
        await asyncio.sleep(0)

    pool: ResourcePool[str] = ResourcePool(
        factory=factory, close=closer, capacity=gate, idle_timeout=None
    )
    lease = await pool.acquire(KEY_A)
    await lease.release()

    first, second = await asyncio.gather(
        pool.shutdown(drain_timeout=0.05, settle_timeout=0.05),
        pool.shutdown(drain_timeout=0.05, settle_timeout=0.05),
    )
    assert first is second
    assert first.closed == (KEY_A,)
    assert closed == ["client:account-a"]


async def test_cancelled_release_still_decrements_refcount() -> None:
    gate = CapacityGate()
    recorder = Recorder()
    started = asyncio.Event()

    async def factory(key: ResourceKey) -> str:
        started.set()
        return f"client:{key.account_ref}"

    pool: ResourcePool[str] = ResourcePool(
        factory=factory, close=recorder.close, capacity=gate, idle_timeout=None
    )
    lease = await pool.acquire(KEY_A)

    release = asyncio.create_task(lease.release())
    await asyncio.sleep(0)
    release.cancel()
    with pytest.raises(asyncio.CancelledError):
        await release

    report = await asyncio.wait_for(pool.shutdown(drain_timeout=0.5, settle_timeout=0.05), 2.0)
    assert report.closed == (KEY_A,)
    assert recorder.closed == ["client:account-a"]


async def test_cancelled_shutdown_caller_does_not_abort_shared_cleanup() -> None:
    gate = CapacityGate()
    closed: list[str] = []

    async def factory(key: ResourceKey) -> str:
        return f"client:{key.account_ref}"

    async def closer(value: str) -> None:
        await asyncio.sleep(0.05)
        closed.append(value)

    pool: ResourcePool[str] = ResourcePool(
        factory=factory, close=closer, capacity=gate, close_timeout=1.0, idle_timeout=None
    )
    lease = await pool.acquire(KEY_A)
    await lease.release()

    first = asyncio.create_task(pool.shutdown(drain_timeout=0.1, settle_timeout=0.05))
    await asyncio.sleep(0)
    second = asyncio.create_task(pool.shutdown(drain_timeout=0.1, settle_timeout=0.05))
    await asyncio.sleep(0)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    report = await asyncio.wait_for(second, 2.0)
    assert report.closed == (KEY_A,)
    assert closed == ["client:account-a"]


async def test_error_messages_do_not_expose_key_payload() -> None:
    gate = CapacityGate()
    recorder = Recorder()

    async def factory(key: ResourceKey) -> str:
        raise RuntimeError(f"secret for {key.account_ref}")

    pool: ResourcePool[str] = ResourcePool(
        factory=factory, close=recorder.close, capacity=gate, idle_timeout=None
    )

    with pytest.raises(ResourceInitializationError) as failure:
        await pool.acquire(KEY_A)
    message = str(failure.value)
    assert KEY_A.account_ref not in message
    assert KEY_A.config_version not in message
    assert "secret" not in message
    await pool.shutdown(drain_timeout=0.01, settle_timeout=0.01)
