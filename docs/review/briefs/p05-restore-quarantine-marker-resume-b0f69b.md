FORCE-Task: T-F09-restore-quarantine-marker
FORCE-Domain: sqlite-persistence

# Goal
Persist and enforce restore quarantine in the main SQLite/backup composition in /Users/rishitsingh/Coding /Yantra. Check Git status, HEAD d76a338 or newer and relevant functions first.

# Decisions already made
Approved spec 2572–2584, 2591–2594, 2607–2613, 2634–2653. A verified backup is restored to a freshly protected path through the existing staging/publish flow. Install a bounded durable quarantine marker inside the SQLite staging database, after comparing the trusted backup and before publishing. Marker records format and provenance digest/identity without paths or secrets, survives process/reopen and is fail-closed for missing expected structure/tampering. Keep the existing locked migration v1–v4 text/checksums and original source untouched. Normal writable SQLite or LocalHost open must refuse a marked destination before writers, migration, or reserve admission. The existing verify/backup admin plane can verify the marked file and preserve identity/evidence; retain a genuinely read-only/admin inspection route or test using existing safe offline snapshot verifier. No effect journal access, approval reuse, state writes or auto-resume against the marked store. Do not implement a generic unquarantine/unfence switch; this unit must preserve marker until authorized merge/invalidation is implemented separately. Preserve existing fresh destination and exact backup validation guarantees.

# Code map
sqlite_backup.restore_database staging/publish and SQLiteRestoreReport; sqlite._initialize_engine and readonly verifier; test_v1_sqlite_backup.py v1 and v4 fixtures. The authorized artifact reader worker uses disjoint files; do not touch sqlite_artifacts.py.

# Scope
src/yantra/storage/{sqlite.py,sqlite_backup.py,sqlite_restore_quarantine.py if needed}, tests/unit/test_v1_sqlite_backup.py, docs/architecture/sqlite-backup.md. No commit/push.

# Red first
Restore with committed rows and preexisting effect intent, discard transient report and verify exact durable marker across repeated normal open refusal. Verify offline integrity and row identity, previous version v1 snapshot quarantine, no data loss or source change. Fail closed on unexpected marker contents and failed staging without published destination. Keep unaffected ordinary fresh/open/backup paths unchanged.

# Checks
Focused backup, migration backup and SQLite storage suites, Ruff and strict Pyright. Report actual checks and LANE NOTES.

# Recovery delta
Prior launch interrupted. Continue from the existing dirty files and preserve all other lane output. Finish only scoped checks and LANE NOTES; orchestrator will test the staged snapshot independently.
