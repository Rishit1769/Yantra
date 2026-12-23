"""Focused tests for the reproducible benchmark harness (dream_build §29.3/§29.7)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from yantra.devtools.benchmark.__main__ import main as benchmark_main
from yantra.devtools.benchmark.environment import environment_record
from yantra.devtools.benchmark.proc import sample_process_tree
from yantra.devtools.benchmark.stats import percentile, summarize, summarize_optional
from yantra.devtools.benchmark.thresholds import THRESHOLDS, compare_summary


def test_statistics_use_nearest_rank_percentiles() -> None:
    assert percentile([1, 2, 3, 4, 5], 50) == 3.0
    assert percentile([1, 2, 3, 4, 5], 95) == 5.0
    assert percentile(list(range(1, 101)), 95) == 95.0
    stats = summarize([1, 2, 3, 4])
    assert stats == {
        "count": 4,
        "median": 2.5,
        "p95": 4.0,
        "worst": 4.0,
        "best": 1.0,
    }
    empty = summarize([])
    assert empty == {"count": 0, "median": None, "p95": None, "worst": None, "best": None}
    assert summarize_optional([None, None])["count"] == 0
    assert summarize_optional([None, 3.5, 9.5]) == {
        "count": 2,
        "median": 6.5,
        "p95": 9.5,
        "worst": 9.5,
        "best": 3.5,
    }


def test_threshold_comparator_reports_pass_fail_and_unknown() -> None:
    summary: dict[str, object] = {
        "profile": "quick",
        "metrics": {
            "idle_core_rss_mb": {"statistics": {"median": 50.0, "p95": 50.0, "worst": 50.0}},
            "active_single_agent_rss_mb": {
                "statistics": {"median": 300.0, "p95": 300.0, "worst": 300.0}
            },
            "warm_cli_startup_seconds": {
                # The threshold evaluates p95; a missing p95 must stay unknown.
                "statistics": {"median": 0.5, "p95": None, "worst": 0.5}
            },
            "sqlite_commit_latency_ms": {"statistics": {"median": 4.0, "p95": 10.0, "worst": 20.0}},
        },
    }
    report = compare_summary(summary)
    results = {
        str(item["id"]): item
        for item in report["results"]  # type: ignore[union-attr]
        if isinstance(item, dict)
    }
    assert results["idle_core_rss_mb"]["status"] == "pass"
    assert results["active_single_agent_rss_mb"]["status"] == "fail"
    assert results["warm_cli_startup_seconds"]["status"] == "unknown"
    assert "p95" in str(results["warm_cli_startup_seconds"]["reason"])
    assert results["sqlite_commit_p95_ms"]["status"] == "pass"
    assert results["sqlite_critical_commit_p95_ms"]["status"] == "unknown"
    assert results["idle_cpu_percent"]["status"] == "unknown"
    counts = report["counts"]
    assert isinstance(counts, dict)
    assert counts["pass"] == 2
    assert counts["fail"] == 1
    assert counts["unknown"] == len(THRESHOLDS) - 3
    assert report["exit_code"] == 1

    empty_report = compare_summary({"metrics": {}})
    empty_counts = empty_report["counts"]
    assert isinstance(empty_counts, dict)
    assert empty_counts == {"pass": 0, "fail": 0, "unknown": len(THRESHOLDS)}
    assert empty_report["exit_code"] == 0
    assert all(
        isinstance(item, dict) and item.get("status") == "unknown"
        for item in empty_report["results"]  # type: ignore[union-attr]
    )


def test_environment_record_has_required_fields() -> None:
    env = environment_record(
        config={"profile": "quick", "duration": 1},
        fixture={"fixture": "calculator"},
    )
    for key in (
        "os",
        "os_build",
        "architecture",
        "python_version",
        "cpu_count_logical",
        "memory_total_bytes",
        "disk_type",
        "git_commit",
        "lockfile_sha256",
        "config_digest",
        "fixture_digest",
        "enabled_extras",
        "psutil_available",
    ):
        assert key in env
    assert isinstance(env["os"], str) and env["os"]
    assert isinstance(env["os_build"], str) and env["os_build"]
    assert isinstance(env["architecture"], str) and env["architecture"]
    assert isinstance(env["python_version"], str) and env["python_version"]
    assert isinstance(env["cpu_count_logical"], int) and env["cpu_count_logical"] > 0
    assert isinstance(env["memory_total_bytes"], int) and env["memory_total_bytes"] > 0
    assert env["disk_type"] in (None, "ssd", "hdd")
    assert isinstance(env["git_commit"], str) and len(env["git_commit"]) >= 7
    assert isinstance(env["lockfile_sha256"], str) and len(env["lockfile_sha256"]) == 64
    for digest_key in ("config_digest", "fixture_digest"):
        digest = env[digest_key]
        assert isinstance(digest, str) and len(digest) == 64
        int(digest, 16)
    assert isinstance(env["enabled_extras"], list)
    assert isinstance(env["psutil_available"], bool)


def test_process_tree_sampler_includes_child_process() -> None:
    grandchild_script = "import time; time.sleep(30)"
    parent_script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        f"{grandchild_script!r}])\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(30)\n"
    )
    parent = subprocess.Popen(
        [sys.executable, "-c", parent_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=(os.name != "nt"),
    )
    child_pid: int | None = None
    try:
        assert parent.stdout is not None
        line = parent.stdout.readline().strip()
        child_pid = int(line)
        sample = sample_process_tree(parent.pid)
        assert parent.pid in sample.pids
        assert child_pid in sample.pids
        assert sample.tree_rss_bytes is not None and sample.tree_rss_bytes > 0
        if sample.root_rss_bytes is not None:
            assert sample.tree_rss_bytes >= sample.root_rss_bytes
        assert sample.sampling_seconds >= 0.0
        if sample.tree_pss_bytes is not None:
            assert sample.tree_pss_bytes >= 0
        if sample.tree_private_bytes is not None:
            assert sample.tree_private_bytes >= 0
        self_sample = sample_process_tree(os.getpid())
        assert os.getpid() in self_sample.pids
    finally:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(parent.pid)],
                capture_output=True,
                check=False,
            )
        else:
            try:
                os.killpg(os.getpgid(parent.pid), signal.SIGKILL)
            except OSError:
                parent.kill()
        try:
            parent.wait(timeout=5)
        except subprocess.TimeoutExpired:
            parent.kill()
        if child_pid is not None and os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/PID", str(child_pid)],
                capture_output=True,
                check=False,
            )


def test_quick_profile_cli_tiny_run_under_five_seconds(
    tmp_path: Path, capsys, record_property
) -> None:
    out_dir = tmp_path / "bench"
    started = time.perf_counter()
    code = benchmark_main(
        [
            "run",
            "--profile",
            "quick",
            "--out",
            str(out_dir),
            "--cold-trials",
            "0",
            "--warm-trials",
            "1",
            "--warmup-seconds",
            "0",
            "--idle-seconds",
            "0.05",
            "--active-seconds",
            "0.02",
            "--sample-interval",
            "0.05",
            "--storage-events",
            "1",
            "--storage-latency-tasks",
            "1",
            "--dag-repeats",
            "1",
        ]
    )
    elapsed = time.perf_counter() - started
    assert code == 0
    # The 5 s target applies to controlled hosts. Shared GitHub-hosted runners only
    # get a functional timeout; their timings are recorded, not judged (S1-D02).
    record_property("quick_profile_seconds", round(elapsed, 3))
    hosted = os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    assert elapsed <= (10.0 if hosted else 5.0)
    capsys.readouterr()
    assert (out_dir / "raw_samples.jsonl").is_file()
    summary_path = out_dir / "summary.json"
    assert summary_path.is_file()
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["profile"] == "quick"
    assert summary["environment"]["config_digest"]
    assert summary["environment"]["fixture_digest"]
    assert summary["failures"] == []
    assert summary["assertions"]["dag_same_outcome"] is True
    assert summary["metrics"]["warm_cli_startup_seconds"]["non_null_count"] == 1
    assert summary["metrics"]["idle_core_rss_mb"]["non_null_count"] >= 1
    assert summary["metrics"]["active_single_agent_rss_mb"]["non_null_count"] >= 1
    assert summary["metrics"]["sqlite_commit_latency_ms"]["non_null_count"] == 1
    groups = summary["groups"]
    assert {"core", "process_tree", "storage", "external_workloads"} <= set(groups)
    raw_lines = (out_dir / "raw_samples.jsonl").read_text(encoding="utf-8").splitlines()
    assert raw_lines
    parsed_lines = [json.loads(line) for line in raw_lines]
    assert any(line["metric"] == "idle_process_tree_sample" for line in parsed_lines)
    raw_digest = summary["raw_samples_sha256"]
    assert isinstance(raw_digest, str) and len(raw_digest) == 64

    compare_code = benchmark_main(["compare", "--summary", str(summary_path), "--format", "text"])
    assert compare_code in (0, 1)
    report = compare_summary(summary)
    assert report["counts"]["fail"] >= 0
    assert isinstance(report["results"], list)


def test_compare_cli_handles_missing_summary(tmp_path: Path, capsys) -> None:
    code = benchmark_main(["compare", "--summary", str(tmp_path / "missing.json")])
    assert code == 2
    captured = capsys.readouterr()
    assert "could not read summary" in captured.err


def test_compare_require_fails_on_unknown_metric(tmp_path: Path) -> None:
    summary = tmp_path / "summary.json"
    summary.write_text(json.dumps({"schema_version": 1, "metrics": {}}), encoding="utf-8")
    assert (
        benchmark_main(["compare", "--summary", str(summary), "--require", "idle_cpu_percent"]) != 0
    )
