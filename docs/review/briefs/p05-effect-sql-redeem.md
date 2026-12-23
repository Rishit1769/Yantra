FORCE-Task: T-F09-effect-sql-redeem
FORCE-Domain: effect-recovery

# Goal
Implement SQLite effect transaction B. Repository: /Users/rishitsingh/Coding /Yantra. Check Git and relevant source first. Do not commit, push or deploy.

## Decisions already made
64f8483 provides transaction A in effect_sql.py and tests with a persisted exact claim and approval. Use effect_contract.py's RedeemClaimRequest, RedeemClaimReceipt and OutboundIntent. Approved dream_build.md lines 2496–2504 and 2712–2734 anchor the exact constraints. Transaction B must atomically validate persisted claim fields/digest, authenticated scope, current policy/version/epoch, persisted live lease and expiry, conditionally redeem exactly once, advance attempt/effect and store outbound intent with ordered audit evidence. Use trusted time with fixture injection and spell out sampling inside transaction, including any implications for A. Keep external dispatch outside the transaction. Never return a second dispatch permit from a repeated request. Preserve other attempt states and fail closed.

## Code map and scope
Only src/yantra/storage/effect_sql.py, tests/unit/test_v1_effect_sql_redeem.py, docs/architecture/sqlite-effect-redemption.md, and tightly scoped regression changes to tests/unit/test_v1_effect_sql_authorize.py if needed. Durable writer wiring and settlement C are separate. Do not mutate existing schema fields in ways that erase prior evidence.

## Red first and checks
Use test cases for exact single redemption, concurrent calls with one winner, cross-owner/tenant, changed claim, replaced/expired lease, authority staleness, expired claim, rollback after partial writes, and restart persistence of outbound intent. Run Ruff check+format, uv run pyright and both authorization and redemption tests. Report exact commands, results and concise LANE NOTES.
