## Goal
Wire P02 atomic execution-slice admission into the existing agent loop, preserving deterministic behavior while releasing execution capacity during provider, tool and approval waits.
## Decisions already made
Use the existing AdmissionScheduler. Accept a trusted host Principal at engine ingress (not in model payload); reuse one engine-local principal for legacy calls. Consume a scheduler execution lease for active slices, release before external waits, reacquire before processing observations or dispatch decisions. Existing provider/tool execution controls remain in place. Admission and all external awaits honor the current monotonic deadline and CancellationToken; explicitly reject elapsed time before invoking the operation. Ensure queue/refcount cleanup if cancellation races grant. Reuse existing bounded loop, state mutation/trace and usage accounting. No new tool permissions, external effects, durable state, child workflow or deployment. Preserve normal run, approval, tool, trace and terminal behavior for existing callers in this unit.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/runtime/engine.py entry points run/_run, set_state, _await; admission port in src/yantra/runtime/admission.py. Existing mock engine harness tests/unit/test_agent_engine.py. Follow §4.1–4.7 in dream_build.md 1106–1435.
## Scope
Only runtime/engine.py, focused tests/unit/test_v1_engine_admission.py, docs/architecture/agent-execution-engine.md. Preserve approved spec and disjoint work. Do not commit, push, deploy, expose credentials or modify unrelated repositories. Host execution, no isolation claims.
## Red first
At execution capacity one, wait for a controllable provider request in one run, complete another run on the same engine, then settle the first. Verify a queued run cancelled before grant never calls provider and has zero leaked reservation. Add a deadline regression ensuring no provider callback starts at elapsed time.
## Checks
Run the new tests and existing agent engine tests under a bounded timeout, followed by focused Ruff and source Pyright.
## Parity
Injected deterministic mocks and events only. No provider/writes and no OS-specific assumptions.
## Reply
At most eight lines with files, red/green tests and later state/wiring gaps.
