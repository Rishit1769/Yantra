FORCE-Task: T-F10-postgres-memory-restore-ledger
FORCE-Domain: postgres-persistence

# Goal
Close restore ledger working-set and post-attestation freshness gaps in the uncommitted PostgreSQL reconciler. Repository /Users/rishitsingh/Coding /Yantra. Check Git and exact draft files. Approved §§12.7/14.5, lines 2559–2569 and 2862–2877.

# Decisions already made
Keep current exact scoped attestation and epoch lock, permanent tombstones, replay and no release path. Evidence normalization currently iterates unbounded caller arrays and restored DB findMany has no cap. Apply explicit bounded manifest working set before iterating and cap restored row read using an over-limit sentinel; if complete current evidence cannot fit, refuse with a typed limitation rather than partially applying. Re-sample trusted clock after awaited attestation and at the last safe boundary so stale evidence cannot be applied; future tombstones relative to manifest generation are invalid. Require exact attestation of one normalized digest and avoid rereading mutable inputs. Preserve existing migration and disposable fixture.

# Code map
memory-reconciliation.ts normalizeEvidence, manifest digest, #reconcileOnce and clock; tests/memory-restore-reconciliation.test.mjs and focused docs.

# Scope
Current restore draft files only. No scripts/deployment, real databases, migrations, credentials, staging, commit or pushes.

# Red first
Over-bound manifest refuses prior to iteration/DB; stale attestation during await writes nothing; future/contradictory rows rejected, restored evidence larger than manifest can't be partially applied. Preserve no release and scope isolation.

# Checks
npm run check and bash scripts/verify-postgres-fixture.sh with exact outcomes.

# Parity
Protected memory remains unavailable through default service after restore.

# Reply
Changed paths, tests and concise LANE NOTES. Do not stage.
