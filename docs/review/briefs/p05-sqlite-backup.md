FORCE-Task: T-F08-sqlite-backup-restore
FORCE-Domain: sqlite-persistence

# Goal
Implement verified SQLite backup and restore primitives. Repository: /Users/rishitsingh/Coding /Yantra. Check current Git and related files before editing. Do not commit, push or deploy.

## Decisions already made
Approved dream_build.md lines 2557–2570 and 2583–2590 require migration/restore tests and integrity_check and foreign_key_check on restore. The current SQLite writer has additive ledger version 2 in the orchestrator-reviewed transition changes. Use the standard SQLite backup API so the snapshot includes committed WAL state. Do not copy a live main file, blindly overwrite an existing DB, use public temporary filenames or treat a restored snapshot as reconciled. Restore offline to a fresh private path, validate prior to availability, handle failure without exposing a partial destination. Document platform limits.

## Code map and scope
Only src/yantra/storage/sqlite_backup.py, tests/unit/test_v1_sqlite_backup.py, docs/architecture/sqlite-backup.md. Leave sqlite.py, its tests and writer integration to the next task. Keep API usable by future storage lifecycle code. Use private project fixtures, no production data. Test integrity and FK failures, existing destinations, version/identity/event order and a backup taken with committed WAL data. Follow existing repo error and filesystem safety conventions.

## Checks
Run uv run ruff check and format check on changed Python, uv run pyright, and focused pytest. Report exact changes, test results, integration assumptions and concise LANE NOTES.
