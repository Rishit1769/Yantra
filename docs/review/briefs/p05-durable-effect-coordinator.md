FORCE-Task: T-F09-durable-effect-coordinator
FORCE-Domain: effect-recovery

# Goal
Connect A/B/C for one exact host-approved effect through the real SQLite journal. Repository: /Users/rishitsingh/Coding /Yantra. Inspect current Git and related files first. Do not commit, push or deploy.

## Decisions already made
Spec dream_build.md lines 1199–1215, 2490–2509 and 2710–2776. e3641fe runs A/B/C on the actual scoped writer and measured reserve; 5d0620a adds optional host-verified OriginalRetryGrant. Implement a small new host-only coordinator using typed immutable approval/effect/lease/proposal evidence. Forward the original grant through the typed journal where supplied. Never invoke the trusted exact executor before A and B confirm and the authenticated dispatch deadline/cancellation still permit it. Dispatch outside every SQL transaction, with the exact committed claim, target/operation and immutable argument/proposal digest. Use a single monotone deadline plus finite settlement allowance. Return success/outcome only after C confirms. Failure, timeout or cancellation after B is conservatively unknown unless existing trusted proof applies; use the reserved lane to persist eligible minimal uncertainty, or surface a typed unknown if storage cannot confirm it. Do not auto-retry, replay a redeemed claim, call real network, enable broad runtime dispatch or alter engine.py. Future normal runtime integration may only supply a trusted sealed executor. Use local controlled fixtures.

## Scope and checks
Only new src/yantra/runtime/durable_effects.py, small typed forwarding in src/yantra/storage/sqlite_effects.py, new tests/unit/test_v1_durable_effect_coordinator.py and docs/architecture/durable-effect-coordinator.md. Include fail-before-A/B, commit order, exact fake executor, duplicate claim, cancellation around dispatch, after-B unknown, C failure, and full A/B/C through the real writer fixture where practical. Keep work bounded and types stable. Run focused pytest, Ruff and strict Pyright. Report exact checks and concise LANE NOTES.
