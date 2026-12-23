FORCE-Task: T-F09-restore-artifact-revocations
FORCE-Domain: sqlite-persistence

# Goal
In /Users/rishitsingh/Coding /Yantra, check Git and exact files before editing. Implement a bounded atomic application of attested current artifact deletions in quarantined SQLite restore, spec 2605–2612. dc85913 verified later-only effect claims.

# Decisions already made
Existing generic digest tombstones cannot safely identify a scoped alias, so use exact current retained artifact identity/version/digest/lineage as trusted host data, bound to the same restore marker, inventory and proposal scope. Reuse artifact tombstone validation and CAS within the restore writer transaction. No cross-scope or same-content cross-reference deletion, physical unlink, network, authority self-attestation or quarantine release. Preserve stored revocation evidence and deny access through normal metadata state. Where approved input lacks enough artifact authority, fail closed and explain. Keep host retained source composition and final authorized release pending.

# Code map
sqlite_restore_retained_evidence.py, artifact_metadata.py, SQLite backup docs and scoped tests. No runtime changes; other lane owns host.

# Scope
Only src/yantra/storage/{sqlite_restore_retained_evidence,artifact_metadata}.py, relevant new tests and docs/architecture/sqlite-backup.md. Do not edit existing migrations. Never stage, commit, push, deploy or expose credentials.

# Red first
Signed-off host evidence for exact artifact tombstones metadata atomically, stale or foreign input rolls back all work, duplicate content alias survives, and ordinary restore open remains denied.

# Checks
Focused SQLite restore, artifact, backup suites and Ruff/Pyright.

# Parity
Preserve writer serialization, digest evidence, typed refusals and documented platform checks.

# Reply
Actual counts, remaining boundaries, LANE NOTES.
