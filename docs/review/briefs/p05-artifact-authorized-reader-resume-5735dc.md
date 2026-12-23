FORCE-Task: T-F08-artifact-authorized-reader
FORCE-Domain: artifact-persistence

# Goal
Expose one trusted principal-bound verified artifact byte read through the SQLite artifact composition at /Users/rishitsingh/Coding /Yantra. Check git status, HEAD d76a338 or newer and the exact artifact modules. The independent restore unit owns sqlite.py and sqlite_backup.py.

# Decisions already made
Approved spec 1079–1103, 2453–2457, 2601–2607. Use the established SQLiteArtifactStore bounded reader pool and existing read_artifact_bytes pre/post reauthorization. Bind protected reader/root and one trusted authority sampler at trusted host composition, not in model/caller transport. A read uses one existing exact live lease issued by the artifact writer against active owner/tenant/version/digest. Lease may protect bytes for in-flight read but never authorizes them or defeats tombstones, epoch drift, revoked lineage, mismatched/expired lease or an invalidated dependency. Validate the lease in fresh snapshots and refuse if it is no longer usable at result return. No payload/locator disclosure before existing authorization and full byte verification. Preserve partial-byte rejection, return typed bounded results and preserve current admin metadata API. No network, purge, generic callbacks, new migration or filesystem path out of trusted scope. Do not widen trusted host inputs.

# Scope
Only src/yantra/storage/{sqlite_artifacts.py,artifact_read.py}, new tests/unit/test_v1_sqlite_artifact_reads.py and docs/architecture/sqlite-artifact-reads.md. Do not edit sqlite.py, sqlite_backup.py, manifest or other lanes. No commits/push.

# Red first
Real temporary SQLite and artifacts. Valid lease+authority returns exact blob once; wrong owner, version, missing/expired lease, revoke and tombstone races suppress result. Verify active lease does not permit a tombstoned read and unverified/corrupt bytes fail. Include exact size/authority and scoped tests.

# Checks
Ruff, strict Pyright, new and existing verified-read/lease suites. Give actual results and LANE NOTES.

# Recovery delta
Prior launch interrupted. Continue from the existing dirty files and preserve all other lane output. Finish only scoped checks and LANE NOTES; orchestrator will test the staged snapshot independently.

Current baseline b49ed3c. Supported lock recovery completed. Preserve existing PostgreSQL draft and unrelated files. Report focused checks and LANE NOTES.
