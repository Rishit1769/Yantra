## Goal
Emit approved v1 execution states through the existing scheduler-backed AgentExecutionEngine path. Source dream_build.md §4.2–4.4 (1126–1246).
## Decisions already made
Keep the legacy embedded path without an admission scheduler compatible. For the scheduler-backed path, use CREATED -> READY; record RESOURCE_BLOCKED when a feasible request must queue, return to READY before RUNNING; after model/tool settlement transition through READY before RUNNING. Keep ordered wait and settlement evidence. Use distinct BUDGET_EXHAUSTED and DEADLINE_EXCEEDED for scheduler-backed results with no unresolved effects; preserve legacy result behavior for unscheduled callers. Approval paths retain existing exact dispatch and later durable recovery scope. Use the already verified RunState contract, preserve package/API callers and normal direct processes. Leave genuine unknown external effect settlement to the journal and later phases. Handle terminal result and actual trace consistently.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/runtime/engine.py run/_run and trace functions. src/yantra/core/states.py v1 transitions. tests/unit/test_v1_engine_admission.py and test_agent_engine.py.
## Scope
Only runtime/engine.py, tests/unit/test_v1_engine_states.py, docs/architecture/agent-execution-engine.md, and existing tests/unit/test_v1_engine_admission.py where intentionally superseded scheduler-backed states require explicit updates. Preserve approved spec and unrelated files. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Test scheduler-backed ready/run/wait/ready/run ordering, blocked queued transition using controlled reservation, explicit deadline and budget terminals, and unchanged unscheduled result compatibility. No blind changes to old assertions.
## Checks
Run bounded focused pytest for state/engine suites, Ruff check/format, strict Pyright explicit uv interpreter.
## Parity
Deterministic offline mocks and event gates. No live providers.
## Reply
At most eight lines with semantic changes, red/green counts and integration remaining.
