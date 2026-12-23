FORCE-Task: T-F09-effect-sql-settle
FORCE-Domain: effect-recovery

# Goal
Implement atomic SQLite transaction C for minimal receipt, observation, event and versioned batch continuation. Repository: /Users/rishitsingh/Coding /Yantra. Check Git and relevant files before editing. Do not commit, push or deploy.

## Decisions already made
Use effect_contract.py SettleAttemptRequest, SettleAttemptReceipt and transition validators. Recently verified transaction B commits one exact redemption, outbound intent and audit event in effect_sql.py, while sampling host authority under the writer lock. Approved dream_build.md lines 2490–2509 and 2727–2776 anchor settlement and crash behavior. Use persisted exact owner/tenant/run/task/account/claim digest, persisted attempt and effect state/version, and trusted evidence provenance. Commit normalized receipt metadata, observation, ordered audit event and cursor/version CAS together. A response lost after commit must replay the exact same result without a second write or dispatch. Conflicting replays fail. For partial/unknown results preserve uncertainty and stop continuation from blindly advancing. Do not equate ACCEPTED with completion or claim a provider query happened. Start with normal post-redemption receipts. Predispatch failure authority, runtime wiring, protected reconciliation evidence and restore fencing follow as separate tasks.

## Scope
Only src/yantra/storage/effect_sql.py, tests/unit/test_v1_effect_sql_settle.py, and docs/architecture/sqlite-effect-settlement.md. If the contract cannot represent mandatory outcomes, report the exact mismatch and make only the smallest backward-compatible change with dedicated tests. Treat expiry/revocation after dispatch as a reconciliation obligation; preserve already accepted or unknown evidence.

## Checks
Test atomic commit and injected late rollback, identical replay after reopen, changed replay or claim, wrong principal and stale state/cursor, distinct accepted/verified/unknown results, and duplicate concurrent writers. Run targeted A/B/C suites, Ruff check/format and strict Pyright. Include exact results and concise LANE NOTES.
