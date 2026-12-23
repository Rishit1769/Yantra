FORCE-Task: T-F08-postgres-memory-search
FORCE-Domain: postgres-persistence

# Goal
In /Users/rishitsingh/Coding /Yantra, check current Git and exact scoped changes first. Implement a safe bounded PostgreSQL POST /v1/memory/search seam under approved dream_build.md 2548–2556, 2565–2567, 2821–2837, 2858–2861.

# Decisions already made
Metadata schema currently stores only protected contentRef. Never search those locators as content, persist a new cleartext corpus, or invent authority. Use an explicit host-owned search/retrieval port for current protected content and owner/tenant purpose, provenance and retention policy. If usable authorization/protected search is unavailable, fail closed and keep keywordSearch false. Exact limits, auth-derived scope and filters; bounded versioned keyword result only. Do not implement optional vectors or external requests. Report where approved retention/derived deletion or protected indexing still needs a separate implementation.

# Code map
Existing Prisma MemoryRecord, route and OpenAPI patterns, docs/database/memory-storage.md.

# Scope
Optional HTTP capability and strict versioned contracts, scoped live/fake tests and narrow PostgreSQL docs only, all in infra/persistence-service and docs/database. No unrelated runtime, unsafe payload storage or migration of private content. Preserve spec. No staging, commit, push, deploy or credentials.

# Red first
Missing host authority, cross-owner/tenant candidates, invalid/overlong filters, unverified or expired hit, and disabled retention must fail without leaking query or content. No capability promotion without verified implementation.

# Checks
npm run check and private local fixture script. No shared database.

# Parity
Default operation fails closed without protected retrieval; current route behavior and Python remain intact.

# Reply
List exact changes, checks, retained-search gaps, and LANE NOTES.
