FORCE-Task: T-R-INITIAL-PERFORMANCE
FORCE-Domain: performance

# Goal
Repository: /Users/rishitsingh/Coding /Yantra (path has a space). Implement a reproducible benchmark harness for dream_build.md §29.3 (lines 4765-4827) and §29.7 (lines 4918-5023); read them first. The targets are candidates, not claims. Never write a number into docs as an achieved result unless it came from a raw-sample file produced by the harness and is labelled with host/environment. Do not edit dream_build.md.

# Decisions
- Package src/yantra/devtools/benchmark/ (stdlib only; use psutil only if already a dependency, otherwise use per-OS stdlib fallbacks: /proc on Linux, `ps` on macOS, and on Windows `tasklist` or ctypes GetProcessMemoryInfo; mark unavailable metrics null).
- Measurements:
  - cold core startup: launch to readiness, including SQLite open and config; migrations reported separately.
  - warm CLI startup: against an existing runtime service over local IPC, using repeated fresh `yantra status`-like invocations or the service health call.
  - idle core memory (RSS; plus PSS/private where available) and idle CPU (CPU-time delta / wall × 100) over a configurable window (default 300 s), sampling the complete process tree every second.
  - active single-agent: a deterministic mock model plus fixture tool task, giving peak and steady state.
  - sequential vs parallel DAG with the same outcome.
  - SQLite DB/WAL growth.
  - storage queue latency where it is exposed.
- The environment record includes: OS/build, arch, Python, CPU count/quota, RAM, disk type if detectable, git commit, lockfile sha256, config and fixture digest, and enabled extras.
- Output: raw samples JSONL plus a summary JSON with median/p95/worst, failures and instrumentation overhead. Separate core, process tree and external workloads.
- Add a CLI entry point: `uv run python -m yantra.devtools.benchmark run --profile quick|initial|extended --out <dir>`.
  - quick: short durations for CI smoke.
  - initial: the §29.3 protocol.
  - extended: the §29.7 durations (10 trials, 30 min active, 24 h soak; documented, not run in tests).
- A `compare` subcommand evaluates a summary against the candidate thresholds from the spec. It reports pass/fail/unknown per metric and never coerces missing to pass.
- Tests (tests/unit/test_v1_benchmark.py): run the quick profile with tiny durations (≤5 s total); check statistics math, the threshold comparator's unknown handling, the environment record fields and the process-tree sampling of a child process.
- docs/development/benchmarking.md: the protocol and the honest status. Local quick/initial runs are possible. Multi-host matrices (2-24+ GB, VM/container, Windows/Linux) and 24 h soak are pending external evidence.

# Scope
src/yantra/devtools/benchmark/**, tests/unit/test_v1_benchmark.py, docs/development/benchmarking.md. Do not touch src/yantra/tools or scripts/verify_clean_install.py.

# Checks
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q tests/unit/test_v1_benchmark.py && uv run python -m yantra.devtools.benchmark run --profile quick --out /tmp/yantra-bench-quick && uv run pytest -q

# Reply
Files, test counts, quick-profile summary (verbatim JSON), deviations, LANE NOTES. Do not commit.
