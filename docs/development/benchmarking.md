# Performance Benchmarking

YANTRA includes a reproducible, stdlib-only benchmark harness under
`src/yantra/devtools/benchmark/`. It measures the performance candidates in
`dream_build.md` §29.3 and §29.7 and records raw evidence. The numbers in the
specification are **candidate thresholds, not achieved results**. No benchmark
result is claimed in repository documentation unless it comes from a committed
raw-sample file labelled with the host environment and produced by this
harness.

## Quick start

```bash
uv run python -m yantra.devtools.benchmark run --profile quick --out /tmp/yantra-bench-quick
uv run python -m yantra.devtools.benchmark compare --summary /tmp/yantra-bench-quick/summary.json
uv run python -m yantra.devtools.benchmark compare --summary /tmp/yantra-bench-quick/summary.json --format text
```

`run` writes two files in the output directory:

- `raw_samples.jsonl` — one JSON object per raw sample or trial, including
  timestamps, phase, unit, value and per-sample details.
- `summary.json` — the environment record, measurement config, deterministic
  fixture description and digests, per-metric `median`/`p95`/`worst` statistics
  (`nearest-rank` p95), failure list and instrumentation-overhead summary.

Every run prints the summary JSON to stdout and returns exit code 0 after
writing the files. `compare` evaluates a summary and exits 1 when any candidate
threshold fails; `unknown` does not count as a failure, and is never coerced to
`pass`.

## Profiles and overrides

| Profile | Purpose |
|---|---|
| `quick` | Short CI smoke; exercises startup, idle sampling, active agent, DAG and storage stages with small durations. Not a substitute for the initial protocol. |
| `initial` | Implements the §29.3 protocol shape: warm-up plus five-minute idle sample, repeated cold/warm trials, active single-agent window, sequential/parallel DAG and SQLite growth/queue measurements. |
| `extended` | Implements the §29.7 durations shape: 10 cold/warm trials, 30-minute active window and 24-hour soak (plus the bounded idle/storage checks). Intended for dedicated hosts and not run by the test suite. |

Durations can be shortened for smoke runs, for example:

```bash
uv run python -m yantra.devtools.benchmark run --profile quick \
  --out /tmp/yantra-bench-smoke \
  --cold-trials 0 --warm-trials 1 --warmup-seconds 0 \
  --idle-seconds 0.05 --active-seconds 0.02 --sample-interval 0.05 \
  --storage-events 1 --storage-latency-tasks 1 --dag-repeats 1
```

`--cold-trials 0` is allowed only as a smoke override; normal profiles use the
full stage set.

## Measurements and protocol

- **Cold core startup** — spawns a fresh child process with a fresh SQLite
  database and a fresh state directory. The child loads default configuration,
  opens the SQLite storage (including migrations on the fresh file), constructs
  the deterministic fixture engine, acquires the instance lock, starts the
  local runtime service and publishes discovery metadata. The harness measures
  wall time from process spawn to the readiness marker. Child-reported config,
  SQLite-open and service-start timings are included in the raw sample details.
- **Warm CLI startup** — a long-lived local runtime service is started once
  over local IPC. Each trial launches a fresh helper client process that
  connects to the discovered service, calls `health()` and exits. This is the
  local-IPC equivalent of a status-like CLI invocation; it does not start a
  background service.
- **Idle memory and CPU** — after the warm-up delay the harness samples the
  complete process tree (root plus descendants) at the configured interval
  (default one second). It reports root/core RSS separately from complete-tree
  RSS, plus PSS/private bytes where the platform exposes them. Idle CPU is the
  tree CPU-time delta divided by wall time, multiplied by 100, where 100 means
  one logical CPU. Unavailable metrics are `null`.
- **Active single-agent** — spawns a child running the deterministic offline
  fixture (mock model plus calculator tool) for the active window while the
  harness samples its process tree. Per-sample statistics give steady state
  (median) and peak (`worst`); explicit peak and second-half steady-state
  metrics are also emitted. Worker/browser/inference processes are not part of
  this fixture and are reported separately (or remain unknown).
- **Sequential versus parallel DAG** — runs the same bounded fan-out/fan-in
  `WorkflowDefinition` fixture at concurrency 1 and at fanout concurrency.
  Wall times are recorded separately and the deterministic node outputs digest
  must match; mismatch is recorded as a failure and assertion.
