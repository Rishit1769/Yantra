FORCE-Task: T-F08-artifact-writer
FORCE-Domain: artifact-persistence

# Goal
Correct two scoped review findings in the current artifact writer draft in /Users/rishitsingh/Coding /Yantra. Check Git status, current partial work and exact files before editing. Preserve the reviewed migration and published API.

# Decisions already made
Spec §12.8 lines 2592–2607. Blob staging currently happens before and outside the shared writer's disk/WAL admission. Move trusted bounded blob staging and subsequent metadata registration into one ordinary writer command, without opening any SQL transaction around filesystem staging. The writer admits the sum of payload bytes and configured ordinary DB/WAL growth when it has a measured reserve; configured artifact roots must share its volume if relying on that reserve. Derive the payload bound before copying/hash; perform hashing on the writer thread. Explicit root without clock remains fail-closed and must create no blob on publish. Existing disk pressure semantics and optional unconfigured local store remain, with no external callbacks exposed. No new migration, sweep, reader, backup feature or scope expansion. Update current docs to reflect the ordering and SQLite ledger 4. Independently running manifest task has disjoint new files, leave those untouched.

# Code map
sqlite.py _SQLiteEngine.submit_write, reserve_diagnostics, _Writer._run_command, _initialize_engine; sqlite_artifacts.py SQLiteArtifactStore.publish and _commit_publication; existing tests' scripted reserve probe. Keep original v1–4 DDL unchanged and sqlite_backup.py unedited.

# Scope
Only src/yantra/storage/{sqlite.py,sqlite_artifacts.py}, tests/unit/test_v1_sqlite_artifact_writer.py, docs/architecture/{artifact-metadata.md,sqlite-artifact-writer.md,sqlite-storage.md}. No commit or push, no broad rediscovery.

# Red first
Prove physical payload never appears on refusal by a deterministic scripted reserve where default DB demand fits but DB demand plus payload does not, while a healthy fixture succeeds. Assert partial configuration creates no blob. Keep existing staged-orphan and writer/reopen fixtures passing.

# Checks and parity
Run focused writer/reserve tests, Ruff and strict Pyright. Use temporary real SQLite and simulated only free space. Report actual checks and LANE NOTES.
