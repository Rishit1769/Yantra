FORCE-Task: T-F08-sqlite-migration-backup
FORCE-Domain: sqlite-persistence

# Goal
Require verified pre-migration SQLite snapshot before upgrading an existing ledger. Repository: /Users/rishitsingh/Coding /Yantra. Check Git and related files before edits. Do not commit, push or deploy.

## Decisions already made
See approved dream_build.md 2311–2341 and 2580–2590. f64370a has single SQLite writer thread and local writer PRAGMA verification; fa0f550 has additive v2 SQL under exclusive migration transaction; 0e31bc9 has tested SQLite backup/restore. Gate migrations under exclusive writer ownership and keep backup before the first migration statement. Preserve existing migration SQL/checksums. Neither initial creation nor an already current valid schema needs an extra backup. Use backup API from a connection that can obtain a stable committed snapshot without self-deadlock while another writer is excluded, including rollback mode where safely supportable. On any failure, start no runtime writer and leave old ledger unchanged. Use private sibling destination, no overwrite, sanitized errors, no illicit symlink traversal. If a home path/privileges cannot prove backup safety, fail closed. Do not change quiet-open mode to anonymous database. WAL pressure, emergency reserve, restore fencing and a host lifetime lock if needed separately remain tracked.

## Scope and checks
Allowed sqlite.py, sqlite_backup.py only where needed, tests/unit/test_v1_sqlite_migration_backup.py, existing SQLite migration tests if fixture changes are necessary and docs/architecture/{sqlite-storage,sqlite-backup}.md. Test v1 to v2 actual backup identity/order, corrupted or unverified backup preventing upgrade, old DB remains independently readable on failure, no backup on fresh/current DB, concurrent attempts safely serialized and rollback mode if verified. Run relevant tests, Ruff and strict Pyright. Report exact commands and concise LANE NOTES.
