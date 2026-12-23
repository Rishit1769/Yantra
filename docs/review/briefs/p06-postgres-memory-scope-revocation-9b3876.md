FORCE-Task: T-F10-postgres-memory-scope-revocation
FORCE-Domain: postgres-persistence

# Goal
Add exact private host-authorized whole-scope PostgreSQL retention revocation using the existing epoch and tombstone schema. Repository /Users/rishitsingh/Coding /Yantra. Inspect Git and relevant source. Approved §§12.7 and 14.5, lines 2559–2569 and 2862–2877.

# Decisions already made
3b76042 adds exact record tombstones and reader fences, 93141ef locks publication. Reuse shared revocation transaction structure, keep whole-scope authority strongly distinct from individual deletion and bind current epoch, verified owner/tenant and request. Atomically append scope revocation plus scope epoch update; require evidence to prevent immediate old-source re-projection. Do not apply bulk SQL deletion when bounded cleanup is separately pending; physical cleanup, current external consent reopening and restore are separate. Preserve permanent record tombstones and current exact replay. No public route or capability.

# Code map
memory-revocation.ts, memory-writer.ts, candidate/hydration query predicates, migration 20261202060000_memory_protected_index. Avoid editing already applied migrations.

# Scope
Private PostgreSQL memory revocation code and narrow candidate check changes as required, focused fixture tests and PostgreSQL revocation docs. No Python, context, credentials, staging, pushes, commits or deployment.

# Red first
Test insufficient record-only authority, exact scope isolation, epoch and compare-and-swap, retry idempotency, stale projection/publication before reauthorized reopening, and hydration revocation during await. Preserve distinct record semantics and unrelated principals.

# Checks
Run npm run check and bash scripts/verify-postgres-fixture.sh. Give exact outcomes.

# Parity
Default service memory capability remains disabled.

# Reply
Changed paths, checks, undecided future cleanup, and concise LANE NOTES. Do not stage.
