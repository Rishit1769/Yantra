"""CLI entry point for ``python -m yantra.devtools.benchmark``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import cast

from yantra.devtools.benchmark.harness import run_benchmark
from yantra.devtools.benchmark.profiles import PROFILES, Profile, get_profile
from yantra.devtools.benchmark.thresholds import (
    compare_summary,
    format_report_text,
    load_summary,
)


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if not parsed > 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return parsed


def _non_negative_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return parsed


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return parsed


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be one or greater")
    return parsed


def _with_overrides(profile: Profile, args: argparse.Namespace) -> Profile:
    updates: dict[str, object] = {}
    mapping = {
        "cold_trials": args.cold_trials,
        "warm_trials": args.warm_trials,
        "warmup_seconds": args.warmup_seconds,
        "idle_seconds": args.idle_seconds,
        "sample_interval_seconds": args.sample_interval,
        "active_seconds": args.active_seconds,
        "dag_repeats": args.dag_repeats,
        "storage_events": args.storage_events,
        "storage_latency_tasks": args.storage_latency_tasks,
        "soak_seconds": args.soak_seconds,
    }
    for field, value in mapping.items():
        if value is not None:
            updates[field] = value
    if not updates:
        return profile
    return replace(profile, **updates)


def _run_command(args: argparse.Namespace) -> int:
    try:
        profile = _with_overrides(get_profile(str(args.profile)), args)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    summary = run_benchmark(
        profile,
        Path(args.out),
        keep_work=bool(args.keep_work),
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def _compare_command(args: argparse.Namespace) -> int:
    try:
        summary = load_summary(Path(args.summary))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Error: could not read summary: {exc}", file=sys.stderr)
        return 2
    report = compare_summary(summary)
    if args.format == "text":
        print(format_report_text(report))
    else:
        print(json.dumps(report, indent=2, sort_keys=True))
    exit_code = report.get("exit_code")
    status = int(exit_code) if isinstance(exit_code, int) else 1
    required_raw = cast(list[str] | None, args.require)
    required: tuple[str, ...] = tuple(required_raw or ())
    if required:
        results = report.get("results")
        observed: dict[str, object] = {}
        if isinstance(results, list):
            for item in cast(list[object], results):
                if isinstance(item, dict):
                    entry = cast(dict[str, object], item)
                    observed[str(entry.get("metric"))] = entry.get("status")
        missing = [name for name in required if observed.get(name) != "pass"]
        if missing:
            print("Required metrics not passing: " + ", ".join(missing), file=sys.stderr)
            return status or 1
    return status


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m yantra.devtools.benchmark",
        description=(
            "Reproducible YANTRA performance benchmark harness. Targets are "
            "candidates; compare reports pass/fail/unknown per metric."
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="run a benchmark profile")
    run.add_argument("--profile", choices=sorted(PROFILES), required=True)
    run.add_argument("--out", required=True, help="output directory for raw/summary")
    run.add_argument("--keep-work", action="store_true", help="keep temporary work dir")
    run.add_argument("--cold-trials", type=_non_negative_int, default=None)
    run.add_argument("--warm-trials", type=_positive_int, default=None)
    run.add_argument("--warmup-seconds", type=_non_negative_float, default=None)
    run.add_argument("--idle-seconds", type=_non_negative_float, default=None)
    run.add_argument("--sample-interval", type=_positive_float, default=None)
    run.add_argument("--active-seconds", type=_non_negative_float, default=None)
    run.add_argument("--dag-repeats", type=_positive_int, default=None)
    run.add_argument("--storage-events", type=_positive_int, default=None)
    run.add_argument("--storage-latency-tasks", type=_positive_int, default=None)
    run.add_argument("--soak-seconds", type=_non_negative_float, default=None)

    compare = commands.add_parser("compare", help="evaluate a summary against candidate thresholds")
    compare.add_argument(
        "--summary",
        required=True,
        help="path to summary.json or its output directory",
    )
    compare.add_argument("--format", choices=("json", "text"), default="json")
    compare.add_argument(
        "--require",
        action="append",
        metavar="METRIC",
        help="fail unless this metric passes (missing or unknown counts as failure)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "run":
        return _run_command(args)
    if args.command == "compare":
        return _compare_command(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
