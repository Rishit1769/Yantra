FORCE-Task: T-F10-sqlite-memory-restore-release
FORCE-Domain: retained-memory

# Goal
In <repo> require current retained-memory deletion proof before existing SQLite restore release can retire quarantine. Inspect Git and scopes before editing. Approved 14.3–14.5 (2838–2877) and 12.7 (2559–2569). 9f09f42 provides attested quarantined-copy reapplication and exact replay.

# Design constraints
Reuse the existing release transaction and all effect, run, artifact and generic revocation checks. Detect remaining retained-memory scopes in a bounded query over primary state and durable ledger, including surviving content/index/tombstones/epoch; do not assume no memory merely because the merge tables are absent. Preserve releases for genuinely memory-empty backups. Existing release supports one authenticated owner/tenant: refuse broader or unverifiable scope rather than extending authority. For memory, bind exact durable merge evidence and state to the release, require fresh host-owned attestation of the exact ledger/marker/scope and complete deletion state inside the held lock, and validate expiry again after callbacks. Prefer sharing the read-only exact replay proof helper with sqlite_restore_memory; do not call a nested writer or auto-merge during release. The trusted current ledger must match the durable merge and verify real tombstone, derived content and index deletion before marker removal. Preserve record audit evidence and tests with no memory. No serving or release on partial/stale/corrupt/foreign evidence.

# Scope and verification
Only src/yantra/storage/{sqlite_restore_release,sqlite_restore_memory}.py and relevant focused SQLite restore tests, architecture/sqlite-backup and memory-engine docs. No schema migration, production restore, default runtime change, credentials, staging or commit. Test memory-bearing denial before merge; exact trusted-release success after merge; denial for wrong scope, missing or stale authority, newer deletion ledger, revived payload and unchanged quarantine on failure. Exercise existing memory-empty release, effect/artifact coverage and reload. Run targeted pytest/Ruff/Pyright. Report known limits and LANE NOTES.
