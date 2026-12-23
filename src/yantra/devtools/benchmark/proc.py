"""Cross-platform process-tree resource sampling with stdlib fallbacks.

Linux reads ``/proc`` (including ``smaps_rollup`` for PSS/private bytes).
macOS uses ``ps -axo``. Windows uses ``CreateToolhelp32Snapshot`` plus
``GetProcessMemoryInfo``/``GetProcessTimes`` through ctypes. When a metric is
not available on the current platform it is reported as ``None``; it is never
estimated or defaulted to zero.
"""

from __future__ import annotations

import os
import platform
import re
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path


@dataclass(slots=True, frozen=True)
class ProcessSample:
    root_pid: int
    pids: tuple[int, ...]
    root_rss_bytes: int | None
    tree_rss_bytes: int | None
    root_pss_bytes: int | None
    tree_pss_bytes: int | None
    root_private_bytes: int | None
    tree_private_bytes: int | None
    cpu_time_seconds: float | None
    sampling_seconds: float
    source: str


@dataclass(slots=True, frozen=True)
class _ProcInfo:
    pid: int
    ppid: int
    rss_bytes: int | None
    pss_bytes: int | None = None
    private_bytes: int | None = None
    cpu_time_seconds: float | None = None


def _tree_pids(snapshot: dict[int, _ProcInfo], root_pid: int) -> tuple[int, ...]:
    if root_pid not in snapshot:
        return ()
    children: dict[int, list[int]] = {}
    for pid, info in snapshot.items():
        children.setdefault(info.ppid, []).append(pid)
    ordered: list[int] = []
    stack = [root_pid]
    seen: set[int] = set()
    while stack:
        pid = stack.pop()
        if pid in seen or pid not in snapshot:
            continue
        seen.add(pid)
        ordered.append(pid)
        stack.extend(children.get(pid, ()))
    return tuple(ordered)


def _aggregate(
    snapshot: dict[int, _ProcInfo],
    root_pid: int,
    *,
    sampling_seconds: float,
    source: str,
) -> ProcessSample:
    pids = _tree_pids(snapshot, root_pid)
    if not pids:
        return ProcessSample(
            root_pid=root_pid,
            pids=(),
            root_rss_bytes=None,
            tree_rss_bytes=None,
            root_pss_bytes=None,
            tree_pss_bytes=None,
            root_private_bytes=None,
            tree_private_bytes=None,
            cpu_time_seconds=None,
            sampling_seconds=sampling_seconds,
            source=source,
        )
    infos = [snapshot[pid] for pid in pids]
    root = snapshot[root_pid]
    root_rss = root.rss_bytes
    rss_values = [info.rss_bytes for info in infos if info.rss_bytes is not None]
    tree_rss = sum(rss_values) if rss_values else None
    pss_values = [info.pss_bytes for info in infos if info.pss_bytes is not None]
    tree_pss = sum(pss_values) if pss_values else None
    private_values = [info.private_bytes for info in infos if info.private_bytes is not None]
    tree_private = sum(private_values) if private_values else None
    cpu_values = [info.cpu_time_seconds for info in infos if info.cpu_time_seconds is not None]
    cpu = sum(cpu_values) if cpu_values else None
    return ProcessSample(
        root_pid=root_pid,
        pids=pids,
        root_rss_bytes=root_rss,
        tree_rss_bytes=tree_rss,
        root_pss_bytes=root.pss_bytes,
        tree_pss_bytes=tree_pss,
        root_private_bytes=root.private_bytes,
        tree_private_bytes=tree_private,
        cpu_time_seconds=cpu,
        sampling_seconds=sampling_seconds,
        source=source,
    )


