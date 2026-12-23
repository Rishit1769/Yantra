FORCE-Task: T-F09-safe-recovery-plan
FORCE-Domain: runtime-host

# Goal
Define and validate a retained safe checkpoint and produce a linked recovery run proposal from approved evidence. Repository: /Users/rishitsingh/Coding /Yantra. Check current Git and relevant files first. Do not commit, push or deploy.

## Decisions already made
Approved dream_build.md lines 2634–2687 and 2752–2776 describe verified safe-boundary recovery, unresolved effects and new linked run IDs. 193db64 persists host run states and events. Reuse existing TransitionCheckpoint, Principal, RunState and the approved resource/budget/identity contracts. Scope this unit to bounded typed checkpoint metadata (immutable definition identity/digest, owner/run/task and version/cursor, permitted observation references and remaining budget) and pure recovery admission. Compare the persisted transition checkpoint digest and scope to canonical retained metadata, verify current definition/policy/authority, deny expired approvals and unresolved or unknown effects, treat missing retained required evidence as a typed user-input hold, and require an explicit new run ID and bounded new allocation before a proposed resume. No raw model buffers, secret values, new persistent schema, external calls, provider reconciliation implementation, engine wiring or auto-dispatch in this unit. Restoration and automatic approval replay are outside this operation.

## Scope and checks
Only new src/yantra/runtime/recovery.py, tests/unit/test_v1_safe_recovery.py and docs/architecture/safe-checkpoint-recovery.md. Document the trust source for supplied retained/reconciled evidence. Test owner/scope, checkpoint digest and cursor tampering, no in-flight buffers, policy/approval staleness, unresolved attempts, missing retention refs, original run unchanged and budget over-allocation. Run focused tests, Ruff check/format and strict Pyright. Report exact checks, assumptions and concise LANE NOTES.
