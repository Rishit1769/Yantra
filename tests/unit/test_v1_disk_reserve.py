"""Focused tests for the P05 emergency disk reserve lifecycle.

Every fixture works inside pytest's temporary directory. Disk pressure is
injected through a scripted probe; failures are injected through the module's
private seams. No host-wide stress, real user database or arbitrary path
removal is involved.
"""

from __future__ import annotations

import os
import stat as stat_module
from pathlib import Path

import pytest

import yantra.storage.disk_reserve as reserve_module
from yantra.storage.disk_reserve import (
    MIB,
    AdmissionReason,
    DiskPressure,
    DiskReserve,
    DiskReserveChangedError,
    DiskReserveInsufficientSpaceError,
    DiskReserveInvalidRequestError,
    DiskReservePathRejectedError,
    DiskReservePolicy,
    DiskReserveStateError,
    DiskReserveUnprovenAllocationError,
    ReserveState,
    SpaceSample,
    default_space_probe,
)

RESERVE = 512 * 1024
CHUNK = 64 * 1024
MARGIN = 1 * MIB
AMPLE = 64 * MIB


def _policy(**overrides: int) -> DiskReservePolicy:
    values: dict[str, object] = {
        "reserve_bytes": RESERVE,
        "safety_margin_bytes": MARGIN,
        "write_chunk_bytes": CHUNK,
        "max_demand_bytes": 4 * MIB,
    }
    values.update(overrides)
    return DiskReservePolicy(**values)  # pyright: ignore[reportArgumentType]


class ScriptedProbe:
    """Return scripted free-space samples in order, repeating the last one."""

    def __init__(self, *samples: SpaceSample) -> None:
        self._samples = list(samples)
        self.calls = 0

    def __call__(self, path: str) -> SpaceSample:
        del path
        index = min(self.calls, len(self._samples) - 1)
        self.calls += 1
        return self._samples[index]


def _device(path: Path) -> int:
    return int(os.stat(path).st_dev)


def _reserve_path(directory: Path, policy: DiskReservePolicy | None = None) -> Path:
    return directory / (policy or _policy()).file_name


def _entries(directory: Path) -> set[str]:
    return {entry.name for entry in directory.iterdir()}


def test_allocates_real_bytes_and_proves_allocation(tmp_path: Path) -> None:
    policy = _policy()
    probe = ScriptedProbe(SpaceSample(AMPLE, _device(tmp_path)))
    reserve = DiskReserve.open(tmp_path, policy=policy, probe=probe)
    try:
        evidence = reserve.evidence
        assert reserve.state is ReserveState.READY
        assert evidence.requested_bytes == RESERVE
        assert evidence.size_bytes == RESERVE
        assert evidence.allocated_bytes >= RESERVE
        assert evidence.device == _device(tmp_path)
        assert evidence.directory_device == _device(tmp_path)
        assert evidence.file_fsynced
        assert evidence.directory_fsynced
        stored = _reserve_path(tmp_path).stat()
        assert stat_module.S_ISREG(stored.st_mode)
        assert stored.st_size == RESERVE
        assert stored.st_ino == evidence.inode
        # The reserve is the only file this module creates in the trusted root.
        assert _entries(tmp_path) == {policy.file_name}
    finally:
        reserve.close()
    assert _entries(tmp_path) == set()


def test_writes_are_bounded_chunks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    real_write = os.write

    def counting_write(fd: int, data: bytes) -> int:
        calls.append(len(data))
        return real_write(fd, data)

    monkeypatch.setattr(reserve_module, "_write", counting_write)
    reserve = DiskReserve.open(
        tmp_path, policy=_policy(), probe=ScriptedProbe(SpaceSample(AMPLE, _device(tmp_path)))
    )
    try:
        assert sum(calls) == RESERVE
        assert len(calls) == RESERVE // CHUNK
        assert max(calls) <= CHUNK
    finally:
        reserve.close()


