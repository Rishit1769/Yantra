FORCE-Task: T-F09-durable-effect-coordinator
FORCE-Domain: effect-recovery

# Goal
Correct the reviewed existing draft in /Users/rishitsingh/Coding /Yantra. Use the current dirty coordinator files as your starting point. Check git status, HEAD and the existing relevant files before editing. The prior run exited 0; preserve reviewed A/B/C scaffolding.

# Scope
Only src/yantra/runtime/durable_effects.py, tests/unit/test_v1_durable_effect_coordinator.py, docs/architecture/durable-effect-coordinator.md. Preserve sqlite_effects forwarding and every other file. No commits. Use fixtures only.

# Required delta
Spec 1190–1225 (deadline and cancellation), 2634–2678 and 2680–2776 (evidenced recovery, A/B/C). A synchronous unbounded executor blocks the event loop and can hold the run past the absolute deadline. Make the trusted executor natively async and bound its await by the same deadline, pass the deadline to that trusted executor, cancel/drain or observe a late task safely, and on timeout or cancellation after confirmed B attempt an UNKNOWN settlement on the reserved lane. Preserve normal task cancellation semantics after recording. An executor may provide valid UNKNOWN evidence; ensure the coordinator reports a typed UNKNOWN, never constructs SETTLED with an UNKNOWN receipt. Guard malformed return types before attributing evidence. Ensure A confirms exact passed invocation and claim identifiers and B binds the exact returned claim. Validate a C response before reporting settled. Ensure timeout before scheduling does not leak an unawaited coroutine and invalid/infinite deadlines fail closed. Existing storage and effect contracts remain authoritative.

# Checks
Add focused tests for a hanging async executor, real cancellation during dispatch, wrong invocation and claim identifiers in A, malformed receipt and valid UNKNOWN, and absence of unawaited coroutine warnings. Re-run focused suite, Ruff, strict Pyright. Return actual results and concise LANE NOTES.

# Recovery delta
The previous run was interrupted (EXIT=130). Keep existing dirty output and continue it from the current worktree. Read the partial diff before changes. Verify only scoped tests and provide reviewed LANE NOTES. Skip broad rediscovery and the full suite, which the orchestrator will run.
