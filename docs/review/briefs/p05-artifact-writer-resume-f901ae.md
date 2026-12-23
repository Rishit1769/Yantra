FORCE-Task: T-F08-artifact-writer
FORCE-Domain: artifact-persistence

# Goal
Integrate approved artifact metadata and read leases into the main SQLite adapter in /Users/rishitsingh/Coding /Yantra. Check git status, HEAD 6d7b452 or newer, sqlite.py migrations, artifact modules, v3 writer fixtures and protected byte-staging calls before editing.

# Required delta
Approved spec 2453–2457, 2572–2620. Add checksummed additive migration v4 for existing metadata and lease definitions, leaving immutable checksums for migrations v1–3 untouched. Use the existing owner-bound main writer and reader only. Provide trusted host-side publication: verified/protected content bytes must be stable and fsynced before metadata becomes visible, and only the metadata transaction commits ownership/lineage. A typed receipt alone is not proof of bytes: compose actual existing staged publish and commit in one protected operation, or verify exact existing bytes while excluding concurrent managed purge through the trusted storage composition. Reuse original stable canonical evidence for exact replay. Tombstone immediately revokes access and remains committed evidence of pending cleanup. Route bounded lease issuance and release through the same writer. No caller-controlled callbacks or path/key outputs in public transport. No unlink, sweep, or backup work yet. Document how future purge/reads coordinate with this same composition. Preserve service schema negotiation version 1 while bumping only the SQLite on-disk migration version.

# Scope and checks
src/yantra/storage/{sqlite.py,artifact_metadata.py,artifact_leases.py,sqlite_artifacts.py}, tests/unit/test_v1_sqlite_artifact_writer.py plus migration expectation updates limited to existing SQLite suites, docs/architecture/{artifact-metadata.md,sqlite-artifact-writer.md}. Do not edit sqlite_effects.py, unrelated tests or docs. Verify v3 upgrade/backup and frozen ledger checksums, staged-but-uncommitted invisibility, missing/changed content, replay, tenant isolation, tombstone and active lease order, disk pressure/enablement where applicable, and reopen. Run focused pytest, Ruff and strict Pyright. No commit/push. Report actual checks and LANE NOTES.

# Recovery delta
The previous run was interrupted (EXIT=130). Keep existing dirty output and continue it from the current worktree. Read the partial diff before changes. Verify only scoped tests and provide reviewed LANE NOTES. Skip broad rediscovery and the full suite, which the orchestrator will run.
The orchestrator already extends sqlite_backup.py for v4. Do not edit that file. Review all ledger expectation tests including v3 writer fixtures and preserve v1–3 hashes. Finish focused writer tests and docs.
