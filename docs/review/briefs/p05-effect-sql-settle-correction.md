FORCE-Task: T-F09-effect-sql-settle
FORCE-Domain: effect-recovery

# Goal
Correct the reviewed transaction C changes before verification. Repository: /Users/rishitsingh/Coding /Yantra. Check current Git and preserve good uncommitted changes. Do not commit, push or deploy.

## Delta
Approved dream_build.md lines 2495–2509 and 2723–2776. Current cursor can insert at any next_position, skip later positions and advance for unrelated proposal digests. Require exactly one slot and equality to the persisted attempt/effect proposal digest at the prior position before changing the cursor. Identity and immutable batch evidence must match, with first settlement starting at position zero. For evidence after policy revision/epoch revocation, persist the authenticated observation and receipt with its original scoped binding and freeze continuation; a stale authority must never enable dispatch or advancement but must not discard already occurred evidence. Preserve exact replay after authority change even when original request asked for continuation. Document and regression-test this behavior. Only trusted internal calls are allowed and observed evidence must not predate committed outbound intent. Check the AttemptState contract mismatch. Apply the smallest consistent transition change or require an explicit durable OUTBOUND_STARTED transition without falsely claiming the network call happened. Keep receipt and cursor in the transaction with late rollback.

## Scope and checks
Only effect_sql.py, effect_contract.py if genuinely necessary, tests/unit/test_v1_effect_sql_settle.py and focused effect contract tests if necessary, docs/architecture/sqlite-effect-settlement.md. Test cursor skip/mismatch, replay after authority change, evidence before durable intent, and legitimate committed evidence during revocation with an unchanged cursor. Run targeted contract and A/B/C tests, Ruff, Pyright. Report exact commands, assumptions and concise LANE NOTES.
