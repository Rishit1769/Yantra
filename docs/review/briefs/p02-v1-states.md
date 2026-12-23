## Goal
Extend the existing run-state contract to represent the v1 run/task states and version rules in approved dream_build.md §4.2–4.3 (1126–1203).
## Decisions already made
Extend RunState with ready/resource-blocked, waiting children/retry and distinct deadline/budget/outcome-unknown terminals. Preserve older serialized queued/suspended enum values and tested legacy transitions for compatibility. New transitions must follow the state table; terminal states never reopen. Treat cancellation/deadline with an unresolved external effect as outcome-unknown at the later runtime settlement boundary; do not implement effect tracking here. Preserve RunStateRecord and transition_state signatures for existing callers; accept optional expected_version and reject mismatches with the existing typed conflict/error conventions. Mutable writers must compare and set under their own lock/transaction; a pure transition helper must not claim concurrency control. Document distinction and runtime wiring status.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/core/states.py (enum, table and RunStateRecord); src/yantra/core/errors.py existing errors; tests/unit/test_states.py. Approved source lines 1126–1203.
## Scope
Only src/yantra/core/states.py, tests/unit/test_v1_states.py and docs/architecture/state-machine.md. Keep sibling engine edits and approved spec intact. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Test all new terminal states reject all outgoing transitions, valid wait to ready / retry / child join, expiry/cancellation on nonterminal states, stale version rejects and legacy states still parse.
## Checks
Run focused pytest for old and new state tests, Ruff lint/format and strict Pyright explicit uv interpreter.
## Parity
Offline pure contracts. No operating system services.
## Reply
At most eight lines with files, red/green checks and any remaining integration tasks.
