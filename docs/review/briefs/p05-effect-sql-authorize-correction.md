FORCE-Task: T-F09-effect-sql-authorize
FORCE-Domain: effect-recovery

## Goal
Correct recovered transaction A in /Users/rishitsingh/Coding /Yantra before commit. Read current Git, effect_sql.py/tests and approved §12.5 and §13.4. First worker EXIT=0; several authority invariants were missing in review.

## Decisions already made
Approval persisted by trusted host must bind exact owner/tenant, run/task, immutable effect digest or exact proposal plus effect identity, policy and authority epoch and expiry. Require a trusted live policy/epoch and clock input and reject caller-authored time drift, stale persisted lease or approval. Preserve actual invocation ID in consumed approval (current code mistakenly records approval ID). Retry must require a predecessor with specifically durable pre-dispatch failure evidence and enforce original separately persisted bounded retry authority, never just caller-provided authority or a still-issued claim. A consumed approval remains consumed. Journal tables referencing effects must include tenant in composite foreign keys. Keep typed fail-closed responses.

## Code map
Existing effect_sql.py performs isolated SQL transaction. Reuse effect_contract.py digest/type helpers from fdc3215 without changing that file. SQLite and Node workers use disjoint files.

## Scope
Only src/yantra/storage/effect_sql.py, tests/unit/test_v1_effect_sql_authorize.py and docs/architecture/sqlite-effect-authorization.md. No commit, live effects, SQLite foundation edits, pushes or deployments. Preserve approved spec.

## Red first
Add tests for an otherwise valid approval changed to another proposal/run/account, stale authoritative epoch/time, claimed/unsettled predecessor refusal, original retry-policy mismatch, correct stored invocation ID, and cross-tenant foreign key. Keep the old genuine rollback and competing-approval tests.

## Checks
Focused pytest, Ruff, strict source Pyright with uv.

## Parity
Use synthetic disposable SQLite fixtures only. Distinguish still-pending B/C and runtime wiring.

## Reply
Summarize changes and test counts. Do not include private data.
