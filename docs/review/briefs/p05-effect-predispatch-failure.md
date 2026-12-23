FORCE-Task: T-F09-effect-predispatch-failure
FORCE-Domain: effect-recovery

# Goal
Implement a SQLite journal path that proves and records non-dispatch before any bounded retry. Repository: /Users/rishitsingh/Coding /Yantra. Inspect Git and related files first. Do not commit, push or deploy.

## Decisions already made
a6162c5 samples current authority under the lock in A/B; C settles outcomes. Approved dream_build.md lines 2712–2737 and 2750–2776 define predispatch results. For this unit implement the provable after-A/before-B case only: atomically verify the exact authenticated effect/attempt/claim in CLAIMED state, that no outbound intent exists, and an expected version plus live authority/fence, then revoke that dispatch path by a CAS transition to PRE_DISPATCH_FAILED, persist bounded trusted evidence and append ordered event. A can then issue a new invocation only with its required previously persisted original retry authority. Never infer non-dispatch after B; a redeemed claim without trusted executor evidence stays unavailable for this path. Avoid minting retry authority from caller request or inventing provider acknowledgments. The later host lifecycle task owns provisioning original grants and executor classification after B.

## Scope and checks
Only effect_sql.py, new tests/unit/test_v1_effect_sql_predispatch.py, docs/architecture/sqlite-effect-predispatch.md. Changes to existing contract only if demonstrably required and tested. Add focused tests for durable proof, races with B yielding one winner, rollback, after-B rejection, exact claim/scope/fence/version mismatch, and bounded retry requiring separately persisted original authorization. Run A/B/C and focused tests, Ruff and strict Pyright. Report exact results and concise LANE NOTES.
