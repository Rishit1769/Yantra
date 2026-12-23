FORCE-Task: T-F08-atomic-state
FORCE-Domain: sqlite-persistence

## Goal
Implement actual SQLite state/event/checkpoint CAS in /Users/rishitsingh/Coding /Yantra. Read Git status, 7651d92 SQLite baseline and approved §12.4, §12.7 and §13.1. Use the existing typed transition port and committed ephemeral behavior.

## Decisions already made
Extend existing dedicated writer and short readers. One transaction verifies owner/tenant and run-state/version, appends the next event, persists optional safe checkpoint and exact replay receipt. Competing requests cannot both win a CAS; an identical retry returns the original result, changed digest fails. Add checksummed additive migration without mutating v1 history; verify v1 reopen with a consistent pre-migration backup in the scratch fixtures. Preserve baseline Storage methods, WAL, lifecycle and ownership. Distinguish schema-on-disk version from shared protocol version.

## Code map
src/yantra/storage/sqlite.py existing schema ledger/threads, memory.py for ephemeral semantics, transitions.py for request, digest and receipt. Disk reserve and effect journal workers own distinct new modules and must not be edited yet.

## Scope
Only src/yantra/storage/sqlite.py, tests/unit/test_v1_sqlite_transitions.py and docs/architecture/sqlite-storage.md. If existing migration-ledger tests need an additive-version fixture adjustment, explain precisely and preserve its checks. No runtime activation, real external effects, live database, dependencies or secrets. Preserve approved spec. Do not commit or push.

## Red first
Use temporary actual SQLite fixtures. Verify concurrency, cross-owner denial, stale/digest replay, rollback when event fails, committed checkpoints survive reopen, v1 migration accepts valid existing rows and rejects corrupt ledger, and cancellation preserves truthful settled results.

## Checks
Focused and legacy storage pytest, Ruff and strict source Pyright via uv. Report actual SQLite version/platform.

## Parity
No production workspace or platform claims. Durable external effects require later A/B/C transactions and reserve integration.

## Reply
Summarize changed files, checks and remaining obligations.