def test_denies_open_when_free_space_is_below_reserve(tmp_path: Path) -> None:
    with pytest.raises(DiskReserveInsufficientSpaceError):
        DiskReserve.open(
            tmp_path,
            policy=_policy(),
            probe=ScriptedProbe(SpaceSample(RESERVE - 1, _device(tmp_path))),
        )
    assert _entries(tmp_path) == set()


def test_denies_open_when_allocation_evidence_is_sparse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_allocated_bytes(descriptor: int, observed: os.stat_result) -> int:
        del descriptor, observed
        return 0

    monkeypatch.setattr(reserve_module, "_allocated_bytes", no_allocated_bytes)
    with pytest.raises(DiskReserveUnprovenAllocationError):
        DiskReserve.open(
            tmp_path,
            policy=_policy(),
            probe=ScriptedProbe(SpaceSample(AMPLE, _device(tmp_path))),
        )
    assert _entries(tmp_path) == set()


def test_failed_fsync_fails_closed_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_fsync(fd: int) -> None:
        del fd
        raise OSError(5, "injected fsync failure")

    monkeypatch.setattr(reserve_module, "_fsync", failing_fsync)
    with pytest.raises(DiskReserveUnprovenAllocationError):
        DiskReserve.open(
            tmp_path,
            policy=_policy(),
            probe=ScriptedProbe(SpaceSample(AMPLE, _device(tmp_path))),
        )
    assert _entries(tmp_path) == set()


def test_enospc_during_allocation_is_reported_truthfully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_write = os.write
    calls = 0

    def pressure_write(fd: int, data: bytes) -> int:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise OSError(28, "injected ENOSPC")
        return real_write(fd, data)

    monkeypatch.setattr(reserve_module, "_write", pressure_write)
    with pytest.raises(DiskReserveInsufficientSpaceError):
        DiskReserve.open(
            tmp_path,
            policy=_policy(),
            probe=ScriptedProbe(SpaceSample(AMPLE, _device(tmp_path))),
        )
    assert _entries(tmp_path) == set()


def test_release_once_is_guarded_until_safely_recreated(tmp_path: Path) -> None:
    policy = _policy()
    probe = ScriptedProbe(SpaceSample(AMPLE, _device(tmp_path)))
    reserve = DiskReserve.open(tmp_path, policy=policy, probe=probe)
    try:
        decision = reserve.admit(MIB)
        assert decision.admitted
        assert decision.reason is AdmissionReason.ADMITTED
        assert decision.required_bytes == MIB + policy.safety_margin_bytes + policy.reserve_bytes

        release = reserve.release_once()
        assert release.file_removed
        assert release.released_bytes == RESERVE
        assert reserve.state is ReserveState.RELEASED
        assert reserve.release_count == 1
        assert _entries(tmp_path) == set()

        with pytest.raises(DiskReserveStateError):
            reserve.release_once()

        denied = reserve.admit(MIB)
        assert not denied.admitted
        assert denied.reason is AdmissionReason.RESERVE_RELEASED
        assert denied.state is ReserveState.RELEASED

        evidence = reserve.recreate()
        assert reserve.state is ReserveState.READY
        assert evidence.allocated_bytes >= RESERVE
        assert reserve.admit(MIB).admitted

        # A later pressure event permits exactly one more release.
        assert reserve.release_once().file_removed
        assert reserve.release_count == 2
        assert not reserve.admit(MIB).admitted
        reserve.recreate()
        assert reserve.state is ReserveState.READY
    finally:
        reserve.close()


