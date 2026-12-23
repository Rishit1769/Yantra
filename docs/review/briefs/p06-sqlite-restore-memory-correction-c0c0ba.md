FORCE-Task: T-F10-sqlite-memory-restore-ledger
FORCE-Domain: retained-memory

# Goal
Correct the reviewed retained-memory reconciliation draft in /Users/rishitsingh/Coding /Yantra. Inspect Git and scoped files before edits. Approved §§14.3–14.5 and 12.7 (2838–2877, 2559–2569).

# Evidence and changes
1. merge_restored_memory_evidence samples now before invoking attestor and never rechecks after it. Test a clock advancing past expiry during attestation. Validate the actual durable quarantine marker and freshness before invoking authority, then re-sample and refuse expiry/regressed clock before mutation. Reject malformed attestation without leaking callback data or chained errors.
2. An existing scope can have records and no epoch row. An attested empty ledger with epoch zero must be exactly replayable. Establish explicit epoch zero when missing or consistently represent the baseline; test first merge and replay.
3. Exact replay currently checks count and epoch, but returns a success receipt when the live tombstone or applied row is missing (subset checks do not require both) or supposedly revoked content/keyword/embedding was revived. Check the stored and applied ledgers exactly and prove every attested deletion remains enforced in the same transaction before returning changed=false; otherwise refuse. Test drift and preserve quarantine.
4. Refuse duplicate/malformed persisted identifiers that normalize to the same UUID rather than dropping rows in a dict. Keep work bounded.

# Scope
Only sqlite_restore_memory.py, its test and SQLite backup/memory architecture documentation. Do not edit docs/database/memory-storage.md, assigned to another lane after this initial pass. Preserve the existing draft hunk there. Do not change release, migrations, other lanes, real data, staging or commits. Run focused tests, Ruff/format and Pyright. Give LANE NOTES.
