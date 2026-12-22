"""Candidate-threshold comparator for benchmark summaries.

Thresholds are the initial engineering candidates from dream_build.md §29.3
and §29.7. They are not achieved results. The comparator is deliberately
three-valued: ``pass`` only when a finite numeric observation beats a present
candidate, ``fail`` when it does not, and ``unknown`` whenever the metric or
its observed value is missing. Missing data is never coerced to ``pass``.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

Operator = Literal["<", "<=", "=="]
Status = Literal["pass", "fail", "unknown"]


@dataclass(frozen=True, slots=True)
class Threshold:
    id: str
    metric: str
    statistic: str
    operator: Operator
    limit: float
    unit: str
    section: str
    description: str


def _t(
    identifier: str,
    metric: str,
    statistic: str,
    operator: Operator,
    limit: float,
    unit: str,
    section: str,
    description: str,
) -> Threshold:
    return Threshold(
        id=identifier,
        metric=metric,
        statistic=statistic,
        operator=operator,
        limit=limit,
        unit=unit,
        section=section,
        description=description,
    )


MIB = 1024 * 1024

# Order follows the spec tables so compare output is easy to audit.
THRESHOLDS: tuple[Threshold, ...] = (
    _t(
        "idle_core_rss_mb",
        "idle_core_rss_mb",
        "median",
        "<",
        100.0,
        "MiB",
        "29.3",
        "Idle core memory after warm-up (RSS on POSIX, working set on Windows)",
    ),
    _t(
        "active_single_agent_rss_mb",
        "active_single_agent_rss_mb",
        "worst",
        "<",
        250.0,
        "MiB",
        "29.3",
        "Active single-agent core memory peak with deterministic mock model/tool",
    ),
    _t(
        "idle_cpu_percent",
        "idle_cpu_percent",
        "median",
        "<",
        1.0,
        "percent of one logical CPU",
        "29.3",
        "Idle CPU-time delta divided by wall time, multiplied by 100",
    ),
    _t(
        "warm_cli_startup_seconds",
        "warm_cli_startup_seconds",
        "p95",
        "<",
        1.0,
        "seconds",
        "29.3",
        "Fresh CLI/client invocation against an existing local IPC service",
    ),
    _t(
        "cold_core_startup_seconds",
        "cold_core_startup_seconds",
        "p95",
        "<",
        3.0,
        "seconds",
        "29.3",
        "No runtime process: launch to readiness including SQLite open and config",
    ),
    _t(
        "mandatory_external_services",
        "mandatory_external_services",
        "median",
        "==",
        0.0,
        "count",
        "29.3",
        "Mandatory GPU, external DB and container dependencies",
    ),
    _t(
        "remote_connected_idle_rss_mb",
        "remote_connected_idle_rss_mb",
        "median",
        "<",
        150.0,
        "MiB",
        "29.7",
        "Remote-connected idle core plus remote relay memory",
    ),
    _t(
        "remote_connected_idle_cpu_percent",
        "remote_connected_idle_cpu_percent",
        "median",
        "<",
        2.0,
        "percent of one logical CPU",
        "29.7",
        "Remote-connected idle CPU",
    ),
    _t(
        "desktop_tree_idle_rss_mb",
        "desktop_tree_idle_rss_mb",
        "median",
        "<",
        300.0,
        "MiB",
        "29.7",
        "Idle desktop host plus webview/helper process tree",
    ),
    _t(
        "browser_worker_incremental_rss_mb",
        "browser_worker_incremental_rss_mb",
        "worst",
        "<",
        500.0,
        "MiB",
        "29.7",
        "Incremental tree memory for one browser worker page",
    ),
    _t(
        "multi_agent_core_rss_mb",
        "multi_agent_core_rss_mb",
        "worst",
        "<",
        350.0,
        "MiB",
        "29.7",
        "Multi-agent DAG core memory peak",
    ),
    _t(
        "event_loop_delay_p95_ms",
        "event_loop_delay_latency_ms",
        "p95",
        "<",
        50.0,
        "milliseconds",
        "29.7",
        "Event-loop delay p95 under bounded mock load",
    ),
    _t(
        "event_loop_delay_worst_ms",
        "event_loop_delay_latency_ms",
        "worst",
        "<",
        500.0,
        "milliseconds",
        "29.7",
        "Event-loop delay worst under bounded mock load",
    ),
    _t(
        "cancellation_p95_ms",
        "cancellation_latency_ms",
        "p95",
        "<",
        500.0,
        "milliseconds",
        "29.7",
        "Local task cancellation acknowledgment p95",
    ),
    _t(
        "cancellation_worker_cleanup_seconds",
        "cancellation_worker_cleanup_seconds",
        "p95",
        "<",
        5.0,
        "seconds",
        "29.7",
        "Worker cleanup after cancellation where supported",
    ),
    _t(
        "recovery_p95_seconds",
        "recovery_latency_seconds",
        "p95",
        "<",
        5.0,
        "seconds",
        "29.7",
        "Local safe-checkpoint resume p95 with 1k event fixture",
    ),
    _t(
        "queue_admission_p95_ms",
        "queue_admission_latency_ms",
        "p95",
        "<",
        100.0,
        "milliseconds",
        "29.7",
        "Owner-scoped admission/queue decision p95, excluding resource wait",
    ),
    _t(
        "sqlite_commit_p95_ms",
        "sqlite_commit_latency_ms",
        "p95",
        "<",
        50.0,
        "milliseconds",
        "29.7",
        "Ordinary durable SQLite commit p95 including writer queue wait",
    ),
    _t(
        "sqlite_critical_commit_p95_ms",
        "sqlite_critical_commit_latency_ms",
        "p95",
        "<",
        150.0,
        "milliseconds",
        "29.7",
        "Critical settlement SQLite commit p95 on reference SSD",
    ),
    _t(
        "wal_steady_mb",
        "sqlite_wal_peak_mib",
        "worst",
        "<",
        64.0,
        "MiB",
        "29.7",
        "WAL steady-state size during the bounded event-growth test",
    ),
    _t(
        "soak_memory_drift_percent",
        "soak_memory_drift_percent",
        "worst",
        "<",
        10.0,
        "percent",
        "29.7",
        "Sustained idle memory drift after warm-up and cleanup",
    ),
    _t(
        "soak_leaked_worker_leases",
        "soak_leaked_worker_leases",
        "worst",
        "==",
        0.0,
        "count",
        "29.7",
        "Worker leases still held after mixed deterministic soak workload",
    ),
    _t(
        "pressure_recovery_seconds",
        "pressure_recovery_latency_seconds",
        "p95",
        "<",
        30.0,
        "seconds",
        "29.7",
        "Resume feasible work after safe headroom returns",
    ),
    _t(
        "install_footprint_mb",
        "install_footprint_mib",
        "median",
        "<",
        200.0,
        "MiB",
        "29.7",
        "Clean install measured size excluding Python and OS",
    ),
    _t(
        "optional_overhead_mb",
        "optional_overhead_mib",
        "median",
        "<",
        10.0,
        "MiB",
        "29.7",
        "Incremental idle core memory for an optional component enabled",
    ),
    _t(
        "optional_disabled_overhead_mb",
        "optional_disabled_overhead_mib",
        "median",
        "<",
        10.0,
        "MiB",
        "29.7",
        "Incremental idle core memory relative to Python/OS baseline",
    ),
)
THRESHOLD_BY_ID: dict[str, Threshold] = {item.id: item for item in THRESHOLDS}


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _mapping(value: object) -> dict[str, object] | None:
    if isinstance(value, dict):
        return cast(dict[str, object], value)
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(key): item for key, item in mapping.items()}
    return None


def _observed(
    summary: Mapping[str, object], threshold: Threshold
) -> tuple[float | None, str | None]:
    metrics = _mapping(summary.get("metrics"))
    if metrics is None:
        return None, "summary has no metrics mapping"
    entry = _mapping(metrics.get(threshold.metric))
    if entry is None:
        return None, f"metric {threshold.metric!r} not present in summary"
    statistics_entry = _mapping(entry.get("statistics"))
    if statistics_entry is None:
        statistics_entry = entry
    raw_value = statistics_entry.get(threshold.statistic)
    if raw_value is None:
        return None, (f"metric {threshold.metric!r} has no {threshold.statistic!r} observation")
    number = _finite_number(raw_value)
    if number is None:
        return None, f"metric {threshold.metric!r} observation is not a finite number"
    return number, None


def _compare_number(value: float, threshold: Threshold) -> bool:
    if threshold.operator == "<":
        return value < threshold.limit
    if threshold.operator == "<=":
        return value <= threshold.limit
    return value == threshold.limit


def compare_summary(summary: Mapping[str, object]) -> dict[str, object]:
    """Evaluate every candidate threshold against a summary document."""
    results: list[dict[str, object]] = []
    counts: dict[str, int] = {"pass": 0, "fail": 0, "unknown": 0}
    for threshold in THRESHOLDS:
        observed, unknown_reason = _observed(summary, threshold)
        status: Status
        reason: str
        if observed is None:
            status = "unknown"
            reason = unknown_reason or "metric is unavailable"
        elif _compare_number(observed, threshold):
            status = "pass"
            reason = f"{observed} {threshold.operator} {threshold.limit}"
        else:
            status = "fail"
            reason = f"{observed} is not {threshold.operator} {threshold.limit}"
        counts[status] += 1
        results.append(
            {
                "id": threshold.id,
                "metric": threshold.metric,
                "statistic": threshold.statistic,
                "operator": threshold.operator,
                "limit": threshold.limit,
                "unit": threshold.unit,
                "observed": observed,
                "status": status,
                "reason": reason,
                "section": threshold.section,
                "description": threshold.description,
            }
        )
    profile = summary.get("profile")
    return {
        "schema_version": 1,
        "summary_profile": profile if isinstance(profile, str) else None,
        "counts": counts,
        "results": results,
        "exit_code": 1 if counts["fail"] else 0,
    }


def load_summary(path: str | Path) -> dict[str, object]:
    """Load a summary JSON document from a file or directory containing one."""
    target = Path(path)
    if target.is_dir():
        target = target / "summary.json"
    parsed = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("benchmark summary must be a JSON object")
    return cast(dict[str, object], parsed)


def format_report_text(report: Mapping[str, object]) -> str:
    """Render a compact human-readable comparator report."""
    lines: list[str] = []
    results_raw = report.get("results")
    if isinstance(results_raw, list):
        for raw_item in cast(list[object], results_raw):
            item = _mapping(raw_item)
            if item is None:
                continue
            status = str(item.get("status", "unknown")).upper()
            identifier = str(item.get("id", "?"))
            observed = item.get("observed")
            limit = item.get("limit")
            operator = item.get("operator")
            unit = item.get("unit", "")
            lines.append(
                f"{status:7} {identifier}: observed={observed} threshold {operator} {limit} {unit}"
            )
    counts = _mapping(report.get("counts"))
    if counts is not None:
        lines.append(
            "pass={} fail={} unknown={}".format(
                counts.get("pass", 0),
                counts.get("fail", 0),
                counts.get("unknown", 0),
            )
        )
    return "\n".join(lines)
