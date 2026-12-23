FORCE-Task: T-F09-effect-sql-authorize
FORCE-Domain: effect-recovery

## Goal
Implement the durable SQLite journal transaction A for P05 in /Users/rishitsingh/Coding /Yantra. Read Git and approved §12.5 and §13.4. Reuse fdc3215 effect contracts.

## Decisions already made
One SQL transaction binds authenticated owner/tenant, live policy and lease fence, expected version, exact effect proposal and grant evidence. Atomically consume a fresh valid approval and record the effect and attempt, claim digest and ordered authorization evidence before returning a claim. Persist digests and typed metadata only, never the raw claim or arguments. Reject stale scope and replay; rolled back transaction consumes nothing. Require trusted host-generated invocation and claim IDs and validate exact derivation against input. Keep bounded retry authority distinct from replay of an approval. Stage only transaction A with standalone private SQL helpers using supplied SQLite connections; database writer integration follows when the foundation is committed.

## Code map
src/yantra/storage/effect_contract.py contains immutable request, claim and receipt contracts. Active SQLite foundation and ephemeral state lanes own separate files. Do not edit sqlite.py or other adapters.

## Scope
Only src/yantra/storage/effect_sql.py, tests/unit/test_v1_effect_sql_authorize.py and docs/architecture/sqlite-effect-authorization.md. No connector dispatch, real effects, standalone DB servers, secrets, deployment, dependencies or existing DB migration. Use new fixture databases only. Preserve approved spec. Do not commit or push.

## Red first
Cover denial for owner/tenant, grant/epoch/fence mismatch, approval expiry/replay, attempt version conflict, injected failure rolling back approval debit and effect/attempt/claim/event, correct successful durable state and no raw claim persisted. Prove competing separate SQLite connections cannot both consume the approval.

## Checks
Focused pytest on local SQLite with actual transaction fixtures, Ruff and strict Pyright using uv.

## Parity
Use temp files and synthetic IDs only. No external effects. Explain what B/C and recovery must still verify.

## Reply
List files and exact command results with concise lane notes.
