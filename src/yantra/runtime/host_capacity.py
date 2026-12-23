"""Host capacity sampling and pressure feedback for P02 admission.

Status: implemented and unit-tested in process. This adapter turns measured (or
explicitly injected) host data into the effective :class:`ResourceVector` that
:class:`yantra.runtime.admission.AdmissionScheduler` consumes, and applies the
approved specification's prototype defaults for OS headroom, emergency reserve,
staleness and memory-pressure hysteresis (§4.5, §4.7).

Measurement policy, in line with "explicit unknown, never invented values":

* macOS is the only platform with a live memory probe (``sysctl hw.memsize``,
  ``vm_stat`` and ``kern.memorystatus_vm_pressure_level``, run as fixed argv
  with no shell, a short deadline and capped output).
* CPU count and free disk space use portable standard-library calls.
* Windows and Linux currently report unknown memory and pressure; callers
  supply a sampler with verified platform data instead.

Blocking OS probing runs in a worker thread via :func:`asyncio.to_thread`, and at
most one sample is active per controller. Sampling is event-driven: the caller
refreshes on admission, on completion, or from its own bounded busy tick; this
module never starts a polling loop.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol

from yantra.runtime.admission import AdmissionScheduler, ResourceVector

#: One mebibyte; every memory default below is expressed with it.
MIB: Final = 1024 * 1024

#: Hard deadline for one read-only OS probe. Probes return fixed small output.
PROBE_TIMEOUT_SECONDS: Final = 1.0

#: Upper bound on captured probe output; anything longer is truncated.
MAX_PROBE_OUTPUT_BYTES: Final = 64 * 1024

_MACOS_SYSCTL: Final = "/usr/sbin/sysctl"
_MACOS_VM_STAT: Final = "/usr/bin/vm_stat"

#: A child process receives only these variables, never the parent environment.
_PROBE_ENVIRONMENT: Final[dict[str, str]] = {
    "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    "LC_ALL": "C",
}

_MEMSIZE_ARGV: Final[tuple[str, ...]] = (_MACOS_SYSCTL, "-n", "hw.memsize")
_PRESSURE_ARGV: Final[tuple[str, ...]] = (
    _MACOS_SYSCTL,
    "-n",
    "kern.memorystatus_vm_pressure_level",
)
_VM_STAT_ARGV: Final[tuple[str, ...]] = (_MACOS_VM_STAT,)

_PAGE_SIZE_PATTERN: Final = re.compile(r"page size of (\d+) bytes")
_PAGE_COUNT_PATTERN: Final = re.compile(r"^(Pages free|Pages inactive):\s+(\d+)\.", re.MULTILINE)


class MemoryPressure(StrEnum):
    """Observed or effective memory pressure level."""

    UNKNOWN = "unknown"
    NORMAL = "normal"
    WARNING = "warning"
    CRITICAL = "critical"


#: macOS ``kern.memorystatus_vm_pressure_level`` values.
_OS_PRESSURE_LEVELS: Final[dict[int, MemoryPressure]] = {
    1: MemoryPressure.NORMAL,
    2: MemoryPressure.WARNING,
    4: MemoryPressure.CRITICAL,
}


def _is_nonnegative(value: int | None) -> bool:
    return value is None or value >= 0


@dataclass(frozen=True, slots=True)
class HostSample:
    """One immutable host measurement.

    Every measurement is optional: ``None`` means explicitly unknown and is
    never replaced by an assumed value. ``pressure`` is the raw OS signal, not
    the controller's effective (hysteresis-adjusted) pressure.
    """

    total_memory_bytes: int | None = None
    available_memory_bytes: int | None = None
    cpu_count: int | None = None
    load_average_1m: float | None = None
    disk_free_bytes: int | None = None
    pressure: MemoryPressure = MemoryPressure.UNKNOWN
    source: str = "injected"

    def __post_init__(self) -> None:
        if self.total_memory_bytes is not None and self.total_memory_bytes < 0:
            raise ValueError("total_memory_bytes must be non-negative")
        if self.available_memory_bytes is not None and self.available_memory_bytes < 0:
            raise ValueError("available_memory_bytes must be non-negative")
        if self.disk_free_bytes is not None and self.disk_free_bytes < 0:
            raise ValueError("disk_free_bytes must be non-negative")
        if self.cpu_count is not None and self.cpu_count < 1:
            raise ValueError("cpu_count must be at least 1 when measured")
        if self.load_average_1m is not None and (
            not math.isfinite(self.load_average_1m) or self.load_average_1m < 0
        ):
            raise ValueError("load_average_1m must be finite and non-negative")


@dataclass(frozen=True, slots=True)
class HostCapacityPolicy:
    """Prospective, configurable defaults from the approved specification.

    These are prototype defaults, not measured hardware tiers. The memory and
    pressure values follow §4.7: headroom ``max(256 MiB, 10% RAM)``, a 128 MiB
    emergency runtime allocation, soft pressure at 80%, critical at 90% and
    recovery below 70% sustained for 15 seconds.

    ``provider_request_cap`` and ``worker_slot_cap`` are finite non-negative
    concurrency ceilings supplied by trusted host configuration. Both default
    to zero because provider and worker availability cannot be inferred from
    host measurements. Provider concurrency is lightweight and survives memory
    unknown/stale; worker capacity additionally requires a fresh memory
    measurement and is serialized under warning pressure.
    """

    headroom_floor_bytes: int = 256 * MIB
    headroom_ratio: float = 0.10
    emergency_reserve_bytes: int = 128 * MIB
    disk_reserve_bytes: int = 1024 * MIB
    sample_interval_seconds: float = 2.0
    stale_after_seconds: float = 5.0
    soft_pressure_ratio: float = 0.80
    critical_pressure_ratio: float = 0.90
    recovery_ratio: float = 0.70
    recovery_hold_seconds: float = 15.0
    max_active_tasks: int = 8
    min_active_tasks: int = 1
    provider_request_cap: int = 0
    worker_slot_cap: int = 0
    memory_ceiling_bytes: int | None = None
    cpu_millicores_ceiling: int | None = None

    def __post_init__(self) -> None:
        if not _is_nonnegative(self.headroom_floor_bytes):
            raise ValueError("headroom_floor_bytes must be non-negative")
        if not _is_nonnegative(self.emergency_reserve_bytes):
            raise ValueError("emergency_reserve_bytes must be non-negative")
        if not _is_nonnegative(self.disk_reserve_bytes):
            raise ValueError("disk_reserve_bytes must be non-negative")
        if not 0.0 <= self.headroom_ratio < 1.0:
            raise ValueError("headroom_ratio must be in [0, 1)")
        if not (
            0.0
            < self.recovery_ratio
            < self.soft_pressure_ratio
            < self.critical_pressure_ratio
            <= 1.0
        ):
            raise ValueError("pressure ratios must satisfy 0 < recovery < soft < critical <= 1")
        if not self.sample_interval_seconds > 0:
            raise ValueError("sample_interval_seconds must be positive")
        if not self.stale_after_seconds > 0:
            raise ValueError("stale_after_seconds must be positive")
        if not self.recovery_hold_seconds >= 0:
            raise ValueError("recovery_hold_seconds must be non-negative")
        if self.min_active_tasks < 0:
            raise ValueError("min_active_tasks must be non-negative")
        if self.max_active_tasks < max(self.min_active_tasks, 1):
            raise ValueError("max_active_tasks must be at least 1 and >= min_active_tasks")
        for name, cap in (
            ("provider_request_cap", self.provider_request_cap),
            ("worker_slot_cap", self.worker_slot_cap),
        ):
            if type(cap) is not int or cap < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.memory_ceiling_bytes is not None and self.memory_ceiling_bytes < 0:
            raise ValueError("memory_ceiling_bytes must be non-negative")
        if self.cpu_millicores_ceiling is not None and self.cpu_millicores_ceiling < 0:
            raise ValueError("cpu_millicores_ceiling must be non-negative")


class HostSampler(Protocol):
    """Blocking host measurement source; the controller runs it in a thread."""

    def sample(self) -> HostSample:
        """Return one measurement, using ``None`` for anything unknown."""
        ...


CommandRunner = Callable[[Sequence[str], float], str | None]


def run_bounded_command(
    argv: Sequence[str], timeout_seconds: float = PROBE_TIMEOUT_SECONDS
) -> str | None:
    """Run one fixed-argument read-only command and return capped stdout.

    The argument vector is always a fixed constant (never a shell string), the
    child receives a minimal environment, ``shell`` stays disabled, the call is
    bounded by ``timeout_seconds`` and stdout is truncated defensively. Any
    failure yields ``None`` so the measurement stays unknown.
    """
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, shell disabled
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            env=dict(_PROBE_ENVIRONMENT),
            close_fds=True,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout[:MAX_PROBE_OUTPUT_BYTES]


def _run_or_none(runner: CommandRunner, argv: Sequence[str], timeout_seconds: float) -> str | None:
    try:
        return runner(argv, timeout_seconds)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def parse_vm_stat(output: str) -> int | None:
    """Return free plus inactive bytes from ``vm_stat`` output, else ``None``.

    Only ``Pages free`` and ``Pages inactive`` are counted: both are reclaimable
    without compression or swapping, which keeps the estimate conservative.
    """
    page_size: int | None
    page_size_match = _PAGE_SIZE_PATTERN.search(output)
    if page_size_match is not None:
        page_size = int(page_size_match.group(1))
    else:
        page_size = _system_page_size()
    if page_size is None or page_size <= 0:
        return None
    counts = {name: int(value) for name, value in _PAGE_COUNT_PATTERN.findall(output)}
    if "Pages free" not in counts:
        return None
    reclaimable_pages = counts["Pages free"] + counts.get("Pages inactive", 0)
    if reclaimable_pages <= 0:
        return None
    return reclaimable_pages * page_size


def _system_page_size() -> int | None:
    if sys.platform == "win32":
        return None
    try:
        value = os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError):
        return None
    return value if value > 0 else None


def probe_macos_memory(
    *,
    runner: CommandRunner = run_bounded_command,
    timeout_seconds: float = PROBE_TIMEOUT_SECONDS,
) -> tuple[int | None, int | None, MemoryPressure]:
    """Probe physical memory, reclaimable memory and OS pressure on macOS.

    Returns ``(total_bytes, available_bytes, pressure)``; each element is
    unknown (``None`` / :attr:`MemoryPressure.UNKNOWN`) when the corresponding
    read-only probe is unavailable.
    """
    total: int | None = None
    memsize_output = _run_or_none(runner, _MEMSIZE_ARGV, timeout_seconds)
    if memsize_output is not None:
        lines = [line.strip() for line in memsize_output.splitlines() if line.strip()]
        if lines:
            try:
                parsed = int(lines[0])
            except ValueError:
                parsed = 0
            total = parsed if parsed > 0 else None

    available: int | None = None
    vm_stat_output = _run_or_none(runner, _VM_STAT_ARGV, timeout_seconds)
    if vm_stat_output is not None:
        available = parse_vm_stat(vm_stat_output)
        if total is not None and available is not None:
            available = min(available, total)

    pressure = MemoryPressure.UNKNOWN
    pressure_output = _run_or_none(runner, _PRESSURE_ARGV, timeout_seconds)
    if pressure_output is not None:
        text = pressure_output.strip()
        if text:
            try:
                level = _OS_PRESSURE_LEVELS.get(int(text))
            except ValueError:
                level = None
            if level is not None:
                pressure = level

    return total, available, pressure


def _available_cpu_count() -> int | None:
    """Return the usable CPU count, or ``None`` when the OS does not report it."""
    count = os.cpu_count()
    return count if count is not None and count > 0 else None


def _load_average() -> float | None:
    if sys.platform == "win32":
        return None
    try:
        one_minute, _, _ = os.getloadavg()
    except OSError:
        return None
    return one_minute if math.isfinite(one_minute) and one_minute >= 0 else None


def _disk_free(path: Path) -> int | None:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return usage.free if usage.free >= 0 else None


@dataclass(frozen=True, slots=True)
class PlatformHostSampler:
    """Portable sampler: stdlib CPU/disk plus a macOS-only memory probe.

    On Windows and Linux, memory and pressure stay unknown until an
    independently verified sampler is injected; no value is guessed.
    """

    disk_path: Path = field(default_factory=lambda: Path.cwd())
    timeout_seconds: float = PROBE_TIMEOUT_SECONDS

    def sample(self) -> HostSample:
        total: int | None = None
        available: int | None = None
        pressure = MemoryPressure.UNKNOWN
        if sys.platform == "darwin":
            total, available, pressure = probe_macos_memory(timeout_seconds=self.timeout_seconds)
        return HostSample(
            total_memory_bytes=total,
            available_memory_bytes=available,
            cpu_count=_available_cpu_count(),
            load_average_1m=_load_average(),
            disk_free_bytes=_disk_free(self.disk_path),
            pressure=pressure,
            source="platform",
        )


@dataclass(frozen=True, slots=True)
class HostCapacitySnapshot:
    """Effective capacity plus the evidence and diagnostic remedy behind it.

    ``capacity`` is the vector handed to the scheduler. A dimension measured as
    unknown is ``0`` (no positive evidence), so demand in that dimension is
    rejected rather than queued. ``provider_requests`` and ``worker_slots``
    come from trusted policy caps and stay ``0`` unless configured; the engine
    still composes them with the provider and worker pools.
    """

    capacity: ResourceVector
    sample: HostSample
    age_seconds: float | None
    stale: bool
    pressure: MemoryPressure
    measured_pressure: MemoryPressure
    memory_used_ratio: float | None
    execution_slots: int
    heavy_admission_allowed: bool
    unknown_dimensions: tuple[str, ...]
    limiting_resource: str | None
    remedy: str

    def as_diagnostics(self) -> dict[str, object]:
        """Return a JSON-friendly diagnostic view for operator reporting."""
        return {
            "capacity": self.capacity.to_mapping(),
            "sample_age_seconds": (
                None if self.age_seconds is None else round(self.age_seconds, 3)
            ),
            "stale": self.stale,
            "pressure": self.pressure.value,
            "measured_pressure": self.measured_pressure.value,
            "memory_used_ratio": (
                None if self.memory_used_ratio is None else round(self.memory_used_ratio, 4)
            ),
            "execution_slots": self.execution_slots,
            "heavy_admission_allowed": self.heavy_admission_allowed,
            "unknown_dimensions": list(self.unknown_dimensions),
            "limiting_resource": self.limiting_resource,
            "remedy": self.remedy,
            "source": self.sample.source,
        }


class HostCapacityController:
    """Translate host observations into effective scheduler capacity.

    The controller owns no background task. Call :meth:`refresh` (or one of the
    event helpers) from admission, completion and the host's bounded busy tick.
    Pressure escalates immediately on evidence and de-escalates at most one
    level per sustained recovery window, so oscillating samples cannot flap the
    capacity vector. A capacity shrink never reclaims an active lease, because
    the scheduler only applies new capacity to future grants.
    """

    def __init__(
        self,
        *,
        policy: HostCapacityPolicy | None = None,
        sampler: HostSampler | None = None,
        clock: Callable[[], float] = time.monotonic,
        disk_path: Path | None = None,
    ) -> None:
        self._policy = policy if policy is not None else HostCapacityPolicy()
        if sampler is not None:
            self._sampler: HostSampler = sampler
        else:
            self._sampler = PlatformHostSampler(
                disk_path=disk_path if disk_path is not None else Path.cwd()
            )
        self._clock = clock
        self._sampling_task: asyncio.Task[tuple[HostSample, float]] | None = None
        self._sample: HostSample | None = None
        self._sample_taken_at: float | None = None
        self._pressure = MemoryPressure.UNKNOWN
        self._recovery_since: float | None = None
        self._latest: HostCapacitySnapshot | None = None
        self._sample_count = 0
        self._last_sample_error: str | None = None

    # -- read-only state ----------------------------------------------------

    @property
    def policy(self) -> HostCapacityPolicy:
        """The configured policy; immutable."""
        return self._policy

    @property
    def pressure(self) -> MemoryPressure:
        """Effective (post-hysteresis) pressure level."""
        return self._pressure

    @property
    def sample_count(self) -> int:
        """Number of completed sampler invocations, for diagnostics and tests."""
        return self._sample_count

    @property
    def last_sample_error(self) -> str | None:
        """Type name of the last sampler failure, or ``None``."""
        return self._last_sample_error

    @property
    def latest(self) -> HostCapacitySnapshot | None:
        """Most recent snapshot produced by :meth:`refresh` or :meth:`view`."""
        return self._latest

    def view(self) -> HostCapacitySnapshot:
        """Recompute capacity from the cached sample without sampling.

        Staleness is evaluated against the current clock, so a cached sample
        older than ``stale_after_seconds`` withholds memory capacity and heavy
        admission even before the next refresh. Pressure is not advanced here.
        """
        sample = self._sample if self._sample is not None else HostSample()
        return self._snapshot_from(sample, self._sample_taken_at, advance_pressure=False)

    # -- event-driven refresh ----------------------------------------------

    async def refresh(
        self,
        scheduler: AdmissionScheduler | None = None,
        *,
        force: bool = False,
    ) -> HostCapacitySnapshot:
        """Sample if the cache is older than the sample interval, then apply it.

        Sampling runs in a worker thread outside the event loop, and at most one
        sample is active per controller: concurrent callers share the newest
        sample instead of spawning parallel OS probes. When ``scheduler`` is
        given, the computed capacity is installed with ``set_capacity`` and
        queued deadlines are reaped with ``expire_deadlines``.
        """
        sample, taken_at = await self._ensure_sample(force=force)
        snapshot = self._snapshot_from(sample, taken_at, advance_pressure=True)
        if scheduler is not None:
            await scheduler.set_capacity(snapshot.capacity)
            await scheduler.expire_deadlines()
        return snapshot

    async def on_admission(
        self, scheduler: AdmissionScheduler | None = None
    ) -> HostCapacitySnapshot:
        """Refresh on an admission attempt, reusing a sample inside the interval."""
        return await self.refresh(scheduler)

    async def on_completion(
        self, scheduler: AdmissionScheduler | None = None
    ) -> HostCapacitySnapshot:
        """Force a fresh sample after completions, which usually freed memory."""
        return await self.refresh(scheduler, force=True)

    async def busy_tick(self, scheduler: AdmissionScheduler) -> HostCapacitySnapshot | None:
        """Refresh while leases are active or admission requests are queued.

        Return ``None`` when the scheduler has no active or queued work.
        """
        state = await scheduler.snapshot()
        if state.active_leases == 0 and state.queued == 0:
            return None
        if self._sample_is_interval_fresh():
            await scheduler.expire_deadlines()
            return self.view()
        return await self.refresh(scheduler)

    # -- sampling internals -------------------------------------------------

    def _sample_is_interval_fresh(self) -> bool:
        if self._sample is None or self._sample_taken_at is None:
            return False
        age = self._clock() - self._sample_taken_at
        return age < self._policy.sample_interval_seconds

    async def _ensure_sample(self, *, force: bool) -> tuple[HostSample, float | None]:
        if not force and self._sample_is_interval_fresh():
            assert self._sample is not None
            return self._sample, self._sample_taken_at
        sampling = self._sampling_task
        if sampling is None or sampling.done():
            sampling = asyncio.create_task(self._take_sample())
            self._sampling_task = sampling
        return await asyncio.shield(sampling)

    async def _take_sample(self) -> tuple[HostSample, float]:
        taken_at = self._clock()
        try:
            sample = await asyncio.to_thread(self._sampler.sample)
        except Exception as error:
            self._last_sample_error = type(error).__name__
            sample = HostSample(source="sample_error")
        else:
            self._last_sample_error = None
        self._sample_count += 1
        self._sample = sample
        self._sample_taken_at = taken_at
        return sample, taken_at

    # -- pressure and capacity ---------------------------------------------

    def _measure_pressure(self, sample: HostSample) -> tuple[MemoryPressure, float | None]:
        ratio: float | None = None
        if (
            sample.total_memory_bytes is not None
            and sample.available_memory_bytes is not None
            and sample.total_memory_bytes > 0
        ):
            available = min(sample.available_memory_bytes, sample.total_memory_bytes)
            ratio = 1.0 - (available / sample.total_memory_bytes)
            ratio = min(1.0, max(0.0, ratio))

        if sample.pressure is MemoryPressure.CRITICAL:
            return MemoryPressure.CRITICAL, ratio
        if sample.pressure is MemoryPressure.WARNING:
            return MemoryPressure.WARNING, ratio
        if ratio is None:
            return MemoryPressure.UNKNOWN, None
        if ratio >= self._policy.critical_pressure_ratio:
            return MemoryPressure.CRITICAL, ratio
        if ratio >= self._policy.soft_pressure_ratio:
            return MemoryPressure.WARNING, ratio
        return MemoryPressure.NORMAL, ratio

    def _update_pressure(self, measured: MemoryPressure, ratio: float | None, now: float) -> None:
        policy = self._policy
        if measured is MemoryPressure.CRITICAL:
            self._pressure = MemoryPressure.CRITICAL
            self._recovery_since = None
            return
        if measured is MemoryPressure.WARNING:
            # Escalation is immediate; a critical level never drops to warning
            # without completing a sustained recovery window.
            self._pressure = (
                MemoryPressure.CRITICAL
                if self._pressure is MemoryPressure.CRITICAL
                else MemoryPressure.WARNING
            )
            self._recovery_since = None
            return
        if measured is MemoryPressure.UNKNOWN:
            # No evidence either way: keep the effective level, drop the timer.
            self._recovery_since = None
            return

        recovered = ratio is not None and ratio < policy.recovery_ratio
        if self._pressure in (MemoryPressure.UNKNOWN, MemoryPressure.NORMAL):
            self._pressure = MemoryPressure.NORMAL
            self._recovery_since = None
            return
        if not recovered:
            self._recovery_since = None
            return
        if self._recovery_since is None:
            self._recovery_since = now
            return
        if now - self._recovery_since >= policy.recovery_hold_seconds:
            self._pressure = (
                MemoryPressure.WARNING
                if self._pressure is MemoryPressure.CRITICAL
                else MemoryPressure.NORMAL
            )
            # The next level requires its own sustained recovery window, counted
            # from this step down.
            self._recovery_since = now

    def _compute_capacity(
        self,
        sample: HostSample,
        *,
        stale: bool,
        pressure: MemoryPressure,
    ) -> tuple[ResourceVector, int, tuple[str, ...]]:
        policy = self._policy
        usable = not stale
        unknown: list[str] = []

        cpu_count = sample.cpu_count if usable else None
        if cpu_count is None:
            unknown.append("cpu_millicores")
            cpu_millicores = 0
            slots = policy.min_active_tasks
        else:
            slots = min(policy.max_active_tasks, max(policy.min_active_tasks, cpu_count))
            cpu_millicores = cpu_count * 1000
            if policy.cpu_millicores_ceiling is not None:
                cpu_millicores = min(cpu_millicores, policy.cpu_millicores_ceiling)
            load = sample.load_average_1m if usable else None
            if load is not None and load >= float(cpu_count):
                # CPU saturation: serialize rather than oversubscribe cores.
                slots = policy.min_active_tasks

        total = sample.total_memory_bytes if usable else None
        available = sample.available_memory_bytes if usable else None
        memory_bytes = 0
        if total is not None and available is not None and total > 0:
            headroom = max(
                policy.headroom_floor_bytes,
                math.ceil(total * policy.headroom_ratio),
            )
            room = min(available, total) - headroom - policy.emergency_reserve_bytes
            if policy.memory_ceiling_bytes is not None:
                room = min(room, policy.memory_ceiling_bytes)
            memory_bytes = max(0, room)
        else:
            unknown.append("memory_bytes")
            slots = min(slots, 1)

        disk_free = sample.disk_free_bytes if usable else None
        if disk_free is None:
            unknown.append("disk_bytes")
            disk_bytes = 0
        else:
            disk_bytes = max(0, disk_free - policy.disk_reserve_bytes)

        # Provider and worker concurrency come only from trusted host
        # configuration; no value is inferred from host measurements.
        provider_requests = policy.provider_request_cap
        worker_slots = policy.worker_slot_cap
        if "memory_bytes" in unknown:
            # Worker capacity needs a fresh memory measurement.
            worker_slots = 0

        if pressure is MemoryPressure.WARNING:
            slots = min(slots, 1)
            worker_slots = min(worker_slots, 1)
        if pressure is MemoryPressure.CRITICAL:
            slots = 0
            cpu_millicores = 0
            memory_bytes = 0
            disk_bytes = 0
            provider_requests = 0
            worker_slots = 0

        capacity = ResourceVector(
            execution=slots,
            memory_bytes=memory_bytes,
            cpu_millicores=cpu_millicores,
            disk_bytes=disk_bytes,
            provider_requests=provider_requests,
            worker_slots=worker_slots,
        )
        return capacity, slots, tuple(unknown)

    def _diagnose(
        self,
        *,
        pressure: MemoryPressure,
        stale: bool,
        age: float | None,
        unknown: tuple[str, ...],
        capacity: ResourceVector,
    ) -> tuple[str | None, str]:
        policy = self._policy
        recovery = f"{policy.recovery_ratio:.0%}"
        hold = f"{policy.recovery_hold_seconds:g}s"
        if stale:
            if age is None:
                return (
                    "measurement",
                    "No host sample yet; refresh capacity before any heavy admission.",
                )
            return (
                "measurement",
                f"Host sample is {age:.1f}s old (limit "
                f"{policy.stale_after_seconds:g}s); refresh before heavy admission.",
            )
        if "memory_bytes" in unknown:
            return (
                "memory_bytes",
                "Free memory is unknown on this platform; only one lightweight "
                "task is admitted until a verified sampler supplies memory data.",
            )
        if pressure is MemoryPressure.CRITICAL:
            return (
                "memory_bytes",
                f"Memory pressure is critical; release idle work and wait for "
                f"pressure below {recovery} for {hold}.",
            )
        if pressure is MemoryPressure.WARNING:
            return (
                "execution",
                f"Memory pressure is high; optional work is serialized until "
                f"pressure stays below {recovery} for {hold}.",
            )
        if capacity.execution == 0:
            return ("execution", "No execution slot is available; relieve pressure.")
        if capacity.memory_bytes == 0:
            return (
                "memory_bytes",
                "Computed memory headroom is exhausted; release work or raise the ceiling.",
            )
        return (None, "No action required.")

    def _snapshot_from(
        self,
        sample: HostSample,
        taken_at: float | None,
        *,
        advance_pressure: bool,
    ) -> HostCapacitySnapshot:
        now = self._clock()
        age = None if taken_at is None else max(0.0, now - taken_at)
        stale = age is None or age > self._policy.stale_after_seconds
        measured, ratio = self._measure_pressure(sample)
        if advance_pressure:
            self._update_pressure(measured, ratio, now)
        pressure = self._pressure
        capacity, slots, unknown = self._compute_capacity(sample, stale=stale, pressure=pressure)
        limiting_resource, remedy = self._diagnose(
            pressure=pressure,
            stale=stale,
            age=age,
            unknown=unknown,
            capacity=capacity,
        )
        heavy_allowed = (
            not stale
            and pressure is MemoryPressure.NORMAL
            and capacity.memory_bytes > 0
            and "memory_bytes" not in unknown
        )
        snapshot = HostCapacitySnapshot(
            capacity=capacity,
            sample=sample,
            age_seconds=age,
            stale=stale,
            pressure=pressure,
            measured_pressure=measured,
            memory_used_ratio=ratio,
            execution_slots=slots,
            heavy_admission_allowed=heavy_allowed,
            unknown_dimensions=unknown,
            limiting_resource=limiting_resource,
            remedy=remedy,
        )
        self._latest = snapshot
        return snapshot
