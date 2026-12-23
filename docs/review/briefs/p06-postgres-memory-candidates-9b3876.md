FORCE-Task: T-F10-postgres-memory-candidates
FORCE-Domain: postgres-persistence

# Goal
Implement private, bounded PostgreSQL keyword candidate selection against the verified full-text schema. Repository /Users/rishitsingh/Coding /Yantra. Check Git and relevant files first. Approved §§12.6–12.7 and 14.2–14.5, lines 2527–2569 and 2815–2877.

# Decisions already made
50963b1 adds generated tsvector, scoped index/evidence and revocation tables. Candidate query takes verified identity, bounded typed keyword query, filters and budget. Use parameterized SQL and database time; require exact owner/tenant, matching record and current epoch/retention evidence, both expiry fences, and no current applicable tombstone. Return only minimal scoped IDs and ranking/evidence for later trusted hydration. Terms, content_ref, payloads and raw query are not returned as snippets or logged. Fail closed on unavailable evidence. No new route or advertised capability. Protected hydration and writers remain pending.

# Code map
Migration 20261202060000_memory_protected_index, src/contracts.ts for request bounds, src/prisma-store.ts conventions and tests/memory-index-schema.test.mjs for fixture context. Place the query in a small focused private module where appropriate.

# Scope
Persistence-service source/tests and a new focused PostgreSQL candidate-query doc. Avoid shared docs/database/memory-storage.md, Python changes, existing migrations and capability flags. No credentials, commits, staging, pushes or deployment.

# Red first
Live PostgreSQL tests for true keyword matches, deterministic bounded ranking, requested filters, stale epoch, tombstone, expired source/evidence and cross-scope denial. Require malformed/privilege failures never reach candidate output.

# Checks
Use repository fixture bash scripts/verify-postgres-fixture.sh and npm run check. Report exact counts.

# Parity
Use existing storage ownership and immutable scopes; no new public API and no changes to base route behavior.

# Reply
Changed files, checks, limitations and concise LANE NOTES. Do not stage.
