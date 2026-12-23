FORCE-Task: T-F09-effect-reconcile
FORCE-Domain: effect-recovery

# Goal
In /Users/rishitsingh/Coding /Yantra review current Git and scope, then close the runtime effect reconciliation gap under approved lines 2644–2653 and 2727–2777. Focus on the verified recovery proposal boundary after authoritatively retained provider evidence or human review. Separate SQLite worker owns all restore/storage files.

# Decisions already made
Reuse existing recovery journal classification, canonical exact identities, checkpoint and trusted evidence ports. Preserve separate unknown, accepted, confirmed, partial and failed outcomes. Unknown can never authorize a replay. New recovery run must link to original and have explicit budget; do not reopen original. Where an authorized evidence input needed for actual reconciliation is absent, preserve fail-closed behavior and document the precise gap. No connector/network probing or external writes. Preserve approved spec.

# Code map
src/yantra/runtime/recovery.py, recovery_journal.py, checkpoint runtime and existing storage evidence reader. Keep changes outside engine host composition unless necessary and inside the listed scope.

# Scope
Only src/yantra/runtime/recovery.py and recovery_journal.py, focused recovery tests, docs/architecture/safe-recovery.md or the existing recovery docs. No changes to SQLite restore/PG/other lanes. Never stage, commit, push, deploy or expose credentials.

# Red first
Foreign or stale evidence, an unauthenticated caller assertion, and unknown cannot authorize a retry. Validate exact scoped trusted evidence and durable recovery proposal behavior through actual public entry points.

# Checks
Run recovery journal, safe recovery, checkpoint and runtime recovery tests plus Ruff and Pyright.

# Parity
No weakening of durable journal admission, policy checks, or pre-dispatch retry authority.

# Reply
Report exact changes, checks and LANE NOTES.
