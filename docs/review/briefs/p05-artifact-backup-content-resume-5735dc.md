FORCE-Task: T-F08-artifact-backup-content
FORCE-Domain: artifact-persistence
FORCE-Lane-Slot: 2
FORCE-Parallel-Reason: Physical backup composition uses committed snapshot, manifest and byte-store interfaces in new files; the active artifact reader has disjoint files.

# Goal
Copy and verify the immutable content referenced by a trusted SQLite backup manifest into a protected backup byte store at /Users/rishitsingh/Coding /Yantra. Check Git status, HEAD fdb0aad or newer, and the reviewed backup/manifest/stager/reader contracts.

# Decisions already made
Spec 2572–2589 and 2606–2618. Accept an already verified snapshot path, an exact manifest and trusted bound source/target byte stores, not paths/model-supplied destinations on an agent surface. Verify snapshot, all scoped metadata and lineage through the existing manifest verifier, then copy each distinct referenced content hash once with existing exact protected ArtifactByteReader and ArtifactByteStager (size/hash/flush/fresh publication checks). Enforce the same manifest budgets before copy. No success until the target verifies independently against the same unchanged snapshot and manifest. A partial failure leaves no completed bundle receipt; any already staged immutable bytes must not be interpreted as complete. Do not copy orphaned/tombstoned references or overwrite conflicting target bytes. Keep source and destination isolated by configured trust, and reject identical stores. Preserve existing OS ACL/encryption obligations from the spec without adding a cryptography backend. Restore reconciliation remains separate. Build one usable trusted host API; no external networking, raw payload in reports or credentials.

# Scope
Only new src/yantra/storage/artifact_backup_content.py, tests/unit/test_v1_artifact_backup_content.py and docs/architecture/artifact-backup-content.md. Leave sqlite.py, sqlite_backup.py, sqlite_artifacts.py and existing manifest files to their respective work. No commit/push.

# Red first
Real protected source and target, disposable SQLite snapshot: exact copy verifies after source disappears; duplicates share content; tombstones and source extras are not copied. Target conflicts, missing/corrupt source, insufficient budget and failing copy cannot supply a verified receipt. Verify acceptance only once target bytes and snapshot hash are revalidated.

# Checks
Focused pytest, Ruff and strict Pyright. Report actual check results, platform and LANE NOTES.

# Recovery delta
Prior launch interrupted. Continue from the existing dirty files and preserve all other lane output. Finish only scoped checks and LANE NOTES; orchestrator will test the staged snapshot independently.

Current baseline b49ed3c. Supported lock recovery completed. Preserve existing PostgreSQL draft and unrelated files. Report focused checks and LANE NOTES.
