FORCE-Task: T-F09-engine-durable-dispatch
FORCE-Domain: effect-recovery

# Goal
Correct the reviewed partial engine integration in /Users/rishitsingh/Coding /Yantra. Inspect HEAD, Git status, current engine and effect helper diff. Preserve the reviewed approval preview and no direct fallback.

# Decisions already made
Spec 1205–1225 and 2705–2740. UNKNOWN must durably terminalize the run as OUTCOME_UNKNOWN and stop subsequent tool calls and model turns. Use an internal trusted classification, never a model-generated result code. Cooperative cancellation or deadline during/after possible B must not be reported as safely cancelled/failed; a conservative unknown terminal state is correct when B confirmation or settlement is unavailable. Preserve true pre-dispatch refusal and existing non-consequential behavior. Use exact scoped current LocalHost effects support as the journal authority for this host-backed run; legacy engine.run without a host and unconfigured/foreign/memory host must fail before dispatch. Prepare the trusted per-invocation sealed executor from the exact approved current registration and validated argument snapshot. Recheck registration, policy decision and validated digest before execution of the matching sealed call. It must never route through the old direct dispatcher or accept a generic externally configurable handler. The host-provided operation must match exact name/version, target, invocation and proposal/argument digest. Bound capability and approval/lease provisioning by the existing absolute deadline and do not continue if outcome could be unresolved. Leave privileged/unverified isolation denied. Keep one controlled operation fixture; no provider integration or retry. Avoid introducing more state than required. Use existing TOOL_FAILURE termination reason if needed, with authoritative RunState.OUTCOME_UNKNOWN.

# Scope
Only src/yantra/runtime/{engine.py,engine_durable_effects.py}, tests/unit/test_v1_engine_durable_effects.py, docs/architecture/engine-durable-effects.md. No edits to shared coordinator, host or artifacts. No commit/push.

# Red first
Real host test: after unknown receipt there is no second model turn or sibling tool dispatch, persisted terminal is OUTCOME_UNKNOWN; after interactive cancellation once sealed executor entered, C records unknown and run is not safely cancelled. No effect with no host/foreign journal or altered approved registered args. Known controlled fixture still dispatches once with matching validated args after real A/B commits and only reports outcome after C. 
# Checks
Targeted engine + existing exact and approval suites, Ruff, strict Pyright. Report any narrow limitation and concise LANE NOTES.

# Recovery delta
Prior launch interrupted. Continue from the existing dirty files and preserve all other lane output. Finish only scoped checks and LANE NOTES; orchestrator will test the staged snapshot independently.
