"""Focused tests for the P02 host capacity and pressure-feedback adapter.

Every measurement here is injected or scripted; only one opt-in test touches the
live macOS probe, and it asserts positive readings rather than exact values.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from yantra.runtime.admission import (
    AdmissionDeadlineExceededError,
    AdmissionRequest,
    AdmissionScheduler,
    DemandNotSatisfiableError,
    ResourceVector,
)
from yantra.runtime.host_capacity import (
    MIB,
    HostCapacityController,
    HostCapacityPolicy,
    HostSample,
    MemoryPressure,
    PlatformHostSampler,
    parse_vm_stat,
    probe_macos_memory,
    run_bounded_command,
)

OWNER = UUID("123e4567-e89b-12d3-a456-426614174000")
ROOT = UUID("aaaaaaaa-1111-4111-8111-111111111111")

GIB = 1024 * MIB

VM_STAT_FIXTURE = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               12000.
Pages active:                            900000.
Pages inactive:                          300000.
Pages speculative:                         5000.
Pages wired down:                        200000.
"""


class FakeClock:
    """Injectable monotonic clock so staleness and hysteresis never sleep."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class ScriptedSampler:
    """Return scripted samples in order, repeating the last one afterwards."""

    def __init__(self, *samples: HostSample) -> None:
        self._samples = list(samples)
        self.calls = 0

    def sample(self) -> HostSample:
        self.calls += 1
        if len(self._samples) > 1:
            return self._samples.pop(0)
        return self._samples[0]


class SlowSampler:
    """Sleep inside the sampler so concurrent refreshes overlap for real."""

    def __init__(self, sample: HostSample) -> None:
        self._sample = sample
        self.calls = 0

    def sample(self) -> HostSample:
        self.calls += 1
        time.sleep(0.05)
        return self._sample


class SwitchableSampler:
    """Return whichever sample the test currently wants."""

    def __init__(self, sample: HostSample) -> None:
        self.current = sample
        self.calls = 0

    def sample(self) -> HostSample:
        self.calls += 1
        return self.current


class ExplodingSampler:
    def sample(self) -> HostSample:
        raise RuntimeError("probe exploded")


def _normal_sample(*, total: int = 8 * GIB, available: int = 6 * GIB, cpu: int = 4) -> HostSample:
    return HostSample(
        total_memory_bytes=total,
        available_memory_bytes=available,
        cpu_count=cpu,
        load_average_1m=0.5,
        disk_free_bytes=10 * GIB,
        pressure=MemoryPressure.NORMAL,
        source="test",
    )


def _sample_at_used_ratio(ratio: float, *, total: int = 8 * GIB, cpu: int = 4) -> HostSample:
    return HostSample(
        total_memory_bytes=total,
        available_memory_bytes=int(total * (1.0 - ratio)),
        cpu_count=cpu,
        disk_free_bytes=10 * GIB,
        pressure=MemoryPressure.NORMAL,
        source="test",
    )


def _request(
    *,
    demand: ResourceVector | None = None,
    deadline: float | None = None,
) -> AdmissionRequest:
    return AdmissionRequest(
        task_id=uuid4(),
        root_id=ROOT,
        owner_id=OWNER,
        demand=demand if demand is not None else ResourceVector(execution=1),
        deadline=deadline,
    )


def _permissive_scheduler(clock: FakeClock) -> AdmissionScheduler:
    return AdmissionScheduler(
        ResourceVector(
            execution=8,
            memory_bytes=16 * GIB,
            cpu_millicores=8000,
            disk_bytes=100 * GIB,
        ),
        clock=clock,
    )


async def _wait_queued(scheduler: AdmissionScheduler, expected: int) -> None:
    for _ in range(200):
        if (await scheduler.snapshot()).queued == expected:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"queue never reached {expected} waiting task(s)")


def test_host_sample_rejects_negative_and_non_finite_measurements() -> None:
    with pytest.raises(ValueError, match="total_memory_bytes"):
        HostSample(total_memory_bytes=-1)
    with pytest.raises(ValueError, match="available_memory_bytes"):
        HostSample(available_memory_bytes=-5)
    with pytest.raises(ValueError, match="disk_free_bytes"):
        HostSample(disk_free_bytes=-5)
    with pytest.raises(ValueError, match="cpu_count"):
        HostSample(cpu_count=0)
    with pytest.raises(ValueError, match="load_average_1m"):
        HostSample(load_average_1m=float("nan"))


def test_policy_rejects_inconsistent_pressure_ratios() -> None:
    with pytest.raises(ValueError, match="pressure ratios"):
        HostCapacityPolicy(soft_pressure_ratio=0.95, critical_pressure_ratio=0.90)
    with pytest.raises(ValueError, match="sample_interval_seconds"):
        HostCapacityPolicy(sample_interval_seconds=0.0)


async def test_unknown_measurements_admit_one_light_task_only() -> None:
    clock = FakeClock()
    sampler = ScriptedSampler(HostSample(source="injected-unknown"))
    controller = HostCapacityController(sampler=sampler, clock=clock)
    scheduler = _permissive_scheduler(clock)

    snapshot = await controller.refresh(scheduler)

    assert snapshot.capacity.execution == 1
    assert snapshot.capacity.memory_bytes == 0
    assert snapshot.capacity.cpu_millicores == 0
    assert snapshot.capacity.disk_bytes == 0
    assert snapshot.capacity.provider_requests == 0
    assert snapshot.capacity.worker_slots == 0
    assert snapshot.heavy_admission_allowed is False
    assert set(snapshot.unknown_dimensions) == {
        "memory_bytes",
        "cpu_millicores",
        "disk_bytes",
    }
    assert snapshot.limiting_resource == "memory_bytes"
    assert "unknown" in snapshot.remedy
    assert snapshot.as_diagnostics()["heavy_admission_allowed"] is False
    assert snapshot.as_diagnostics()["limiting_resource"] == "memory_bytes"
    assert scheduler.capacity == snapshot.capacity

    lightweight = await scheduler.acquire(_request())
    with pytest.raises(DemandNotSatisfiableError):
        await scheduler.acquire(_request(demand=ResourceVector(execution=1, memory_bytes=64 * MIB)))
    await lightweight.release()


async def test_measured_host_produces_bounded_capacity_with_headroom() -> None:
    clock = FakeClock()
    sampler = ScriptedSampler(_normal_sample(available=4 * GIB))
    controller = HostCapacityController(sampler=sampler, clock=clock)
    scheduler = _permissive_scheduler(clock)

    snapshot = await controller.refresh(scheduler)

    # headroom = max(256 MiB, ceil(10% of 8 GiB)) = 858993460 bytes
    headroom = max(256 * MIB, -(-(8 * GIB * 10) // 100))
    expected_memory = 4 * GIB - headroom - 128 * MIB
    assert snapshot.capacity.memory_bytes == expected_memory == 3301756108
    assert snapshot.capacity.execution == 4
    assert snapshot.capacity.cpu_millicores == 4000
    assert snapshot.capacity.disk_bytes == 9 * GIB
    assert snapshot.pressure is MemoryPressure.NORMAL
    assert snapshot.memory_used_ratio == pytest.approx(0.5)
    assert snapshot.heavy_admission_allowed is True
    assert snapshot.unknown_dimensions == ()
    assert snapshot.limiting_resource is None
    assert snapshot.stale is False
    assert scheduler.capacity == snapshot.capacity


async def test_stale_sample_withholds_memory_and_heavy_admission() -> None:
    clock = FakeClock()
    sampler = ScriptedSampler(_normal_sample(), _normal_sample())
    controller = HostCapacityController(sampler=sampler, clock=clock)
    scheduler = _permissive_scheduler(clock)

    fresh = await controller.refresh(scheduler)
    clock.advance(6.0)  # beyond the 5 second staleness bound

    stale = controller.view()
    assert stale.stale is True
    assert stale.capacity.memory_bytes == 0
    assert stale.capacity.execution == 1
    assert stale.capacity.cpu_millicores == 0
    assert stale.heavy_admission_allowed is False
    assert "memory_bytes" in stale.unknown_dimensions
    assert stale.limiting_resource == "measurement"
    assert stale.age_seconds == pytest.approx(6.0)
    assert fresh.stale is False

    refreshed = await controller.refresh(scheduler)
    assert refreshed.stale is False
    assert refreshed.capacity.memory_bytes == fresh.capacity.memory_bytes
    assert sampler.calls == 2
    assert controller.sample_count == 2


async def test_high_pressure_escalates_immediately_and_recovers_with_hysteresis() -> None:
    clock = FakeClock()
    sampler = SwitchableSampler(_sample_at_used_ratio(0.25, cpu=4))
    controller = HostCapacityController(sampler=sampler, clock=clock)
    scheduler = _permissive_scheduler(clock)

    normal = await controller.refresh(scheduler)
    assert normal.pressure is MemoryPressure.NORMAL
    assert normal.execution_slots == 4

    sampler.current = _sample_at_used_ratio(0.95, cpu=4)
    critical = await controller.refresh(scheduler, force=True)
    assert critical.measured_pressure is MemoryPressure.CRITICAL
    assert critical.pressure is MemoryPressure.CRITICAL
    assert critical.capacity.execution == 0
    assert critical.capacity.memory_bytes == 0
    assert critical.heavy_admission_allowed is False
    assert critical.limiting_resource == "memory_bytes"

    # Recovery evidence must persist for the full 15 second hold.
    sampler.current = _sample_at_used_ratio(0.25, cpu=4)
    started = await controller.refresh(scheduler, force=True)
    assert started.pressure is MemoryPressure.CRITICAL  # no instant recovery

    clock.advance(14.0)
    still = await controller.refresh(scheduler, force=True)
    assert still.pressure is MemoryPressure.CRITICAL
    assert still.capacity.execution == 0

    clock.advance(1.0)
    stepped = await controller.refresh(scheduler, force=True)
    assert stepped.pressure is MemoryPressure.WARNING
    assert stepped.capacity.execution == 1
    assert stepped.capacity.memory_bytes > 0
    assert stepped.heavy_admission_allowed is False

    clock.advance(15.0)
    recovered = await controller.refresh(scheduler, force=True)
    assert recovered.pressure is MemoryPressure.NORMAL
    assert recovered.capacity.execution == 4
    assert recovered.heavy_admission_allowed is True


async def test_pressure_does_not_flap_inside_the_recovery_band() -> None:
    clock = FakeClock()
    sampler = SwitchableSampler(_sample_at_used_ratio(0.85))
    controller = HostCapacityController(sampler=sampler, clock=clock)

    warning = await controller.refresh()
    assert warning.pressure is MemoryPressure.WARNING

    sampler.current = _sample_at_used_ratio(0.75)
    clock.advance(60.0)
    held = await controller.refresh()
    # 75% is above the 70% recovery ratio, so warning is retained.
    assert held.pressure is MemoryPressure.WARNING
    assert held.capacity.execution == 1


async def test_os_pressure_signal_escalates_without_ratios() -> None:
    clock = FakeClock()
    sampler = ScriptedSampler(HostSample(pressure=MemoryPressure.WARNING))
    controller = HostCapacityController(sampler=sampler, clock=clock)

    warning = await controller.refresh()
    assert warning.measured_pressure is MemoryPressure.WARNING
    assert warning.pressure is MemoryPressure.WARNING
    assert warning.memory_used_ratio is None
    assert warning.capacity.execution == 1

    sampler = ScriptedSampler(HostSample(pressure=MemoryPressure.CRITICAL))
    controller = HostCapacityController(sampler=sampler, clock=clock)
    critical = await controller.refresh()
    assert critical.pressure is MemoryPressure.CRITICAL
    assert critical.capacity.execution == 0


async def test_capacity_shrink_never_reclaims_an_active_lease() -> None:
    clock = FakeClock()
    sampler = ScriptedSampler(_normal_sample())
    controller = HostCapacityController(sampler=sampler, clock=clock)
    scheduler = _permissive_scheduler(clock)
    await controller.refresh(scheduler)

    demand = ResourceVector(execution=1, memory_bytes=512 * MIB)
    lease = await scheduler.acquire(_request(demand=demand))
    reserved_before = (await scheduler.snapshot()).reserved
    assert reserved_before == demand

    sampler = ScriptedSampler(_sample_at_used_ratio(0.95))
    controller = HostCapacityController(sampler=sampler, clock=clock)
    shrunk = await controller.refresh(scheduler, force=True)
    assert shrunk.capacity.execution == 0

    state = await scheduler.snapshot()
    assert state.active_leases == 1
    assert state.reserved == demand
    assert scheduler.is_released(lease.lease_id) is False

    with pytest.raises(DemandNotSatisfiableError):
        await scheduler.acquire(_request(demand=demand))

    assert await lease.release() is True
    assert (await scheduler.snapshot()).reserved.is_zero()


def test_default_policy_leaves_provider_and_worker_caps_at_zero() -> None:
    policy = HostCapacityPolicy()
    assert policy.provider_request_cap == 0
    assert policy.worker_slot_cap == 0


def test_policy_rejects_negative_capacity_caps() -> None:
    with pytest.raises(ValueError, match="provider_request_cap"):
        HostCapacityPolicy(provider_request_cap=-1)
    with pytest.raises(ValueError, match="worker_slot_cap"):
        HostCapacityPolicy(worker_slot_cap=-1)
    with pytest.raises(ValueError, match="provider_request_cap"):
        HostCapacityPolicy(provider_request_cap=True)
    with pytest.raises(ValueError, match="worker_slot_cap"):
        HostCapacityPolicy(worker_slot_cap=float("nan"))  # type: ignore[arg-type]


async def test_trusted_configured_caps_apply_on_a_measured_host() -> None:
    clock = FakeClock()
    sampler = ScriptedSampler(_normal_sample())
    policy = HostCapacityPolicy(provider_request_cap=6, worker_slot_cap=3)
    controller = HostCapacityController(policy=policy, sampler=sampler, clock=clock)
    scheduler = _permissive_scheduler(clock)

    snapshot = await controller.refresh(scheduler)

    assert snapshot.pressure is MemoryPressure.NORMAL
    assert snapshot.capacity.provider_requests == 6
    assert snapshot.capacity.worker_slots == 3
    mapping = snapshot.capacity.to_mapping()
    assert mapping["provider_requests"] == 6
    assert mapping["worker_slots"] == 3
    assert scheduler.capacity == snapshot.capacity


async def test_unknown_memory_disables_worker_caps_but_keeps_provider_cap() -> None:
    clock = FakeClock()
    sampler = ScriptedSampler(
        HostSample(
            cpu_count=4,
            load_average_1m=0.5,
            disk_free_bytes=10 * GIB,
            pressure=MemoryPressure.NORMAL,
            source="test",
        )
    )
    policy = HostCapacityPolicy(provider_request_cap=5, worker_slot_cap=2)
    controller = HostCapacityController(policy=policy, sampler=sampler, clock=clock)

    snapshot = await controller.refresh()

    assert "memory_bytes" in snapshot.unknown_dimensions
    assert snapshot.capacity.worker_slots == 0
    assert snapshot.capacity.provider_requests == 5


async def test_stale_sample_disables_worker_caps() -> None:
    clock = FakeClock()
    sampler = ScriptedSampler(_normal_sample())
    policy = HostCapacityPolicy(provider_request_cap=4, worker_slot_cap=2)
    controller = HostCapacityController(policy=policy, sampler=sampler, clock=clock)

    fresh = await controller.refresh()
    assert fresh.capacity.worker_slots == 2

    clock.advance(6.0)  # beyond the 5 second staleness bound
    stale = controller.view()

    assert stale.stale is True
    assert stale.capacity.worker_slots == 0
    assert stale.capacity.provider_requests == 4


async def test_pressure_constrains_caps_without_reclaiming_existing_leases() -> None:
    clock = FakeClock()
    sampler = SwitchableSampler(_sample_at_used_ratio(0.25, cpu=4))
    policy = HostCapacityPolicy(provider_request_cap=6, worker_slot_cap=4)
    controller = HostCapacityController(policy=policy, sampler=sampler, clock=clock)
    scheduler = AdmissionScheduler(
        ResourceVector(
            execution=8,
            memory_bytes=16 * GIB,
            cpu_millicores=8000,
            disk_bytes=100 * GIB,
            provider_requests=6,
            worker_slots=4,
        ),
        clock=clock,
    )

    normal = await controller.refresh(scheduler)
    assert normal.capacity.provider_requests == 6
    assert normal.capacity.worker_slots == 4

    demand = ResourceVector(execution=1, provider_requests=1, worker_slots=1)
    lease = await scheduler.acquire(_request(demand=demand))
    reserved_before = (await scheduler.snapshot()).reserved
    assert reserved_before == demand

    sampler.current = _sample_at_used_ratio(0.85, cpu=4)
    warning = await controller.refresh(scheduler, force=True)
    assert warning.pressure is MemoryPressure.WARNING
    assert warning.capacity.provider_requests == 6
    assert warning.capacity.worker_slots == 1
    state = await scheduler.snapshot()
    assert state.active_leases == 1
    assert state.reserved == demand
    assert scheduler.is_released(lease.lease_id) is False

    sampler.current = _sample_at_used_ratio(0.95, cpu=4)
    critical = await controller.refresh(scheduler, force=True)
    assert critical.pressure is MemoryPressure.CRITICAL
    assert critical.capacity.provider_requests == 0
    assert critical.capacity.worker_slots == 0
    state = await scheduler.snapshot()
    assert state.active_leases == 1
    assert state.reserved == demand
    assert scheduler.is_released(lease.lease_id) is False

    assert await lease.release() is True
    assert (await scheduler.snapshot()).reserved.is_zero()


async def test_refresh_expires_queued_deadlines_with_the_shared_clock() -> None:
    clock = FakeClock()
    sampler = ScriptedSampler(_normal_sample())
    controller = HostCapacityController(sampler=sampler, clock=clock)
    scheduler = _permissive_scheduler(clock)
    await controller.refresh(scheduler)

    holder = await scheduler.acquire(
        _request(demand=ResourceVector(execution=1, memory_bytes=3_000_000_000))
    )
    waiting = asyncio.create_task(
        scheduler.acquire(
            _request(
                demand=ResourceVector(execution=1, memory_bytes=3_000_000_000),
                deadline=clock.now + 1.0,
            )
        )
    )
    await _wait_queued(scheduler, 1)

    clock.advance(2.0)
    await controller.refresh(scheduler)

    with pytest.raises(AdmissionDeadlineExceededError):
        await waiting
    assert (await scheduler.snapshot()).queued == 0
    await holder.release()


async def test_concurrent_refresh_performs_a_single_sample() -> None:
    clock = FakeClock()
    sampler = SlowSampler(_normal_sample())
    controller = HostCapacityController(sampler=sampler, clock=clock)
    scheduler = _permissive_scheduler(clock)

    first, second = await asyncio.gather(
        controller.refresh(scheduler), controller.refresh(scheduler)
    )

    assert sampler.calls == 1
    assert controller.sample_count == 1
    assert first.capacity == second.capacity


async def test_cancelling_a_refresh_keeps_one_platform_probe_in_flight() -> None:
    loop = asyncio.get_running_loop()
    probe_started = asyncio.Event()
    finish_probe = threading.Event()
    calls = 0

    class BlockingSampler:
        def sample(self) -> HostSample:
            nonlocal calls
            calls += 1
            loop.call_soon_threadsafe(probe_started.set)
            if not finish_probe.wait(2):
                raise TimeoutError("test probe did not settle")
            return _normal_sample()

    controller = HostCapacityController(sampler=BlockingSampler())
    first = asyncio.create_task(controller.refresh())
    try:
        async with asyncio.timeout(1):
            await probe_started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(controller.refresh(force=True))
        await asyncio.sleep(0)
    finally:
        finish_probe.set()
    assert (await second).capacity.execution > 0
    assert calls == 1


async def test_known_cpu_with_unknown_memory_keeps_one_execution_slot() -> None:
    controller = HostCapacityController(sampler=ScriptedSampler(HostSample(cpu_count=8)))
    snapshot = await controller.refresh()
    assert snapshot.capacity.execution == 1
    assert snapshot.capacity.memory_bytes == 0


async def test_busy_tick_samples_only_while_a_lease_is_active() -> None:
    clock = FakeClock()
    sampler = ScriptedSampler(_normal_sample())
    controller = HostCapacityController(sampler=sampler, clock=clock)
    scheduler = _permissive_scheduler(clock)

    assert await controller.busy_tick(scheduler) is None
    assert sampler.calls == 0

    lease = await scheduler.acquire(_request())
    ticked = await controller.busy_tick(scheduler)
    assert ticked is not None
    assert sampler.calls == 1

    # Inside the sample interval the tick reuses the cached sample.
    again = await controller.busy_tick(scheduler)
    assert again is not None
    assert sampler.calls == 1

    clock.advance(3.0)
    await controller.busy_tick(scheduler)
    assert sampler.calls == 2
    await lease.release()


async def test_sampler_failure_degrades_to_unknown_instead_of_inventing() -> None:
    clock = FakeClock()
    controller = HostCapacityController(sampler=ExplodingSampler(), clock=clock)

    snapshot = await controller.refresh()

    assert snapshot.sample.source == "sample_error"
    assert snapshot.capacity.execution == 1
    assert snapshot.capacity.memory_bytes == 0
    assert snapshot.heavy_admission_allowed is False
    assert controller.last_sample_error == "RuntimeError"


def test_parse_vm_stat_counts_only_free_and_inactive_pages() -> None:
    assert parse_vm_stat(VM_STAT_FIXTURE) == (12000 + 300000) * 16384
    assert parse_vm_stat("garbage") is None


def test_macos_probe_uses_fixed_argv_and_parses_output() -> None:
    seen: list[tuple[str, ...]] = []

    def runner(argv: Sequence[str], timeout_seconds: float) -> str | None:
        seen.append(tuple(argv))
        assert timeout_seconds == 1.0
        outputs: dict[tuple[str, ...], str] = {
            ("/usr/sbin/sysctl", "-n", "hw.memsize"): "17179869184\n",
            ("/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"): "2\n",
            ("/usr/bin/vm_stat",): VM_STAT_FIXTURE,
        }
        return outputs.get(tuple(argv))

    total, available, pressure = probe_macos_memory(runner=runner)

    assert total == 17179869184
    assert available == (12000 + 300000) * 16384
    assert pressure is MemoryPressure.WARNING
    assert seen == [
        ("/usr/sbin/sysctl", "-n", "hw.memsize"),
        ("/usr/bin/vm_stat",),
        ("/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"),
    ]


def test_macos_probe_reports_unknown_when_probes_fail() -> None:
    def runner(argv: Sequence[str], timeout_seconds: float) -> str | None:
        return None

    assert probe_macos_memory(runner=runner) == (
        None,
        None,
        MemoryPressure.UNKNOWN,
    )


def test_bounded_command_rejects_a_nonpositive_deadline() -> None:
    with pytest.raises(ValueError, match="timeout_seconds"):
        run_bounded_command(("/usr/bin/true",), 0.0)


def test_platform_sampler_leaves_memory_unknown_on_non_macos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    sample = PlatformHostSampler(disk_path=Path.cwd()).sample()

    assert sample.total_memory_bytes is None
    assert sample.available_memory_bytes is None
    assert sample.pressure is MemoryPressure.UNKNOWN
    assert sample.cpu_count is not None and sample.cpu_count >= 1
    assert sample.disk_free_bytes is not None and sample.disk_free_bytes > 0


@pytest.mark.skipif(sys.platform != "darwin", reason="live macOS probe only")
def test_live_macos_probe_reports_positive_readings() -> None:
    sample = PlatformHostSampler(disk_path=Path.cwd()).sample()

    assert sample.source == "platform"
    assert sample.total_memory_bytes is not None and sample.total_memory_bytes > 0
    assert sample.available_memory_bytes is not None
    assert 0 < sample.available_memory_bytes <= sample.total_memory_bytes
    assert sample.cpu_count is not None and sample.cpu_count >= 1
    assert sample.disk_free_bytes is not None and sample.disk_free_bytes > 0
