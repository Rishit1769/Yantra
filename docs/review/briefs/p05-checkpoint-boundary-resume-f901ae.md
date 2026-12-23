FORCE-Task: T-F09-checkpoint-boundary
FORCE-Domain: runtime-host

# Goal
Connect the existing canonical RetainedCheckpoint and durable TransitionCheckpoint contracts through a small host-only safe-boundary module in /Users/rishitsingh/Coding /Yantra. Check git status, HEAD fca23e8 or newer, runtime/recovery.py, storage/transitions.py, and existing SQLite/memory checkpoint read APIs before editing.

# Required delta
Approved spec 1010–1020, 2483–2485, 2634–2653, 2700–2705. Implement typed host helper to attach a canonical retained checkpoint to an exact transition before atomic commit, verifying trusted principal, session/run/state/version/cursor, stable protected state locator, metadata digest, and documented safe-boundary requirements. Implement exact authorized reload using the existing checkpoint lookup and an injected trusted protected retained-evidence reader; validate digest, state locator, all scope/boundary fields, and fail closed on missing/malformed/foreign/mismatched evidence. Reuse RetainedCheckpoint and existing storage invariants. Do not introduce fallback or give recovery permission to reopen a prior execution. No raw message content, tool arguments, streams, or implicit model/config input. A host-only adapter boundary with explicit safe facts is sufficient for this task; later engine wiring will decide where evidence is truly complete.

# Scope and checks
Only new src/yantra/runtime/checkpoint_boundary.py, tests/unit/test_v1_checkpoint_boundary.py, docs/architecture/safe-checkpoint-boundary.md. Cover true atomic commit+reload by real SQLite and memory for shared scope plus unchanged CAS, wrong scope/cursor/state/locator/digest, missing or corrupt retained evidence, and refusal of in-flight/partial states. Use established Pydantic/canonical codecs and existing fixtures when possible. Run targeted pytest, Ruff and strict Pyright and return actual results plus LANE NOTES. No commit/push.

# Recovery delta
The previous run was interrupted (EXIT=130). Keep existing dirty output and continue it from the current worktree. Read the partial diff before changes. Verify only scoped tests and provide reviewed LANE NOTES. Skip broad rediscovery and the full suite, which the orchestrator will run.
