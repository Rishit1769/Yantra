FORCE-Task: T-F10-postgres-memory-publish
FORCE-Domain: postgres-persistence

# Goal
Close stale and premature authorization gaps in the three-file uncommitted PostgreSQL writer. Repository /Users/rishitsingh/Coding /Yantra. Check Git and relevant drafts first. Approved §§12.7 and 14.1–14.5, lines 2559–2569 and 2780–2877.

# Decisions already made
Keep exact epoch lock, serializable retry and atomic replay checks. The draft samples retention and protected lexical projection concurrently before opening the transaction: unauthorized content may be accessed before consent, and retries can commit stale grants. Move current retention and projection decision inside each attempt after exact scope/epoch lock, current DB time and revocation gate. Authorize retention before requesting any lexical projection. Re-sample DB time after host calls and deny an expired grant before applying evidence. Bind both host responses to the exact immutable record, scope and current epoch beyond memoryId alone. Host ports are bounded, local and must not reenter this writer or perform outbound requests. Use explicit finite expiry for this portable retained-record writer, consistent with the verified Python admission contract; remove arbitrary 100-year fallback.

# Code map
src/memory-writer.ts (normalizers and #publishOnce), tests/memory-writer.test.mjs, docs/database/postgres-memory-publication.md.

# Scope
Only existing three draft files. No HTTP, other storage, migration rewrite, credentials, commits, staging, pushes or deployment.

# Red first
Test denied/missing retention invokes no projection; authority after lock proof; expired while projection awaits; mismatched retention/projection exact digest or epoch; retry reauthorization when transaction is retried. Preserve rollback and contention semantics.

# Checks
npm run check plus bash scripts/verify-postgres-fixture.sh.

# Parity
No public capability or API changes.

# Reply
Changed files, exact checks and concise LANE NOTES. Do not stage.
