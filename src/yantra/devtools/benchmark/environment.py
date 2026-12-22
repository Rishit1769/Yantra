"""Host/environment record for reproducible benchmark runs.

Every record carries the fields the approved protocol asks to pin: OS/build,
architecture, Python, CPU count/quota, RAM, disk type when detectable, git
commit, lockfile digest, config and fixture digests, enabled optional extras,
and a coarse background-load snapshot. Detection never raises: unavailable
values are recorded as ``None``.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def canonical_digest(value: object) -> str:
    """Return the SHA-256 hex digest of canonical JSON for ``value``."""
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


def _git(args: list[str], root: Path) -> str | None:
    if shutil.which("git") is None:
        return None
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    value = completed.stdout.strip()
    return value or None


def _memory_total_bytes() -> int | None:
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", wintypes.DWORD),
                    ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MemoryStatusEx()
            status.dwLength = ctypes.sizeof(MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullTotalPhys)
        except Exception:
            return None
        return None
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        pages = os.sysconf("SC_PHYS_PAGES")
        if page_size > 0 and pages > 0:
            return int(page_size) * int(pages)
    except (ValueError, OSError, AttributeError):
        pass
    try:
        if sys.platform == "darwin":
            completed = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if completed.returncode == 0 and completed.stdout.strip().isdigit():
                return int(completed.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _memory_available_bytes() -> int | None:
    if sys.platform == "win32":
        return None
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        pages = os.sysconf("SC_AVPHYS_PAGES")
        if page_size > 0 and pages > 0:
            return int(page_size) * int(pages)
    except (ValueError, OSError, AttributeError):
        return None
    return None


def _cpu_affinity_count() -> int | None:
    get_affinity = getattr(os, "sched_getaffinity", None)
    if get_affinity is None:
        return None
    try:
        return len(get_affinity(0))
    except OSError:
        return None


def _cpu_quota_cpus() -> float | None:
    """Return a cgroup CPU quota expressed in logical CPUs, when detectable."""
    if platform.system() != "Linux":
        return None
    candidates: list[tuple[Path, Path]] = [
        (Path("/sys/fs/cgroup/cpu.max"), Path("/dev/null")),
        (Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us"), Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")),
    ]
    try:
        cpu_max = candidates[0][0]
        if cpu_max.exists():
            fields = cpu_max.read_text(encoding="ascii", errors="replace").split()
            if len(fields) >= 2 and fields[0] != "max":
                quota = float(fields[0])
                period = float(fields[1])
                if quota > 0 and period > 0:
                    return quota / period
        quota_path, period_path = candidates[1]
        if quota_path.exists() and period_path.exists():
            quota = float(quota_path.read_text(encoding="ascii").strip())
            period = float(period_path.read_text(encoding="ascii").strip())
            if quota > 0 and period > 0:
                return quota / period
    except (OSError, ValueError):
        return None
    return None


def _memory_pressure() -> dict[str, str] | None:
    if platform.system() != "Linux":
        return None
    path = Path("/proc/pressure/memory")
    try:
        text = path.read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    values: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in {"some", "full"}:
            values[parts[0]] = parts[1]
    return values or None


def _disk_type() -> str | None:
    """Detect SSD/HDD for the filesystem holding the repository when possible."""
    if platform.system() == "Darwin":
        if shutil.which("diskutil") is None:
            return None
        try:
            completed = subprocess.run(
                ["diskutil", "info", str(_repo_root())],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if completed.returncode != 0:
            return None
        for line in completed.stdout.splitlines():
            if line.strip().startswith("Solid State:"):
                value = line.split(":", 1)[1].strip().lower()
                if value in {"yes", "no"}:
                    return "ssd" if value == "yes" else "hdd"
        return None
    if platform.system() == "Linux":
        try:
            root = str(_repo_root())
            best_mount = ""
            best_source = ""
            for line in Path("/proc/self/mountinfo").read_text().splitlines():
                left, _, right = line.partition(" - ")
                left_fields = left.split()
                right_fields = right.split()
                if len(left_fields) < 5 or len(right_fields) < 2:
                    continue
                mount = left_fields[4]
                source = right_fields[1]
                if (root == mount or root.startswith(mount.rstrip("/") + "/")) and len(
                    mount
                ) >= len(best_mount):
                    best_mount = mount
                    best_source = source
            if not best_source.startswith("/dev/"):
                return None
            name = Path(best_source).name
            sys_block = Path("/sys/block")
            while name:
                rotational = sys_block / name / "queue" / "rotational"
                if rotational.exists():
                    flag = rotational.read_text().strip()
                    if flag == "0":
                        return "ssd"
                    if flag == "1":
                        return "hdd"
                    return None
                stripped = name.rstrip("0123456789")
                if stripped == name:
                    break
                name = stripped
        except OSError:
            return None
    return None


def _enabled_extras() -> list[str]:
    extras: dict[str, tuple[str, ...]] = {
        "credentials": ("keyring",),
        "broker": ("fastapi", "cryptography"),
        "remote": ("websockets", "cryptography"),
        "relay": ("fastapi", "cryptography"),
    }
    enabled: list[str] = []
    for name, modules in extras.items():
        if all(importlib.util.find_spec(module) is not None for module in modules):
            enabled.append(name)
    return enabled


def _load_average() -> list[float] | None:
    try:
        if hasattr(os, "getloadavg"):
            return [round(value, 4) for value in os.getloadavg()]
    except OSError:
        return None
    return None


def environment_record(
    *,
    config: Mapping[str, object] | None = None,
    fixture: object | None = None,
    repo_root: Path | None = None,
) -> dict[str, object]:
    """Build the stable environment record embedded in every summary."""
    root = repo_root if repo_root is not None else _repo_root()
    lockfile = root / "uv.lock"
    os_build = platform.version()
    if platform.system() == "Darwin":
        mac_version = platform.mac_ver()[0]
        if mac_version:
            os_build = f"{os_build} (macOS {mac_version})"
    return {
        "schema_version": 1,
        "collected_at": datetime.now(UTC).isoformat(),
        "os": platform.system(),
        "os_release": platform.release(),
        "os_build": os_build,
        "platform": platform.platform(),
        "architecture": platform.machine(),
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "python_executable": sys.executable,
        "cpu_count_logical": os.cpu_count(),
        "cpu_count_affinity": _cpu_affinity_count(),
        "cpu_quota_cpus": _cpu_quota_cpus(),
        "memory_total_bytes": _memory_total_bytes(),
        "memory_available_bytes": _memory_available_bytes(),
        "memory_pressure": _memory_pressure(),
        "disk_type": _disk_type(),
        "git_commit": _git(["rev-parse", "HEAD"], root),
        "git_branch": _git(["rev-parse", "--abbrev-ref", "HEAD"], root),
        "lockfile_path": "uv.lock" if lockfile.exists() else None,
        "lockfile_sha256": _sha256_file(lockfile) if lockfile.exists() else None,
        "config_digest": canonical_digest(dict(config)) if config is not None else None,
        "fixture_digest": canonical_digest(fixture) if fixture is not None else None,
        "enabled_extras": _enabled_extras(),
        "psutil_available": importlib.util.find_spec("psutil") is not None,
        "background_load_average": _load_average(),
        "background_workload": ("shared host; no background workload injected by the harness"),
    }