def _linux_smaps(pid: int) -> tuple[int | None, int | None]:
    try:
        text = Path(f"/proc/{pid}/smaps_rollup").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None, None
    pss: int | None = None
    private: int | None = None
    private_total = 0
    private_any = False
    for line in text.splitlines():
        if line.startswith("Pss:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                pss = int(parts[1]) * 1024
        elif line.startswith(("Private_Clean:", "Private_Dirty:")):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                private_total += int(parts[1]) * 1024
                private_any = True
    if private_any:
        private = private_total
    return pss, private


def _linux_snapshot() -> dict[int, _ProcInfo]:
    if sys.platform == "win32":
        return {}
    page_size = os.sysconf("SC_PAGE_SIZE")
    ticks = os.sysconf("SC_CLK_TCK")
    snapshot: dict[int, _ProcInfo] = {}
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return snapshot
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
        except OSError:
            continue
        end = text.rfind(")")
        if end < 0:
            continue
        parts = text[end + 2 :].split()
        if len(parts) < 22:
            continue
        try:
            ppid = int(parts[1])
            cpu = (int(parts[11]) + int(parts[12])) / float(ticks)
            rss = int(parts[21]) * page_size
        except ValueError:
            continue
        snapshot[pid] = _ProcInfo(pid=pid, ppid=ppid, rss_bytes=rss, cpu_time_seconds=cpu)
    return snapshot


def _parse_ps_time(text: str) -> float | None:
    raw = text.strip()
    if not raw:
        return None
    days = 0
    if "-" in raw:
        day_part, raw = raw.split("-", 1)
        try:
            days = int(day_part)
        except ValueError:
            return None
    fields = raw.split(":")
    try:
        numbers = [float(field) for field in fields]
    except ValueError:
        return None
    if len(numbers) == 2:
        minutes, seconds = numbers
        hours = 0.0
    elif len(numbers) == 3:
        hours, minutes, seconds = numbers
    else:
        return None
    return days * 86400.0 + hours * 3600.0 + minutes * 60.0 + seconds


def _darwin_snapshot() -> dict[int, _ProcInfo]:
    try:
        completed = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,rss=,time="],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if completed.returncode != 0:
        return {}
    snapshot: dict[int, _ProcInfo] = {}
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) != 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            rss = int(parts[2]) * 1024
        except ValueError:
            continue
        cpu = _parse_ps_time(parts[3])
        snapshot[pid] = _ProcInfo(pid=pid, ppid=ppid, rss_bytes=rss, cpu_time_seconds=cpu)
    return snapshot


def _windows_snapshot() -> dict[int, _ProcInfo]:
    if sys.platform != "win32":
        return {}
    try:
        import ctypes
        from ctypes import wintypes

        class ProcessEntry32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        class ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t),
            ]

        class FileTime(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        snapshot_handle = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
        if snapshot_handle in (None, ctypes.c_void_p(-1).value):
            return {}
        entries: dict[int, tuple[int, int | None, int | None, float | None]] = {}
        try:
            entry = ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(ProcessEntry32W)
            ok = kernel32.Process32FirstW(snapshot_handle, ctypes.byref(entry))
            while ok:
                pid = int(entry.th32ProcessID)
                ppid = int(entry.th32ParentProcessID)
                rss: int | None = None
                private: int | None = None
                cpu: float | None = None
                handle = kernel32.OpenProcess(0x1000 | 0x10, False, pid)
                if handle:
                    try:
                        counters = ProcessMemoryCounters()
                        counters.cb = ctypes.sizeof(ProcessMemoryCounters)
                        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                            rss = int(counters.WorkingSetSize)
                            private = int(counters.PrivateUsage)
                        created = FileTime()
                        exited = FileTime()
                        kernel = FileTime()
                        user = FileTime()
                        if kernel32.GetProcessTimes(
                            handle,
                            ctypes.byref(created),
                            ctypes.byref(exited),
                            ctypes.byref(kernel),
                            ctypes.byref(user),
                        ):
                            ticks = (
                                (int(kernel.dwHighDateTime) << 32) | int(kernel.dwLowDateTime)
                            ) + ((int(user.dwHighDateTime) << 32) | int(user.dwLowDateTime))
                            cpu = ticks / 10_000_000.0
                    finally:
                        kernel32.CloseHandle(handle)
                entries[pid] = (ppid, rss, private, cpu)
                ok = kernel32.Process32NextW(snapshot_handle, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snapshot_handle)
        return {
            pid: _ProcInfo(
                pid=pid,
                ppid=values[0],
                rss_bytes=values[1],
                private_bytes=values[2],
                cpu_time_seconds=values[3],
            )
            for pid, values in entries.items()
        }
    except Exception:
        return {}


def sample_process_tree(root_pid: int) -> ProcessSample:
    """Sample the root process and all of its descendants once."""
    started = time.perf_counter()
    if os.name == "nt" or platform.system() == "Windows":
        snapshot = _windows_snapshot()
        source = "windows:toolhelp+GetProcessMemoryInfo"
        elapsed = time.perf_counter() - started
        return _aggregate(snapshot, root_pid, sampling_seconds=elapsed, source=source)
    if platform.system() == "Darwin":
        snapshot = _darwin_snapshot()
        source = "darwin:ps"
        elapsed = time.perf_counter() - started
        return _aggregate(snapshot, root_pid, sampling_seconds=elapsed, source=source)
    snapshot = _linux_snapshot()
    tree = _tree_pids(snapshot, root_pid)
    for pid in tree:
        pss, private = _linux_smaps(pid)
        if pss is not None or private is not None:
            snapshot[pid] = replace(snapshot[pid], pss_bytes=pss, private_bytes=private)
    source = "linux:/proc"
    elapsed = time.perf_counter() - started
    return _aggregate(snapshot, root_pid, sampling_seconds=elapsed, source=source)


def tree_has_descendant(sample: ProcessSample, child_pid: int) -> bool:
    """Return whether ``child_pid`` was observed in the sampled tree."""
    return child_pid in sample.pids


_PS_PID_LINE = re.compile(r"^\s*\d+\s+\d+\s+\d+\s+")