- **SQLite DB/WAL growth** — opens a fresh database, records fresh-open time
  (with migrations) and reopened-open time, appends a bounded fixture event
  series, and records database growth, WAL peak/final bytes. The migration
  figure is explicitly an estimate (fresh open minus migrated reopen) and is
  sensitive to filesystem noise; the raw open timings are reported too.
- **Storage queue latency** — concurrent ordinary `append_event` calls are
  timed from submission to commit acknowledgment. This includes SQLite writer
  queue wait where the adapter exposes it; it is not a separate queue
  instrumentation hook.
- **Soak** — only for profiles with `soak_seconds > 0` (`extended`). Samples
  the service tree for the whole window and computes tree-RSS drift between
  the first and last edge medians. Worker-lease leakage is not exposed by this
  fixture and therefore remains unknown in `compare`.
- **Environment record** — OS/build/release, architecture, Python version and
  implementation, logical and affinity CPU counts, cgroup CPU quota where
  detectable, RAM total/available, Linux memory pressure where readable, disk
  type where detectable (macOS `diskutil`, Linux rotational sysfs), git commit
  and branch, `uv.lock` SHA-256, runtime config digest, fixture digest, enabled
  optional extras, psutil availability, load average and a background-workload
  note.

The harness never launches an external model provider, GPU workload, external
database or container. `mandatory_external_services` records that static
fixture property; it is not a claim about unrelated host services.

## Output structure

The summary separates categories so child and external consumption is not
hidden:

- `core` — cold/warm startup, idle root RSS/CPU, active root RSS, static
  external-service fixture count.
- `process_tree` — complete-tree RSS/PSS/private and soak drift.
- `storage` — SQLite open/migration timings, DB/WAL growth and queue latency.
- `external_workloads` — sequential/parallel DAG measurements. Actual external
  model/network latency is not measured here and stays unknown in `compare`.

Each metric entry contains `description`, `category`, `unit`, `sample_count`,
`non_null_count`, `statistics` (`median`, `p95`, `worst`, `best`, `count`) and
a `failures` count. Top-level `failures` records stage failures with context and
`instrumentation_overhead` reports the per-sample process-tree sampler cost, also
present in each process-tree raw sample as `sampling_ms`.

## Threshold comparison

`compare` contains the candidate thresholds from §29.3 and §29.7. Each result
is one of:

- `pass` — a finite observed value satisfies the candidate comparison.
- `fail` — a finite observed value does not satisfy it.
- `unknown` — the metric or required statistic/observation is absent or null.

Thresholds are evaluated against named statistics (for example, median idle
RSS, worst active RSS, p95 startup). Latency thresholds are keyed by summary
metric arrays such as `sqlite_commit_latency_ms` with `p95`, while the result
`id` keeps the spec-facing label (`sqlite_commit_p95_ms`). Metrics that depend
on capabilities not exercised by the offline fixture (remote relay, desktop
tree, browser worker, event-loop delay, cancellation, recovery, pressure
recovery, install footprint, optional overhead, soak lease accounting) are
reported as `unknown` until a dedicated harness stage supplies them.

## Cross-platform behaviour

- **macOS** — process tree RSS/CPU from `ps`; PSS/private and cgroup quota are
  `null`; disk type from `diskutil` when available.
- **Linux** — `/proc` parsing for tree RSS/CPU and `smaps_rollup` for PSS and
  private bytes; cgroup v2/v1 CPU quota; sysfs rotational flag.
- **Windows** — `CreateToolhelp32Snapshot` plus
  `GetProcessMemoryInfo`/`GetProcessTimes` through ctypes; working set is
  reported as RSS; PSS is unavailable (`null`).

## Honest status

- Local `quick` and `initial` runs can be executed from this repository on
  macOS; the harness self-tests and quick-profile smoke test run offline with
  deterministic fixtures and no credentials.
- Multi-host matrices (2/4/8/16/24+ GB RAM, dual-core and higher, physical and
  constrained VM/container environments), Windows and Linux verification, and
  the 24-hour `extended` soak require external evidence and remain pending.
  Their thresholds must stay `unknown` until reproducible raw-sample runs are
  available with the environment record attached.
- No achieved benchmark result is asserted by this document or by the
  repository test suite.

## Gating a run on required metrics

`compare --require METRIC` (repeatable) exits non-zero unless every named
metric has status `pass`. Missing or unknown counts as failure. The FORCE
initial-performance check uses this for the §29.3 core metrics. A passing local
run is evidence for that host only (OS/arch/Python as recorded in
`summary.json`). It is not a cross-platform or multi-host result.
