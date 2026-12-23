#!/usr/bin/env python3
"""Reproducible, toolkit-neutral desktop shell benchmark harness.

Measures a candidate shell command without judging or ranking it:

* cold and warm startup latency to readiness,
* idle and active process-tree resident set size sampled over a window
  (default 300 seconds, configurable),
* bundle size of a given path.

Output is JSON only. Nothing in the output claims a benchmark "result" or
selects a toolkit. If ``psutil`` is not installed (it is not a YANTRA
dependency), stdlib-only platform fallbacks are used and any metric that
cannot be measured is reported as ``null``.

The harness parses its optional ``--self-test`` mode with a Python subprocess
as the candidate; the unit test suite never benchmarks a real desktop shell.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
DEFAULT_DURATION_SECONDS = 300.0
DEFAULT_INTERVAL_SECONDS = 1.0


def _process_tree_rss_bytes(root_pid: int) -> int | None:
    """Return summed RSS bytes for root_pid and its descendants, or None."""
    try:
        import psutil  # type: ignore[import-not-found]
    except Exception:
        psutil = None
    if psutil is not None:
        try:
            process = psutil.Process(root_pid)
            total = process.memory_info().rss
            for child in process.children(recursive=True):
                try:
                    total += child.memory_info().rss
                except Exception:
                    continue
            return int(total)
        except Exception:
            return None
    if platform.system() == "Windows":
        return _windows_tree_rss_bytes(root_pid)
    if Path("/proc/self/status").exists():
        proc_total = _proc_tree_rss_bytes(root_pid)
        if proc_total is not None:
            return proc_total
    return _posix_tree_rss_bytes(root_pid)


def _proc_tree_rss_bytes(root_pid: int) -> int | None:
    """Linux fallback reading /proc directly, so procps is not required."""
    parent_of: dict[int, int] = {}
    rss_kib: dict[int, int] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            text = (entry / "status").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        ppid = 0
        rss = 0
        for line in text.splitlines():
            if line.startswith("PPid:"):
                ppid = int(line.split()[1])
            elif line.startswith("VmRSS:"):
                rss = int(line.split()[1])
        parent_of[int(entry.name)] = ppid
        rss_kib[int(entry.name)] = rss
    if root_pid not in rss_kib:
        return None
    children: dict[int, list[int]] = {}
    for pid, ppid in parent_of.items():
        children.setdefault(ppid, []).append(pid)
    total_kib = 0
    stack = [root_pid]
    visited: set[int] = set()
    while stack:
        pid = stack.pop()
        if pid in visited:
            continue
        visited.add(pid)
        total_kib += rss_kib.get(pid, 0)
        stack.extend(children.get(pid, ()))
    return total_kib * 1024


def _posix_tree_rss_bytes(root_pid: int) -> int | None:
    try:
        completed = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,rss="],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    parent_of: dict[int, int] = {}
    rss_kib: dict[int, int] = {}
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            rss = int(parts[2])
        except ValueError:
            continue
        parent_of[pid] = ppid
        rss_kib[pid] = rss
    if root_pid not in rss_kib:
        return None
    children: dict[int, list[int]] = {}
    for pid, ppid in parent_of.items():
        children.setdefault(ppid, []).append(pid)
    total_kib = 0
    stack = [root_pid]
    visited: set[int] = set()
    while stack:
        pid = stack.pop()
        if pid in visited:
            continue
        visited.add(pid)
        total_kib += rss_kib.get(pid, 0)
        stack.extend(children.get(pid, ()))
    return total_kib * 1024


def _windows_tree_rss_bytes(root_pid: int) -> int | None:
    # Prefer the in-process sampler: launching PowerShell per sample can outlast
    # the measurement window and leave no samples at all.
    try:
        from yantra.devtools.benchmark.proc import sample_process_tree
    except ImportError:
        pass  # standalone copy of this script
    else:
        return sample_process_tree(root_pid).tree_rss_bytes
    script = (
        "Get-CimInstance Win32_Process | "
        "Select-Object ProcessId,ParentProcessId,WorkingSetSize | "
        "ConvertTo-Json -Compress"
    )
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0 or not completed.stdout.strip():
        return None
    try:
        parsed = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return None
    entries = parsed if isinstance(parsed, list) else [parsed]
    parent_of: dict[int, int] = {}
    rss: dict[int, int] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        try:
            pid = int(entry["ProcessId"])
            ppid = int(entry["ParentProcessId"])
            working = int(entry["WorkingSetSize"])
        except (KeyError, TypeError, ValueError):
            continue
        parent_of[pid] = ppid
        rss[pid] = working
    if root_pid not in rss:
        return None
    children: dict[int, list[int]] = {}
    for pid, ppid in parent_of.items():
        children.setdefault(ppid, []).append(pid)
    total = 0
    stack = [root_pid]
    visited: set[int] = set()
    while stack:
        pid = stack.pop()
        if pid in visited:
            continue
        visited.add(pid)
        total += rss.get(pid, 0)
        stack.extend(children.get(pid, ()))
    return total


def _split_command(command: str) -> list[str]:
    lexer = shlex.shlex(command, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if os.name == "nt":
        lexer.escape = ""  # backslashes are path separators, not escapes
    return list(lexer)


def _terminate(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            process.terminate()
        else:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            process.terminate()
        except OSError:
            pass
    try:
        process.wait(timeout=5)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name == "nt":
            process.kill()
        else:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _measure_startup(
    command: Sequence[str],
    *,
    ready_output: str | None,
    startup_timeout: float,
) -> tuple[float | None, subprocess.Popen[str] | None, str | None]:
    """Spawn the candidate and measure seconds until readiness.

    Readiness is the first time the process is alive and either the requested
    ready marker appeared on stdout or (when no marker is given) one poll
    interval has elapsed while the process remains alive.
    """
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            list(command),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=(os.name != "nt"),
        )
    except OSError as exc:
        return None, None, f"could not start candidate: {exc}"
    deadline = started + startup_timeout
    if ready_output is None:
        # Generic command with no explicit readiness probe: treat a still-alive
        # process after a short poll as ready. This is a documented limitation.
        time.sleep(min(0.05, max(0.0, startup_timeout)))
        if process.poll() is not None:
            _terminate(process)
            return None, None, "candidate exited before readiness"
        return time.monotonic() - started, process, None
    assert process.stdout is not None
    # A reader thread, because select() cannot wait on pipes on Windows.
    descriptor = process.stdout.fileno()
    ready = threading.Event()

    def watch() -> None:
        buffer = ""
        with contextlib.suppress(OSError):
            while chunk := os.read(descriptor, 4096):
                buffer += chunk.decode("utf-8", errors="replace")
                if ready_output in buffer:
                    ready.set()
                    return

    threading.Thread(target=watch, daemon=True).start()
    while time.monotonic() < deadline:
        if ready.wait(timeout=0.05):
            return time.monotonic() - started, process, None
        if process.poll() is not None:
            return None, None, "candidate exited before readiness"
    _terminate(process)
    return None, None, "candidate did not report readiness before timeout"


def _sample_window(
    process: subprocess.Popen[str],
    *,
    idle_seconds: float,
    active_seconds: float,
    interval: float,
    active_command: Sequence[str] | None,
) -> dict[str, Any]:
    idle_samples: list[int] = []
    active_samples: list[int] = []
    active_triggered = False

    def sample_phase(seconds: float, sink: list[int]) -> None:
        if seconds <= 0:
            return
        end = time.monotonic() + seconds
        while True:
            if process.poll() is not None:
                return
            rss = _process_tree_rss_bytes(process.pid)
            if rss is not None:
                sink.append(rss)
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(interval, remaining))

    sample_phase(idle_seconds, idle_samples)
    if active_command is not None and active_seconds > 0 and process.poll() is None:
        try:
            subprocess.run(
                list(active_command),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=max(1.0, min(30.0, active_seconds)),
                check=False,
            )
            active_triggered = True
        except (OSError, subprocess.SubprocessError):
            active_triggered = False
    if active_seconds > 0:
        sample_phase(active_seconds, active_samples)

    def summarize(samples: list[int]) -> dict[str, Any]:
        if not samples:
            return {"mean_bytes": None, "peak_bytes": None, "min_bytes": None, "sample_count": 0}
        return {
            "mean_bytes": int(sum(samples) / len(samples)),
            "peak_bytes": max(samples),
            "min_bytes": min(samples),
            "sample_count": len(samples),
        }

    return {
        "idle": summarize(idle_samples),
        "active": summarize(active_samples),
        "active_triggered": active_triggered,
    }


def _bundle_info(path: str | None) -> dict[str, Any]:
    if path is None:
        return {"path": None, "size_bytes": None, "file_count": None, "is_directory": None}
    target = Path(path)
    if not target.exists():
        return {"path": path, "size_bytes": None, "file_count": None, "is_directory": None}
    if target.is_file():
        size = target.stat().st_size
        return {"path": path, "size_bytes": size, "file_count": 1, "is_directory": False}
    total = 0
    count = 0
    for entry in target.rglob("*"):
        if entry.is_file() and not entry.is_symlink():
            total += entry.stat().st_size
            count += 1
        elif entry.is_file():
            # Count symlinked files by their own stat without following content.
            try:
                total += entry.lstat().st_size
            except OSError:
                continue
            count += 1
    return {"path": path, "size_bytes": total, "file_count": count, "is_directory": True}


def run_benchmark(
    *,
    command: str,
    bundle: str | None,
    duration_seconds: float,
    interval_seconds: float,
    startup_timeout: float,
    ready_output: str | None,
    warm_command: str | None,
    active_command: str | None,
) -> dict[str, Any]:
    """Run the full benchmark and return a JSON-serializable report."""
    if duration_seconds <= 0:
        raise ValueError("duration_seconds must be positive")
    if interval_seconds <= 0:
        raise ValueError("interval_seconds must be positive")
    if startup_timeout <= 0:
        raise ValueError("startup_timeout must be positive")
    argv = _split_command(command)
    if not argv:
        raise ValueError("candidate command is empty")
    warm_argv = _split_command(warm_command) if warm_command else argv
    active_argv = _split_command(active_command) if active_command else None

    cold_seconds, cold_process, cold_error = _measure_startup(
        argv, ready_output=ready_output, startup_timeout=startup_timeout
    )
    if cold_process is not None:
        _terminate(cold_process)
    warm_seconds, warm_process, warm_error = _measure_startup(
        warm_argv, ready_output=ready_output, startup_timeout=startup_timeout
    )

    idle_seconds = duration_seconds / 2.0
    active_seconds = duration_seconds - idle_seconds
    memory: dict[str, Any]
    if warm_process is None:
        memory = {
            "duration_seconds": duration_seconds,
            "interval_seconds": interval_seconds,
            "idle": {"mean_bytes": None, "peak_bytes": None, "min_bytes": None, "sample_count": 0},
            "active": {
                "mean_bytes": None,
                "peak_bytes": None,
                "min_bytes": None,
                "sample_count": 0,
            },
            "active_triggered": False,
        }
    else:
        try:
            sampled = _sample_window(
                warm_process,
                idle_seconds=idle_seconds,
                active_seconds=active_seconds,
                interval=interval_seconds,
                active_command=active_argv,
            )
        finally:
            _terminate(warm_process)
        memory = {
            "duration_seconds": duration_seconds,
            "interval_seconds": interval_seconds,
            **sampled,
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "harness": "scripts/desktop_toolkit_benchmark.py",
        "candidate": {
            "command": command,
            "warm_command": warm_command,
            "ready_output": ready_output,
            "active_command": active_command,
        },
        "startup": {
            "cold_seconds": cold_seconds,
            "warm_seconds": warm_seconds,
            "cold_error": cold_error,
            "warm_error": warm_error,
            "startup_timeout_seconds": startup_timeout,
        },
        "memory": memory,
        "bundle": _bundle_info(bundle),
        "environment": {
            "platform": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "psutil_available": _psutil_available(),
        },
        "claims": "measurements only; no toolkit selected and no benchmark results claimed",
    }


def _psutil_available() -> bool:
    try:
        import psutil  # type: ignore[import-not-found]  # noqa: F401
    except Exception:
        return False
    return True


def _self_test() -> int:
    """Tiny harness self-test using a python subprocess as the candidate."""
    candidate = f"{shlex.quote(sys.executable)} -c " + shlex.quote(
        "import time; print('desktop-bench-ready', flush=True); time.sleep(5)"
    )
    report = run_benchmark(
        command=candidate,
        bundle=__file__,
        duration_seconds=0.4,
        interval_seconds=0.1,
        startup_timeout=10.0,
        ready_output="desktop-bench-ready",
        warm_command=None,
        active_command=f"{shlex.quote(sys.executable)} -c "
        + shlex.quote("import time; time.sleep(0.05)"),
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Measure desktop shell candidate startup, process-tree RSS and bundle size. "
            "Writes JSON measurements only; it never selects a toolkit or claims results."
        )
    )
    parser.add_argument("--command", help="shell command that starts the candidate shell")
    parser.add_argument("--warm-command", help="optional alternate command for warm startup")
    parser.add_argument(
        "--ready-output",
        help="stdout substring that marks readiness (default: alive after short poll)",
    )
    parser.add_argument(
        "--active-command",
        help="optional command run at the start of the active-RSS window",
    )
    parser.add_argument(
        "--bundle", help="file or directory path whose bundled size should be measured"
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_DURATION_SECONDS,
        help=f"RSS observation window in seconds (default {DEFAULT_DURATION_SECONDS:g})",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_SECONDS,
        help=f"RSS sampling interval in seconds (default {DEFAULT_INTERVAL_SECONDS:g})",
    )
    parser.add_argument(
        "--startup-timeout",
        type=float,
        default=60.0,
        help="maximum seconds to wait for readiness (default 60)",
    )
    parser.add_argument("--output", help="write JSON to this file instead of stdout")
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="run a tiny python-subprocess self-test and print JSON",
    )
    args = parser.parse_args(argv)
    if args.self_test:
        return _self_test()
    if not args.command:
        parser.error("--command is required unless --self-test is used")
    try:
        report = run_benchmark(
            command=str(args.command),
            bundle=str(args.bundle) if args.bundle else None,
            duration_seconds=float(args.duration),
            interval_seconds=float(args.interval),
            startup_timeout=float(args.startup_timeout),
            ready_output=str(args.ready_output) if args.ready_output else None,
            warm_command=str(args.warm_command) if args.warm_command else None,
            active_command=str(args.active_command) if args.active_command else None,
        )
    except ValueError as exc:
        parser.error(str(exc))
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