def test_failed_recreation_keeps_the_reserve_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reserve = DiskReserve.open(
        tmp_path, policy=_policy(), probe=ScriptedProbe(SpaceSample(AMPLE, _device(tmp_path)))
    )
    try:
        reserve.release_once()

        def failing_fsync(fd: int) -> None:
            del fd
            raise OSError(5, "injected fsync failure")

        monkeypatch.setattr(reserve_module, "_fsync", failing_fsync)
        with pytest.raises(DiskReserveUnprovenAllocationError):
            reserve.recreate()
        assert reserve.state is ReserveState.RELEASED
        assert _entries(tmp_path) == set()
        denied = reserve.admit(1)
        assert not denied.admitted
        assert denied.reason is AdmissionReason.RESERVE_RELEASED

        monkeypatch.undo()
        evidence = reserve.recreate()
        assert evidence.allocated_bytes >= RESERVE
        assert reserve.admit(1).admitted
    finally:
        reserve.close()


def test_admission_charges_demand_margin_and_reserve(tmp_path: Path) -> None:
    policy = _policy()
    demand = MIB
    required = demand + policy.safety_margin_bytes + policy.reserve_bytes
    device = _device(tmp_path)
    probe = ScriptedProbe(
        SpaceSample(AMPLE, device),
        SpaceSample(required, device),
        SpaceSample(required - 1, device),
    )
    reserve = DiskReserve.open(tmp_path, policy=policy, probe=probe)
    try:
        exact = reserve.admit(demand)
        assert exact.admitted
        assert exact.required_bytes == required
        assert exact.free_after_demand_bytes == required - demand

        short = reserve.admit(demand)
        assert not short.admitted
        assert short.reason is AdmissionReason.INSUFFICIENT_HEADROOM
        assert short.free_bytes == required - 1
        # Pressure classifies absolute free space, independently of the demand.
        assert short.pressure is DiskPressure.NORMAL
    finally:
        reserve.close()


def test_admission_rejects_unbounded_demand(tmp_path: Path) -> None:
    reserve = DiskReserve.open(
        tmp_path, policy=_policy(), probe=ScriptedProbe(SpaceSample(AMPLE, _device(tmp_path)))
    )
    try:
        with pytest.raises(DiskReserveInvalidRequestError):
            reserve.admit(4 * MIB + 1)
        with pytest.raises(DiskReserveInvalidRequestError):
            reserve.admit(-1)
    finally:
        reserve.close()


def test_admission_fails_closed_when_probe_is_unavailable(tmp_path: Path) -> None:
    device = _device(tmp_path)
    calls = 0

    def flaky_probe(path: str) -> SpaceSample:
        nonlocal calls
        del path
        calls += 1
        if calls == 1:
            return SpaceSample(AMPLE, device)
        raise OSError(5, "injected stat failure")

    reserve = DiskReserve.open(tmp_path, policy=_policy(), probe=flaky_probe)
    try:
        denied = reserve.admit(MIB)
        assert not denied.admitted
        assert denied.reason is AdmissionReason.PROBE_UNAVAILABLE
        assert denied.free_bytes is None
        assert reserve.pressure() is DiskPressure.UNKNOWN
    finally:
        reserve.close()


def test_admission_rejects_a_probe_from_another_volume(tmp_path: Path) -> None:
    device = _device(tmp_path)
    probe = ScriptedProbe(SpaceSample(AMPLE, device), SpaceSample(AMPLE, device + 1))
    reserve = DiskReserve.open(tmp_path, policy=_policy(), probe=probe)
    try:
        denied = reserve.admit(MIB)
        assert not denied.admitted
        assert denied.reason is AdmissionReason.VOLUME_CHANGED
    finally:
        reserve.close()


def test_rejects_relative_directory(tmp_path: Path) -> None:
    with pytest.raises(DiskReservePathRejectedError):
        DiskReserve.open("relative/store", policy=_policy())


