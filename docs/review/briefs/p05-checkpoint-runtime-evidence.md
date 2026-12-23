FORCE-Task: T-F09-checkpoint-runtime-evidence
FORCE-Domain: runtime-host

# Goal
Compose a usable opt-in local checkpoint write/reload at a settled ordinary engine boundary in /Users/rishitsingh/Coding /Yantra. Check Git status, HEAD contains 3b29d03 and a6967bd, and read relevant functions before editing.

# Decisions already made
Approved spec 2634–2653 and 2700–2705. Use committed SafeCheckpointBoundary and RetainedCheckpoint, the ordered transition CAS and principal-bound artifact storage. Keep host-provided definition/policy/authority, retained safe observations, task identity and bounded remaining budget verified and explicit. The engine itself determines whether the boundary is settled (no pending invocation, model stream or open effect). Do not let a callback claim an unsafe runtime boundary is safe. Persist bounded canonical safe metadata through scoped protected artifact writer first, then bind exact state version and event cursor to that reference using the existing transition CAS. Metadata reference cannot depend on hashing a document that contains itself; use an opaque protected artifact UUID locator. Read via the same scoped store with a live lease and read authorization, and release the acquired lease after bounded revalidation. Restore loads only exact committed checkpoint evidence. A failed write/time budget/CAS does not advance the run or expose an uncommitted checkpoint; preserve default behavior when opt-in is absent. Never save model messages, tool args, credentials or raw outputs. No auto-replay or authority to release restore quarantine. One settled boundary with a working local reload is this unit.

# Code map
runtime/engine.py _RunTransitionJournal.commit/set_state and safe model-loop/tool-settled boundaries; runtime/checkpoint_boundary.py SafeCheckpointBoundary; runtime/recovery.py RetainedCheckpoint; storage/sqlite_artifacts.py verified read and scoped publish.

# Scope
Only src/yantra/runtime/{engine.py,checkpoint_runtime.py}, tests/unit/test_v1_checkpoint_runtime.py and docs/architecture/checkpoint-runtime.md. Do not touch artifact storage files that the sweep worker may own. No commit/push.

# Red first
Use a controlled real SQLite host with a protected artifact store. Verify metadata is loadable after reopen with matching owner/digest/version/cursor after a settled boundary, no checkpoint on in-flight or partial calls, and failed/foreign/tombstoned/corrupt evidence cannot be used. Tests also preserve absent-opt-in behavior.

# Checks
Targeted checkpoint and engine tests, Ruff and strict Pyright. Report actual results and LANE NOTES, including any constrained safe boundary.
