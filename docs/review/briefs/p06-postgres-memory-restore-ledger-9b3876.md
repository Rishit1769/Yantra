FORCE-Task: T-F10-postgres-memory-restore-ledger
FORCE-Domain: postgres-persistence

# Goal
Implement private PostgreSQL reconciliation of exact currently authorized memory tombstone and scope-epoch evidence on a quarantined restored database. Repository /Users/rishitsingh/Coding /Yantra. Inspect Git, applicable backup/recovery contracts and private memory paths. Approved §§12.7 and 14.5, lines 2559–2569 and 2862–2877.

# Decisions already made
3b76042 and 85a008d fence permanent record and scope deletion under exact current epoch. Restore must reapply current evidence before memory serving, never infer trust from backup data or export/turn on capability. Reuse a trusted host attestation pattern for bounded exact scope and restore identity; only current independently verified ledger manifest qualifies. Apply through exact transactions and deterministic replay. Missing, stale/incomplete/foreign evidence and epoch regression must preserve quarantine. A producer or deployment release surface is separate. Use disposable fixtures only, no live restore, destructive user data operation or cloud access.

# Code map
PostgreSQL memory revocation writer/readers, scripts/postgres-restore.sh and docs/database/backups.md for existing operations, prior Python retained-evidence attestation patterns for semantic parity. No architecture substitution.

# Scope
Private TS reconciliation source and focused tests/docs. No existing migration rewrites, production scripts, HTTP, unrelated scope, credentials, commits, staging, push or deploy.

# Red first
A restored fixture with old content cannot release tombstoned records after applying current record and scope evidence. Prove unsupported evidence refuses, idempotent replay, transaction rollback and unrelated tenant preservation. No automated release path.

# Checks
Run npm run check and bash scripts/verify-postgres-fixture.sh. State results.

# Parity
Base deployed capability continues to fail closed. Logical reconciliation leaves physical cleanup and authorization of reopening separate.

# Reply
Changed paths, actual checks, limitations and concise LANE NOTES. Do not stage.
