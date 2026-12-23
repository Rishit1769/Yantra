FORCE-Task: T-F08-artifact-metadata
FORCE-Domain: artifact-persistence

# Goal
Add owner-scoped SQLite metadata commits and tombstone visibility for protected artifacts. Repository: /Users/rishitsingh/Coding /Yantra. Inspect current Git and relevant files. Do not commit, push or deploy.

## Decisions already made
1da7cfc stages validated bytes and issues private hash/size/fsync receipts. Approved dream_build.md lines 2334–2346 and 2601–2616 require an owner-scoped metadata/lineage transaction after filesystem durability, visibility only after commit, unavailable state for corrupt bytes, and immediate tombstone revocation. Implement a narrow internal SQLite primitive in a new module, with explicit authenticated owner/tenant, typed immutable lineage evidence, exact normalized content reference, transactional registration and compare-and-set tombstoning. Retrieval of committed metadata must deny foreign and tombstoned IDs through the same missing category. Metadata is necessary for access and cannot itself assert the bytes remain readable. Retain the minimum audit and cleanup state needed by future lease/orphan/backup work. Do not physically delete bytes here or expose arbitrary filesystem paths. No main SQLite writer/migration wiring in this unit as that file is owned by a parallel lane.

## Scope and checks
Only new src/yantra/storage/artifact_metadata.py, tests/unit/test_v1_artifact_metadata.py and docs/architecture/artifact-metadata.md. Cover orphan staged bytes invisible without commit, exact scoped retrieval and tamper refusal, cross-tenant queries, late rollback, tombstone immediate denial without unlink and no revival/replay races. Reuse lineage and policy types where suitable. Run focused tests, Ruff check/format and strict Pyright. Report precise integration limitations and concise LANE NOTES.
