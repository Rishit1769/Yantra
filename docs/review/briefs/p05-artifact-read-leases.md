FORCE-Task: T-F08-artifact-read-leases
FORCE-Domain: artifact-persistence

# Goal
Persist bounded artifact read leases and calculate old-content cleanup eligibility safely. Repository: /Users/rishitsingh/Coding /Yantra. Inspect Git and relevant files first. Do not commit, push or deploy.

## Decisions already made
441fcd5 verifies active scoped metadata and live lineage before/after byte reading. Approved dream_build.md 2601–2616 requires physical removal only after references and leases end and orphan grace is respected. Add narrowly scoped lease persistence (owner/tenant/artifact/version, content digest, bounded lifetime, trusted clock, exact active match) and internal proof/eligibility for cleanup. Tombstones revoke new/read access immediately, but existing leases protect bytes until expired or released. Deduplicated content may be referenced by other owners: privileged cleanup cannot consider a digest eligible while any active reference or live lease exists in the store. This unit must not unlink filesystem bytes, expose cross-owner references/counts, alter the shared SQLite adapter/migration or automatically execute cleanup after a stale proof. Address eligibility under one transaction and document the later same-authority recheck required at purge.

## Scope and checks
Only artifact_metadata.py or a narrowly related new storage module, tests/unit/test_v1_artifact_read_leases.py and related metadata docs. Test acquisition/release and expiry, foreign scope, tombstone races, same digest across owners, bounded orphan grace and inability to infer eligibility from partial state. Run focused tests, Ruff and strict Pyright. Report exact commands, assumptions and concise LANE NOTES.
