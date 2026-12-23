FORCE-Task: T-F08-artifact-backup-manifest
FORCE-Domain: artifact-persistence
FORCE-Lane-Slot: 2
FORCE-Parallel-Reason: Manifest core uses only existing metadata, byte reader and local snapshot contracts; its new files are disjoint from the occupied writer integration lane.

# Goal
Implement a host-privileged verified artifact snapshot manifest in /Users/rishitsingh/Coding /Yantra. Check Git status, HEAD, relevant interfaces and disjoint work before editing.

# Decisions already made
Spec 2453–2457, 2572–2589, 2601–2618. Verify a protected SQLite snapshot, bind its SHA-256 to a canonical versioned ordered manifest of all committed active scoped artifact references, and verify referenced immutable content size and SHA-256 using ArtifactByteReader. Verify canonical metadata lineage/evidence for every included row and detect missing or changed entries, modified snapshot, malformed references, identity/time/size inconsistency. Treat absent bytes as failure. Deduplicate reads without dropping distinct owner/tenant references. Bounded reference count, aggregate byte budget and read limit. Keep manifest private to trusted backup/restore; include only identity and hashes needed to verify it. Do not copy or expose raw artifact bytes through this manifest. Physical backup, purge and restore admission remain distinct. Preserve legitimate SQLite v4 writer changes in other files and do not require its uncommitted adapter to define your primitives; fixtures can use already verified standalone artifact metadata/byte helpers where needed.

# Code map
storage/sqlite_backup.py verify_snapshot and SHA-256 report; storage/artifact_metadata.py scoped read and lineage evidence; storage/artifact_bytes.py ArtifactByteReader protected read. Existing v4 includes immutable metadata and read-lease schema.

# Scope
Only src/yantra/storage/artifact_backup_manifest.py, tests/unit/test_v1_artifact_backup_manifest.py and docs/architecture/artifact-backup-manifest.md. No commit or push.

# Red first
Manifest creation/verification succeeds for exact trusted snapshot and content, refuses missing/corrupt data and lineage, excludes tombstones, preserves separate scoped references, refuses over-budget scans and fails closed after snapshot alteration.

# Checks
Targeted pytest, Ruff, strict Pyright. Note actual platform and fixture limitations.

# Reply
Actual results and concise LANE NOTES.
