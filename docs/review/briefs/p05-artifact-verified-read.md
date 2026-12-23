FORCE-Task: T-F08-artifact-verified-read
FORCE-Domain: artifact-persistence

# Goal
Read protected artifact bytes only after scoped active metadata and current lineage authorization. Repository: /Users/rishitsingh/Coding /Yantra. Inspect current Git and relevant files. Do not commit, push or deploy.

## Decisions already made
1da7cfc stages immutable content addresses with no-follow directory ownership and 95accb9 commits owner-scoped metadata and tombstones. Approved dream_build.md lines 1080–1103, 2334–2346 and 2601–2616 require access-time scope, verified bytes/digest and no exposure after deletion/revocation. Add a narrow trusted synchronous read seam in the artifact domain. Reuse existing lineage access evaluation and current authority inputs; do not accept a content reference as a capability. Require trusted owner/tenant ID and explicit bounded read limit. Open the protected internal content address with directory-relative no-follow and verify size/digest fully before returning bytes. Recheck active metadata and current lineage after reading so concurrent tombstones/revocations cannot return a newly started unauthorized result. Missing/corrupt bytes map to unavailable. No public filesystem path, no raw exceptions, no physical unlink or orphan sweep, no actual main SQLite writer or lease integration in this unit. Document residual in-flight behavior and later lifecycle ownership.

## Scope and checks
Only artifact_bytes.py, artifact_metadata.py or one closely related new module, new tests/unit/test_v1_artifact_verified_read.py and related artifact docs. Test correct bounded read, absent/corrupt/symlink bytes, unauthorized owner/purpose/expiry/dependency, tombstone race and rejection with no exposure. Run focused artifact/lineage tests, Ruff and strict Pyright. Report exact checks and concise LANE NOTES.