def test_rejects_symlinked_directory(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    link = tmp_path / "link"
    link.symlink_to(store, target_is_directory=True)
    with pytest.raises(DiskReservePathRejectedError):
        DiskReserve.open(link, policy=_policy())
    assert _entries(store) == set()


def test_rejects_symlinked_reserve_path_without_touching_its_target(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"must survive")
    policy = _policy()
    (store / policy.file_name).symlink_to(outside)
    with pytest.raises(DiskReservePathRejectedError):
        DiskReserve.open(
            store, policy=policy, probe=ScriptedProbe(SpaceSample(AMPLE, _device(store)))
        )
    assert outside.read_bytes() == b"must survive"
    assert _entries(store) == {policy.file_name}


def test_rejects_directory_on_a_different_volume_from_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    store.mkdir()
    volume = tmp_path / "volume"
    volume.mkdir()
    real_stat = os.stat

    def shifted_stat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        observed = real_stat(path, *args, **kwargs)  # pyright: ignore[reportArgumentType]
        if str(path) == str(volume):
            values = list(observed)
            values[2] += 1  # st_dev
            return os.stat_result(values)
        return observed

    monkeypatch.setattr(reserve_module, "_stat", shifted_stat)
    with pytest.raises(DiskReservePathRejectedError):
        DiskReserve.open(
            store,
            policy=_policy(),
            expected_volume_of=volume,
            probe=ScriptedProbe(SpaceSample(AMPLE, _device(store))),
        )
    assert _entries(store) == set()


def test_release_refuses_a_replaced_reserve_file(tmp_path: Path) -> None:
    reserve = DiskReserve.open(
        tmp_path, policy=_policy(), probe=ScriptedProbe(SpaceSample(AMPLE, _device(tmp_path)))
    )
    replacement = tmp_path / "replacement.tmp"
    replacement.write_bytes(b"foreign")
    reserve_path = _reserve_path(tmp_path)
    os.replace(replacement, reserve_path)
    try:
        with pytest.raises(DiskReserveChangedError):
            reserve.release_once()
        assert reserve_path.exists()
        assert reserve_path.read_bytes() == b"foreign"
        assert reserve.state is ReserveState.READY
    finally:
        os.unlink(reserve_path)


def test_close_is_idempotent_and_denies_further_writes(tmp_path: Path) -> None:
    reserve = DiskReserve.open(
        tmp_path, policy=_policy(), probe=ScriptedProbe(SpaceSample(AMPLE, _device(tmp_path)))
    )
    reserve.close()
    assert reserve.state is ReserveState.CLOSED
    assert _entries(tmp_path) == set()
    reserve.close()
    denied = reserve.admit(MIB)
    assert not denied.admitted
    assert denied.reason is AdmissionReason.RESERVE_CLOSED
    with pytest.raises(DiskReserveStateError):
        reserve.release_once()


def test_policy_rejects_unsafe_filename_and_bounds() -> None:
    with pytest.raises(DiskReserveInvalidRequestError):
        DiskReservePolicy(file_name="../escape")
    with pytest.raises(DiskReserveInvalidRequestError):
        DiskReservePolicy(reserve_bytes=0)
    with pytest.raises(DiskReserveInvalidRequestError):
        DiskReservePolicy(reserve_bytes=1024, write_chunk_bytes=2048)
    with pytest.raises(DiskReserveInvalidRequestError):
        DiskReservePolicy(max_demand_bytes=0)


@pytest.mark.skipif(not hasattr(os, "statvfs"), reason="statvfs is unavailable on this host")
def test_default_probe_reads_free_space_and_device(tmp_path: Path) -> None:
    sample = default_space_probe(str(tmp_path))
    assert sample.available_bytes > 0
    assert sample.device == _device(tmp_path)


@pytest.mark.parametrize("damage", ["remove", "truncate"])
def test_admission_denies_when_reserve_is_no_longer_allocated(tmp_path: Path, damage: str) -> None:
    reserve = DiskReserve.open(
        tmp_path,
        policy=_policy(),
        probe=ScriptedProbe(SpaceSample(AMPLE, _device(tmp_path))),
    )
    path = _reserve_path(tmp_path)
    try:
        if damage == "remove":
            path.unlink()
        else:
            path.write_bytes(b"")
        decision = reserve.admit(1)
        assert not decision.admitted
        assert decision.reason is AdmissionReason.RESERVE_UNPROVEN
    finally:
        reserve.close()
