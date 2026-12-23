FORCE-Task: T-F09-checkpoint-runtime-evidence
FORCE-Domain: runtime-host

# Goal
Correct the existing scoped engine checkpoint draft in /Users/rishitsingh/Coding /Yantra. Inspect Git and current checkpoint worker diff before edits. Preserve reviewed storage/reload structure and unrelated work.

# Decisions already made
Spec 2634–2653. Once an opt-in safe checkpoint boundary is selected, failure to publish/attach its evidence must not silently commit the same transition without the checkpoint. Fail closed with an existing typed storage or deadline error, and preserve no-opt-in normal behavior. Recovery and run journal must share the exact LocalHost storage view; reject a checkpoint runtime attached to a different open host/store even when principal fields match. If model token usage is missing/incomplete, do not claim the unmeasured budget as remaining. Keep exact durable source refs and no model payload. Do not broaden automatic resume or provider authority.

# Scope
Only the existing checkpoint worker's four files. No commit/push. Do not edit other lanes.

# Red first
Real SQLite fixture with same principal, distinct host DBs: wrong host/runtime attachment is refused before model or checkpoint writes. Inject protected evidence publication failure at the opted-in safe boundary: confirm no ordinary state advance and no committed checkpoint. Verify unknown usage cannot create a positive retained token allowance.

# Checks
Focused checkpoint/engine, Ruff and strict Pyright. Report actual checks and LANE NOTES.
