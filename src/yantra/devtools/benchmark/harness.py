"""Reproducible benchmark harness for the YANTRA v1 performance candidates.

The harness writes raw samples to ``raw_samples.jsonl`` and aggregate
statistics to ``summary.json``. It never labels a measurement as an achieved
result: targets live in :mod:`yantra.devtools.benchmark.thresholds` and are
evaluated separately by the ``compare`` subcommand.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO, cast
from uuid import uuid4

from yantra.config.registry import ConfigRegistry
from yantra.core.events import RunCreatedEvent, RunTransitionEvent
from yantra.core.states import RunState
from yantra.devtools.benchmark.environment import (
    canonical_digest,
    environment_record,
)
from yantra.devtools.benchmark.fixture import (
    FIXTURE_SPEC,
    benchmark_principal,
)
from yantra.devtools.benchmark.proc import ProcessSample, sample_process_tree
from yantra.devtools.benchmark.profiles import Profile
from yantra.devtools.benchmark.stats import summarize
from yantra.storage.base import SessionRecord
from yantra.storage.sqlite import SQLiteStorage

MIB = 1024 * 1024
RAW_FILE_NAME = "raw_samples.jsonl"
SUMMARY_FILE_NAME = "summary.json"


def _child_command(*args: str) -> list[str]:
    return [sys.executable, "-m", "yantra.devtools.benchmark.child", *args]


class _Recorder:
    def __init__(self, path: Path) -> None:
        self._handle: TextIO = path.open("w", encoding="utf-8")
        self.sequence = 0

    def record(
        self,
        *,
        metric: str,
        category: str,
        value: float | int | None,
        unit: str,
        trial: int = 0,
        phase: str = "",
        details: dict[str, object] | None = None,
    ) -> None:
        self.sequence += 1
        payload: dict[str, object] = {
            "sequence": self.sequence,
            "timestamp": time.time(),
            "metric": metric,
            "category": category,
            "unit": unit,
            "value": value,
            "trial": trial,
            "phase": phase,
            "details": details or {},
        }
        self._handle.write(json.dumps(payload, sort_keys=True) + "\n")
        self._handle.flush()

    def close(self) -> None:
        self._handle.close()


class _Collector:
    def __init__(self, recorder: _Recorder) -> None:
        self.recorder = recorder
        self.metric_values: dict[str, list[float | int | None]] = {}
        self.metric_meta: dict[str, dict[str, str]] = {}
        self.failures: list[dict[str, object]] = []
        self.failure_counts: dict[str, int] = {}
        self.sampling_overheads_ms: list[float] = []

    def register(self, name: str, *, category: str, unit: str, description: str) -> None:
        if name in self.metric_meta:
            return
        self.metric_meta[name] = {
            "category": category,
            "unit": unit,
            "description": description,
        }
        self.metric_values[name] = []

    def add(
        self,
        name: str,
        value: float | int | None,
        *,
        category: str,
        unit: str,
        description: str,
    ) -> None:
        self.register(name, category=category, unit=unit, description=description)
        finite: float | int | None
        if value is None:
            finite = None
        elif math.isfinite(float(value)):
            finite = float(value)
        else:
            finite = None
        self.metric_values[name].append(finite)

    def fail(
        self,
        stage: str,
        message: str,
        *,
        metric: str | None = None,
        detail: dict[str, object] | None = None,
    ) -> None:
        entry: dict[str, object] = {"stage": stage, "message": message}
        if metric is not None:
            entry["metric"] = metric
            self.failure_counts[metric] = self.failure_counts.get(metric, 0) + 1
        if detail:
            entry["detail"] = detail
        self.failures.append(entry)

    def record_tree_sample(self, phase: str, sample: ProcessSample, *, trial: int = 0) -> None:
        overhead_ms = sample.sampling_seconds * 1000.0
        self.sampling_overheads_ms.append(overhead_ms)
        self.recorder.record(
            metric=f"{phase}_process_tree_sample",
            category="process_tree",
            value=sample.tree_rss_bytes,
            unit="bytes",
            trial=trial,
            phase=phase,
            details={
                "root_pid": sample.root_pid,
                "pids": list(sample.pids),
                "root_rss_bytes": sample.root_rss_bytes,
                "tree_rss_bytes": sample.tree_rss_bytes,
                "root_pss_bytes": sample.root_pss_bytes,
                "tree_pss_bytes": sample.tree_pss_bytes,
                "root_private_bytes": sample.root_private_bytes,
                "tree_private_bytes": sample.tree_private_bytes,
                "cpu_time_seconds": sample.cpu_time_seconds,
                "sampling_ms": overhead_ms,
                "source": sample.source,
            },
        )

    def build_metrics(self) -> dict[str, object]:
        metrics: dict[str, object] = {}
        for name in sorted(self.metric_meta):
            values = self.metric_values.get(name, [])
            present = [float(value) for value in values if value is not None]
            stats = summarize(present)
            meta = self.metric_meta[name]
            metrics[name] = {
                "description": meta["description"],
                "category": meta["category"],
                "unit": meta["unit"],
                "sample_count": len(values),
                "non_null_count": len(present),
                "statistics": stats,
                "failures": self.failure_counts.get(name, 0),
            }
        return metrics

    def build_instrumentation(self) -> dict[str, object]:
        stats = summarize(self.sampling_overheads_ms)
        return {
            "description": (
                "Time spent in the process-tree sampler per sample; included "
                "in raw sample details as sampling_ms."
            ),
            "sample_count": len(self.sampling_overheads_ms),
            "median_ms": stats["median"],
            "p95_ms": stats["p95"],
            "worst_ms": stats["worst"],
        }


def _bytes_to_mib(value: int | None) -> float | None:
    if value is None:
        return None
    return value / MIB


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _force_kill(process: subprocess.Popen[str]) -> None:
    """Stop a measured child immediately; measurement is already complete."""
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            process.kill()
        else:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            except OSError:
                process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    if process.stderr is not None:
        process.stderr.close()


def _terminate_process(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            process.terminate()
        else:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            except OSError:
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
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            except OSError:
                process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _json_object(text: str) -> dict[str, object] | None:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return cast(dict[str, object], parsed)


def _wait_for_ready(
    process: subprocess.Popen[str],
    ready_file: Path,
    *,
    timeout: float,
    poll_interval: float = 0.01,
) -> dict[str, object] | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if ready_file.exists():
            try:
                text = ready_file.read_text(encoding="utf-8")
            except OSError:
                text = ""
            parsed = _json_object(text) if text else None
            if parsed is not None:
                return parsed
        if process.poll() is not None:
            return None
        time.sleep(poll_interval)
    return None


def _collect_tree_samples(
    collector: _Collector,
    pid: int,
    *,
    duration: float,
    interval: float,
    phase: str,
    trial: int = 0,
) -> list[tuple[float, ProcessSample]]:
    samples: list[tuple[float, ProcessSample]] = []
    started = time.monotonic()
    deadline = started + max(duration, 0.0)
    next_at = started + max(interval, 0.001)
    while True:
        sample = sample_process_tree(pid)
        sampled_at = time.monotonic()
        collector.record_tree_sample(phase, sample, trial=trial)
        samples.append((sampled_at, sample))
        now = time.monotonic()
        if now >= deadline:
            break
        wait_until = min(next_at, deadline)
        if wait_until > now:
            time.sleep(wait_until - now)
        now = time.monotonic()
        if next_at <= now:
            next_at = now + max(interval, 0.001)
    return samples


def _add_rss_metrics(
    collector: _Collector,
    prefix: str,
    samples: Sequence[ProcessSample],
    *,
    core_rss_metric: str | None = None,
) -> None:
    core_name = core_rss_metric or f"{prefix}_core_rss_mb"
    for sample in samples:
        collector.add(
            core_name,
            _bytes_to_mib(sample.root_rss_bytes),
            category="core",
            unit="MiB",
            description="Root process resident set size (working set on Windows)",
        )
        collector.add(
            f"{prefix}_process_tree_rss_mb",
            _bytes_to_mib(sample.tree_rss_bytes),
            category="process_tree",
            unit="MiB",
            description="Complete process tree resident set size, root included",
        )
        collector.add(
            f"{prefix}_core_pss_mb",
            _bytes_to_mib(sample.root_pss_bytes),
            category="core",
            unit="MiB",
            description="Root process proportional set size where supported (Linux)",
        )
        collector.add(
            f"{prefix}_process_tree_pss_mb",
            _bytes_to_mib(sample.tree_pss_bytes),
            category="process_tree",
            unit="MiB",
            description="Process tree proportional set size where supported (Linux)",
        )
        collector.add(
            f"{prefix}_core_private_mb",
            _bytes_to_mib(sample.root_private_bytes),
            category="core",
            unit="MiB",
            description="Root process private bytes where supported",
        )
        collector.add(
            f"{prefix}_process_tree_private_mb",
            _bytes_to_mib(sample.tree_private_bytes),
            category="process_tree",
            unit="MiB",
            description="Process tree private bytes where supported",
        )


def _cpu_percent(samples: Sequence[tuple[float, ProcessSample]]) -> float | None:
    points = [
        (timestamp, sample.cpu_time_seconds)
        for timestamp, sample in samples
        if sample.cpu_time_seconds is not None
    ]
    if len(points) < 2:
        return None
    first_time, first_cpu = points[0]
    last_time, last_cpu = points[-1]
    assert first_cpu is not None and last_cpu is not None
    wall = last_time - first_time
    if wall <= 0:
        return None
    delta = max(last_cpu - first_cpu, 0.0)
    return (delta / wall) * 100.0


async def _measure_storage(
    collector: _Collector,
    work_dir: Path,
    *,
    events: int,
    latency_tasks: int,
) -> None:
    storage_dir = work_dir / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    db_path = storage_dir / "benchmark.sqlite"
    wal_path = Path(str(db_path) + "-wal")
    principal = benchmark_principal()

    fresh_started = time.perf_counter()
    fresh = await SQLiteStorage.open(db_path, principal=principal)
    fresh_ms = (time.perf_counter() - fresh_started) * 1000.0
    await fresh.close()

    reopen_started = time.perf_counter()
    storage = await SQLiteStorage.open(db_path, principal=principal)
    reopen_ms = (time.perf_counter() - reopen_started) * 1000.0

    migration_ms = max(fresh_ms - reopen_ms, 0.0)
    for name, value, description in (
        (
            "sqlite_fresh_open_ms",
            fresh_ms,
            "Fresh SQLite database open including migrations",
        ),
        (
            "sqlite_reopen_open_ms",
            reopen_ms,
            "Existing migrated SQLite database open",
        ),
        (
            "sqlite_migrations_estimate_ms",
            migration_ms,
            "Approximate migration cost: fresh open minus migrated reopen",
        ),
    ):
        collector.add(name, value, category="storage", unit="milliseconds", description=description)
        collector.recorder.record(
            metric=name,
            category="storage",
            value=value,
            unit="milliseconds",
            phase="migrations",
            details={"source": "fresh-vs-reopen-open-timing"},
        )

    try:
        session = SessionRecord()
        await storage.create_session(session)
        initial_db = _file_size(db_path)
        initial_wal = _file_size(wal_path)
        run_id = uuid4()
        peak_wal = initial_wal
        for index in range(events):
            sequence = index + 1
            if sequence == 1:
                event = RunCreatedEvent(
                    session_id=session.session_id,
                    run_id=run_id,
                    sequence=1,
                    agent_id="benchmark.fixture",
                )
            else:
                event = RunTransitionEvent(
                    session_id=session.session_id,
                    run_id=run_id,
                    sequence=sequence,
                    activity="benchmark.step",
                    state=RunState.RUNNING,
                )
            await storage.append_event(event)
            wal_size = _file_size(wal_path)
            if wal_size > peak_wal:
                peak_wal = wal_size
        final_db = _file_size(db_path)
        final_wal = _file_size(wal_path)
        db_growth = final_db - initial_db
        for name, value, unit, description in (
            (
                "sqlite_db_growth_bytes",
                db_growth,
                "bytes",
                "Database file growth while appending the fixture event series",
            ),
            (
                "sqlite_wal_peak_bytes",
                peak_wal,
                "bytes",
                "Peak WAL file bytes observed while appending the fixture event series",
            ),
            (
                "sqlite_wal_peak_mib",
                peak_wal / MIB,
                "MiB",
                "Peak WAL size in MiB for the bounded event-growth fixture",
            ),
            (
                "sqlite_wal_final_bytes",
                final_wal,
                "bytes",
                "WAL file bytes after the fixture event series completes",
            ),
        ):
            collector.add(
                name,
                value,
                category="storage",
                unit=unit,
                description=description,
            )
            collector.recorder.record(
                metric=name,
                category="storage",
                value=value,
                unit=unit,
                phase="storage_growth",
                details={
                    "events": events,
                    "initial_db_bytes": initial_db,
                    "final_db_bytes": final_db,
                    "initial_wal_bytes": initial_wal,
                    "final_wal_bytes": final_wal,
                },
            )

        async def timed_append(task_index: int) -> float | BaseException:
            event = RunCreatedEvent(
                session_id=session.session_id,
                run_id=uuid4(),
                sequence=1,
                agent_id="benchmark.fixture",
            )
            started = time.perf_counter()
            try:
                await storage.append_event(event)
            except Exception as exc:
                return exc
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            collector.recorder.record(
                metric="sqlite_commit_latency_ms",
                category="storage",
                value=elapsed_ms,
                unit="milliseconds",
                trial=task_index,
                phase="storage_queue",
                details={"events": 1},
            )
            return elapsed_ms

        results = await asyncio.gather(*(timed_append(index) for index in range(latency_tasks)))
        for result in results:
            if isinstance(result, BaseException):
                collector.fail(
                    "storage_queue",
                    f"append_event failed: {type(result).__name__}: {result}",
                    metric="sqlite_commit_latency_ms",
                )
            else:
                collector.add(
                    "sqlite_commit_latency_ms",
                    result,
                    category="storage",
                    unit="milliseconds",
                    description=(
                        "Ordinary append_event latency from call submission to "
                        "commit acknowledgment, including writer queue wait"
                    ),
                )
    finally:
        await storage.close()


def _start_service(
    collector: _Collector,
    work_dir: Path,
    *,
    timeout: float = 30.0,
) -> tuple[subprocess.Popen[str] | None, Path | None, dict[str, object] | None]:
    service_dir = work_dir / "service"
    service_dir.mkdir(parents=True, exist_ok=True)
    state_dir = service_dir / "state"
    db_path = service_dir / "runtime.sqlite"
    ready_file = service_dir / "ready.json"
    process = subprocess.Popen(
        _child_command(
            "serve",
            "--db",
            str(db_path),
            "--state-dir",
            str(state_dir),
            "--ready-file",
            str(ready_file),
        ),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=(os.name != "nt"),
    )
    ready = _wait_for_ready(process, ready_file, timeout=timeout)
    if ready is None:
        detail: dict[str, object] = {"returncode": process.poll()}
        _terminate_process(process)
        try:
            _stdout, stderr = process.communicate(timeout=5)
        except (subprocess.TimeoutExpired, ValueError):
            stderr = ""
        if stderr:
            detail["stderr_tail"] = stderr[-1000:]
        collector.fail("service_start", "runtime service did not become ready", detail=detail)
        return None, None, None
    return process, state_dir, ready


def run_benchmark(
    profile: Profile,
    out_dir: Path,
    *,
    keep_work: bool = False,
) -> dict[str, object]:
    """Run one profile, write raw_samples.jsonl and summary.json, return summary."""
    if profile.sample_interval_seconds <= 0:
        raise ValueError("sample_interval_seconds must be positive")
    out_path = out_dir.resolve()
    out_path.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix=".work-", dir=str(out_path)))
    raw_path = out_path / RAW_FILE_NAME
    summary_path = out_path / SUMMARY_FILE_NAME
    started_at = datetime.now(UTC).isoformat()
    started_monotonic = time.monotonic()
    recorder = _Recorder(raw_path)
    collector = _Collector(recorder)
    service_process: subprocess.Popen[str] | None = None
    assertions: dict[str, object] = {}
    fixture_payload: dict[str, object] = {
        "single_agent": FIXTURE_SPEC,
        "dag": {
            "workflow_id": "benchmark-dag",
            "fanout": profile.dag_fanout,
            "join": True,
            "task_seconds": profile.dag_task_seconds,
        },
    }
    runtime_config = ConfigRegistry(environment={}).snapshot.config.model_dump(mode="json")
    config_payload: dict[str, object] = {
        "profile": profile.as_dict(),
        "runtime_config": runtime_config,
    }
    environment = environment_record(config=config_payload, fixture=fixture_payload)

    try:
        # ------------------------------------------------------------------
        # Cold core startup: fresh process plus fresh SQLite database
        # ------------------------------------------------------------------
        for trial in range(profile.cold_trials):
            trial_dir = work_dir / f"cold-{trial}"
            trial_dir.mkdir(parents=True, exist_ok=True)
            db_path = trial_dir / "runtime.sqlite"
            state_dir = trial_dir / "state"
            ready_file = trial_dir / "ready.json"
            process: subprocess.Popen[str] | None = None
            try:
                start = time.perf_counter()
                process = subprocess.Popen(
                    _child_command(
                        "cold",
                        "--db",
                        str(db_path),
                        "--state-dir",
                        str(state_dir),
                        "--ready-file",
                        str(ready_file),
                    ),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=(os.name != "nt"),
                )
                ready = _wait_for_ready(
                    process,
                    ready_file,
                    timeout=30.0,
                    poll_interval=0.002,
                )
                elapsed = time.perf_counter() - start
                if ready is None:
                    collector.fail(
                        "cold_startup",
                        "cold process did not reach readiness",
                        metric="cold_core_startup_seconds",
                        detail={"trial": trial, "returncode": process.poll()},
                    )
                else:
                    collector.add(
                        "cold_core_startup_seconds",
                        elapsed,
                        category="core",
                        unit="seconds",
                        description=(
                            "Fresh process launch to service readiness including "
                            "config load and SQLite open"
                        ),
                    )
                    recorder.record(
                        metric="cold_core_startup_seconds",
                        category="core",
                        value=elapsed,
                        unit="seconds",
                        trial=trial,
                        phase="cold",
                        details=dict(ready),
                    )
            except Exception as exc:  # pragma: no cover - defensive
                collector.fail(
                    "cold_startup",
                    f"cold startup failed: {type(exc).__name__}: {exc}",
                    metric="cold_core_startup_seconds",
                    detail={"trial": trial},
                )
            finally:
                if process is not None:
                    _force_kill(process)

        # ------------------------------------------------------------------
        # Long-lived local runtime service: warm CLI, idle, soak
        # ------------------------------------------------------------------
        service_ready = False
        state_dir: Path | None = None
        needs_service = (
            profile.warm_trials > 0 or profile.idle_seconds > 0 or profile.soak_seconds > 0
        )
        if needs_service:
            try:
                service_process, state_dir, ready_payload = _start_service(collector, work_dir)
                if service_process is not None and state_dir is not None:
                    service_ready = True
                    recorder.record(
                        metric="runtime_service_ready",
                        category="core",
                        value=1,
                        unit="boolean",
                        phase="service",
                        details=dict(ready_payload or {}),
                    )
            except Exception as exc:
                collector.fail(
                    "service_start",
                    f"service startup stage failed: {type(exc).__name__}: {exc}",
                )

        if service_ready and service_process is not None and state_dir is not None:
            # Warm client startup trials: each is a fresh process over local IPC.
            for trial in range(profile.warm_trials):
                try:
                    start = time.perf_counter()
                    completed = subprocess.run(
                        _child_command("client", "--state-dir", str(state_dir)),
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    elapsed = time.perf_counter() - start
                    if completed.returncode != 0:
                        collector.fail(
                            "warm_cli",
                            "warm client invocation failed",
                            metric="warm_cli_startup_seconds",
                            detail={
                                "trial": trial,
                                "returncode": completed.returncode,
                                "stderr_tail": completed.stderr[-500:],
                            },
                        )
                        continue
                    collector.add(
                        "warm_cli_startup_seconds",
                        elapsed,
                        category="core",
                        unit="seconds",
                        description=(
                            "Fresh client process connect plus health call against "
                            "an existing local IPC service"
                        ),
                    )
                    recorder.record(
                        metric="warm_cli_startup_seconds",
                        category="core",
                        value=elapsed,
                        unit="seconds",
                        trial=trial,
                        phase="warm",
                        details={
                            "response": completed.stdout.strip()[-200:],
                            "returncode": completed.returncode,
                        },
                    )
                except Exception as exc:
                    collector.fail(
                        "warm_cli",
                        f"warm client failed: {type(exc).__name__}: {exc}",
                        metric="warm_cli_startup_seconds",
                        detail={"trial": trial},
                    )

            # Idle window after warm-up.
            if profile.idle_seconds > 0:
                if profile.warmup_seconds > 0:
                    time.sleep(profile.warmup_seconds)
                try:
                    idle_samples = _collect_tree_samples(
                        collector,
                        service_process.pid,
                        duration=profile.idle_seconds,
                        interval=profile.sample_interval_seconds,
                        phase="idle",
                    )
                    idle_process_samples = [sample for _time, sample in idle_samples]
                    _add_rss_metrics(collector, "idle", idle_process_samples)
                    cpu_percent = _cpu_percent(idle_samples)
                    collector.add(
                        "idle_cpu_percent",
                        cpu_percent,
                        category="core",
                        unit="percent",
                        description=(
                            "Complete tree CPU-time delta divided by wall time over "
                            "the idle window, multiplied by 100 (one logical CPU = 100)"
                        ),
                    )
                    recorder.record(
                        metric="idle_cpu_percent",
                        category="core",
                        value=cpu_percent,
                        unit="percent",
                        phase="idle",
                        details={
                            "window_seconds": profile.idle_seconds,
                            "sample_count": len(idle_samples),
                        },
                    )
                except Exception as exc:
                    collector.fail(
                        "idle",
                        f"idle sampling failed: {type(exc).__name__}: {exc}",
                        metric="idle_core_rss_mb",
                    )

            # Extended soak window (disabled for quick/initial profiles).
            if profile.soak_seconds > 0:
                try:
                    soak_samples = _collect_tree_samples(
                        collector,
                        service_process.pid,
                        duration=profile.soak_seconds,
                        interval=profile.sample_interval_seconds,
                        phase="soak",
                    )
                    soak_mib = [
                        _bytes_to_mib(sample.tree_rss_bytes) for _time, sample in soak_samples
                    ]
                    soak_values = [value for value in soak_mib if value is not None]
                    drift: float | None = None
                    if len(soak_values) >= 2:
                        edge = max(1, min(60, len(soak_values) // 10 or 1))
                        baseline = statistics.median(soak_values[:edge])
                        final = statistics.median(soak_values[-edge:])
                        if baseline > 0:
                            drift = ((final - baseline) / baseline) * 100.0
                    collector.add(
                        "soak_memory_drift_percent",
                        drift,
                        category="process_tree",
                        unit="percent",
                        description=(
                            "Tree RSS drift from the first to the last soak window "
                            "edge median over the 24-hour-style soak"
                        ),
                    )
                    recorder.record(
                        metric="soak_memory_drift_percent",
                        category="process_tree",
                        value=drift,
                        unit="percent",
                        phase="soak",
                        details={
                            "soak_seconds": profile.soak_seconds,
                            "sample_count": len(soak_samples),
                        },
                    )
                except Exception as exc:
                    collector.fail(
                        "soak",
                        f"soak sampling failed: {type(exc).__name__}: {exc}",
                        metric="soak_memory_drift_percent",
                    )
        else:
            if service_process is not None:
                _force_kill(service_process)
            service_process = None

        # Always stop the service before the active/single-agent process tree
        # measurements so those trees are isolated.
        if service_process is not None:
            _force_kill(service_process)
            service_process = None

        # ------------------------------------------------------------------
        # Active single-agent workload with deterministic mock model/tool
        # ------------------------------------------------------------------
        active_dir = work_dir / "active"
        active_dir.mkdir(parents=True, exist_ok=True)
        active_ready = active_dir / "ready.json"
        active_process: subprocess.Popen[str] | None = None
        try:
            active_process = subprocess.Popen(
                _child_command(
                    "active",
                    "--seconds",
                    str(profile.active_seconds),
                    "--ready-file",
                    str(active_ready),
                ),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=(os.name != "nt"),
            )
            ready = _wait_for_ready(active_process, active_ready, timeout=30.0)
            if ready is None:
                collector.fail(
                    "active",
                    "active workload process did not become ready",
                    metric="active_single_agent_rss_mb",
                    detail={"returncode": active_process.poll()},
                )
            else:
                active_samples: list[tuple[float, ProcessSample]] = []
                active_started = time.monotonic()
                deadline = active_started + profile.active_seconds + 10.0
                while active_process.poll() is None and time.monotonic() < deadline:
                    sample = sample_process_tree(active_process.pid)
                    sampled_at = time.monotonic()
                    collector.record_tree_sample("active", sample, trial=0)
                    active_samples.append((sampled_at, sample))
                    remaining = min(
                        profile.sample_interval_seconds,
                        max(0.0, deadline - time.monotonic()),
                    )
                    if remaining > 0:
                        time.sleep(remaining)
                if active_process.poll() is None:
                    collector.fail(
                        "active",
                        "active workload exceeded its time budget",
                        metric="active_single_agent_rss_mb",
                    )
                    _terminate_process(active_process)
                if active_samples:
                    _add_rss_metrics(
                        collector,
                        "active",
                        [sample for _t, sample in active_samples],
                        core_rss_metric="active_single_agent_rss_mb",
                    )
                    active_values = [
                        _bytes_to_mib(sample.root_rss_bytes) for _t, sample in active_samples
                    ]
                    present = [value for value in active_values if value is not None]
                    steady = None
                    if present:
                        half = present[len(present) // 2 :]
                        if half:
                            steady = statistics.median(half)
                    collector.add(
                        "active_single_agent_steady_state_rss_mb",
                        steady,
                        category="core",
                        unit="MiB",
                        description=(
                            "Second-half median root RSS during active single-agent "
                            "workload (steady state)"
                        ),
                    )
                    recorder.record(
                        metric="active_single_agent_steady_state_rss_mb",
                        category="core",
                        value=steady,
                        unit="MiB",
                        phase="active",
                        details={"sample_count": len(active_samples)},
                    )
                    collector.add(
                        "active_single_agent_peak_rss_mb",
                        max(present) if present else None,
                        category="core",
                        unit="MiB",
                        description="Peak root RSS during active single-agent workload",
                    )
                try:
                    stdout, stderr = active_process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    _terminate_process(active_process)
                    stdout, stderr = active_process.communicate(timeout=5)
                if active_process.returncode != 0:
                    collector.fail(
                        "active",
                        "active workload exited non-zero",
                        metric="active_single_agent_rss_mb",
                        detail={
                            "returncode": active_process.returncode,
                            "stdout_tail": stdout[-500:],
                            "stderr_tail": stderr[-500:],
                        },
                    )
                else:
                    last_line = next(
                        (line for line in reversed(stdout.splitlines()) if line.strip()),
                        "",
                    )
                    active_result = _json_object(last_line)
                    if active_result is None or active_result.get("ok") is not True:
                        collector.fail(
                            "active",
                            "active workload result was missing or failed",
                            metric="active_single_agent_rss_mb",
                            detail={"stdout_tail": stdout[-500:]},
                        )
                    else:
                        iterations = active_result.get("iterations")
                        assertions["active_iterations"] = iterations
                        if isinstance(iterations, (int, float)) and not isinstance(
                            iterations, bool
                        ):
                            collector.add(
                                "active_single_agent_iterations",
                                float(iterations),
                                category="core",
                                unit="count",
                                description="Completed fixture agent tasks in the active window",
                            )
        except Exception as exc:
            collector.fail(
                "active",
                f"active workload failed: {type(exc).__name__}: {exc}",
                metric="active_single_agent_rss_mb",
            )
        finally:
            if active_process is not None:
                _terminate_process(active_process)

        # ------------------------------------------------------------------
        # Sequential vs parallel DAG with identical deterministic fixture
        # ------------------------------------------------------------------
        sequential_results: list[dict[str, object] | None] = []
        parallel_results: list[dict[str, object] | None] = []
        for repeat in range(profile.dag_repeats):
            for mode, max_parallel, sink in (
                ("sequential", 1, sequential_results),
                ("parallel", max(1, profile.dag_fanout), parallel_results),
            ):
                try:
                    start = time.perf_counter()
                    completed = subprocess.run(
                        _child_command(
                            "dag",
                            "--max-parallel",
                            str(max_parallel),
                            "--fanout",
                            str(profile.dag_fanout),
                            "--task-seconds",
                            str(profile.dag_task_seconds),
                        ),
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=60,
                        check=False,
                    )
                    elapsed = time.perf_counter() - start
                    if completed.returncode != 0:
                        sink.append(None)
                        collector.fail(
                            "dag",
                            f"{mode} DAG workload failed",
                            metric=f"dag_{mode}_seconds",
                            detail={
                                "repeat": repeat,
                                "returncode": completed.returncode,
                                "stderr_tail": completed.stderr[-500:],
                            },
                        )
                        continue
                    last_line = next(
                        (line for line in reversed(completed.stdout.splitlines()) if line.strip()),
                        "",
                    )
                    parsed = _json_object(last_line)
                    if parsed is None or parsed.get("status") != "succeeded":
                        sink.append(None)
                        collector.fail(
                            "dag",
                            f"{mode} DAG workload did not succeed",
                            metric=f"dag_{mode}_seconds",
                            detail={"repeat": repeat},
                        )
                        continue
                    sink.append(parsed)
                    collector.add(
                        f"dag_{mode}_seconds",
                        elapsed,
                        category="external_workloads",
                        unit="seconds",
                        description=(
                            f"{mode} deterministic workflow DAG wall time "
                            f"(fanout={profile.dag_fanout})"
                        ),
                    )
                    recorder.record(
                        metric=f"dag_{mode}_seconds",
                        category="external_workloads",
                        value=elapsed,
                        unit="seconds",
                        trial=repeat,
                        phase=mode,
                        details={
                            "status": parsed.get("status"),
                            "outputs_digest": parsed.get("outputs_digest"),
                            "node_count": parsed.get("node_count"),
                            "internal_seconds": parsed.get("internal_seconds"),
                            "max_parallel": max_parallel,
                            "fanout": profile.dag_fanout,
                        },
                    )
                except Exception as exc:
                    sink.append(None)
                    collector.fail(
                        "dag",
                        f"{mode} DAG failed: {type(exc).__name__}: {exc}",
                        metric=f"dag_{mode}_seconds",
                        detail={"repeat": repeat},
                    )
        same_outcome = True
        for repeat in range(min(len(sequential_results), len(parallel_results))):
            seq = sequential_results[repeat]
            par = parallel_results[repeat]
            if seq is None or par is None:
                same_outcome = False
                continue
            if seq.get("outputs_digest") != par.get("outputs_digest") or seq.get(
                "node_count"
            ) != par.get("node_count"):
                same_outcome = False
                collector.fail(
                    "dag_outcome",
                    "sequential and parallel DAGs produced different outcomes",
                    detail={"repeat": repeat},
                )
        if not sequential_results and not parallel_results:
            same_outcome = False
        assertions["dag_same_outcome"] = same_outcome
        assertions["dag_sequential_digests"] = [
            item.get("outputs_digest") if item is not None else None for item in sequential_results
        ]
        assertions["dag_parallel_digests"] = [
            item.get("outputs_digest") if item is not None else None for item in parallel_results
        ]

        # ------------------------------------------------------------------
        # SQLite storage: migrations, DB/WAL growth and queue latency
        # ------------------------------------------------------------------
        try:
            asyncio.run(
                _measure_storage(
                    collector,
                    work_dir,
                    events=profile.storage_events,
                    latency_tasks=profile.storage_latency_tasks,
                )
            )
        except Exception as exc:
            collector.fail(
                "storage",
                f"storage benchmark failed: {type(exc).__name__}: {exc}",
                metric="sqlite_commit_latency_ms",
            )

        # The deterministic offline fixture uses no GPU, external DB or
        # container; record this as a static fixture property, not a claim
        # about ambient host services.
        collector.add(
            "mandatory_external_services",
            0,
            category="core",
            unit="count",
            description=(
                "Mandatory GPU, external DB and container dependencies used by "
                "the deterministic offline fixture (checked statically: none)"
            ),
        )
        recorder.record(
            metric="mandatory_external_services",
            category="core",
            value=0,
            unit="count",
            phase="fixture",
            details={"fixture": FIXTURE_SPEC},
        )
    finally:
        if service_process is not None:
            _force_kill(service_process)
        recorder.close()
        raw_digest = _file_sha256(raw_path)
        if not keep_work:
            import shutil

            shutil.rmtree(work_dir, ignore_errors=True)

    metrics = collector.build_metrics()
    groups: dict[str, list[str]] = {
        "core": [],
        "process_tree": [],
        "storage": [],
        "external_workloads": [],
    }
    for name in sorted(collector.metric_meta):
        category = collector.metric_meta[name]["category"]
        groups.setdefault(category, []).append(name)

    summary: dict[str, object] = {
        "schema_version": 1,
        "harness": "yantra.devtools.benchmark",
        "profile": profile.name,
        "profile_description": profile.description,
        "protocol": profile.as_dict(),
        "started_at": started_at,
        "finished_at": datetime.now(UTC).isoformat(),
        "wall_seconds": time.monotonic() - started_monotonic,
        "environment": environment,
        "fixture": fixture_payload,
        "fixture_digest": canonical_digest(fixture_payload),
        "config_digest": canonical_digest(config_payload),
        "metrics": metrics,
        "groups": groups,
        "assertions": assertions,
        "failures": collector.failures,
        "instrumentation_overhead": collector.build_instrumentation(),
        "raw_samples_file": RAW_FILE_NAME,
        "raw_samples_sha256": raw_digest,
        "notes": [
            "Values are raw measurements only; thresholds are evaluated by compare.",
            "Process tree includes the root process and all observed descendants.",
            "Unavailable platform metrics are null and compare as unknown.",
            "No external model, GPU, external database or container is used.",
        ],
    }
    summary_path.write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return summary


def _file_sha256(path: Path) -> str | None:
    import hashlib

    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None
