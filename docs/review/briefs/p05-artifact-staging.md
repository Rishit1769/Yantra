FORCE-Task: T-F08-artifact-staging
FORCE-Domain: artifact-persistence

# Goal
Implement the private filesystem staging half of the artifact persistence protocol. Repository: /Users/rishitsingh/Coding /Yantra. Inspect Git and relevant files before editing. Do not commit, push or deploy.

## Decisions already made
Approved dream_build.md lines 2333–2344 and 2601–2616 require protected same-volume temporary bytes, size/digest validation, flush/fsync, atomic content-addressed publication, and no exposure before metadata commit. Reuse existing checked workspace/private file patterns where compatible. Provide an internal blocking or explicitly bounded offloaded primitive for size/hash staging and safe immutable publication under a trusted storage directory. Enforce path confinement, no overwrite of different bytes, no symlink escapes or follow, clear cleanup on failure. Existing same-digest bytes require proof before deduplication. Output should be an internal digest/size receipt, with no public read/list API exposing orphan bytes. Avoid raw secret/examples, arbitrary host paths from users, unchecked prefix lookups, and cross-platform claims. Metadata transaction/lineage, reads, leases/sweep, retention/tombstones and backup manifests follow.

## Scope and checks
Only new src/yantra/storage/artifact_bytes.py, tests/unit/test_v1_artifact_bytes.py and docs/architecture/artifact-byte-staging.md. Test private staging, digest/size mismatch, failure cleanup, concurrent same-digest publication, refusal of symlink/non-regular paths, integrity on existing bytes, and durable evidence after success under a supported host. Run focused tests, Ruff check/format and strict Pyright. Report exact results and concise LANE NOTES.
