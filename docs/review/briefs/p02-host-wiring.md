## Goal
Connect the independently verified P02 HostCapacityController to the existing AgentExecutionEngine admission path, using §4.5–4.7. Keep the legacy embedded call path compatible.
## Decisions already made
Add an optional trusted host_capacity controller argument. Enable it only with an explicit AdmissionScheduler. Refresh capacity before the run's first admission, after final settlement, and on one shared bounded maintenance task while the engine has candidate/running work. Use policy sampling interval; no per-run idle polling when the engine has no work. Deadline/cancellation must interrupt the caller wait but not a shared in-flight OS probe. Cleanup must release leases first, and shutdown/last-run completion must not leave an orphan poll task. Diagnostics contain safe reasons only. Do not change tool effect authorization, provider transports, selected model/limits, or existing trace schema. Existing constructor without controller remains deterministic and offline.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/runtime/engine.py has run/_run, execution lease and _await. Host API in src/yantra/runtime/host_capacity.py has on_admission, on_completion, busy_tick. Scheduler in runtime/admission.py. Existing test harness tests/unit/test_v1_engine_admission.py. Approved source lines 1253–1435.
## Scope
Only src/yantra/runtime/engine.py, tests/unit/test_v1_engine_admission.py and docs/architecture/agent-execution-engine.md. Preserve approved spec. Do not commit, push, deploy, expose credentials, or modify other repositories. Host execution, no isolation claims.
## Red first
Test initial injected capacity is applied before provider effects, saturation leaves existing lease intact during refresh, sampling failure falls to a single light slot, and shared busy maintenance is reclaimed when all calls settle. Use event barriers and injected observations. Check no provider callback after admission deadline or cancellation.
## Checks
Run bounded focused pytest for engine admission, host capacity, and existing agent engine tests. Ruff lint/format and Pyright with the explicit uv interpreter.
## Parity
Mock host measurements; live macOS sampler verified separately. No live providers.
## Reply
At most eight lines reporting files, red/green checks and any remaining integration gaps.
