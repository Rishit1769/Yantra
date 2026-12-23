FORCE-Task: T-F08-disposable-postgres-verification
FORCE-Domain: postgres-persistence

# Goal
Add one reproducible clean-checkout live PostgreSQL verification command to /Users/rishitsingh/Coding /Yantra. Check Git status, HEAD contains 800346f, and existing disposable tests/docs before editing. The parallel transaction A lane owns service code and Prisma migrations; touch only your new script and parity docs.

# Decisions already made
Spec 2565–2571, 2623–2624. Start a fresh disposable local PostgreSQL with either explicitly selected or discovered host initdb/pg_ctl. On macOS arm64 only, a missing host PostgreSQL may use the already verified exact local-host fixture package @embedded-postgres/darwin-arm64 16.16.0-beta.19; require SHA-256 ebbd3298ae83e47bcb5f6966969e67505a9c8e42657d6e263c616fb083bd0dea before unpacking and execute only its expected binary directory. No Docker, staging server, credential, service deployment, or global install. Private 0700 temp socket, TCP disabled, isolated fixture username, stop only owned instance and clean only owned test temp paths. Ignore ambient DATABASE_URL and never migrate a supplied external URL. Use npm ci/check and uv sync --locked, migrate existing Prisma migrations to fresh fixture, then run Node tests and Python transition parity with required live flag. Fail if setup or assertions fail. Other platforms may select installed utilities; claim only tested platform. Use stable repo-relative invocation, no absolute scratch dependencies.

# Scope
Only new scripts/verify-postgres-fixture.sh and docs/database/postgres-transition-parity.md. No commits/push. No sibling edits.

# Red first and checks
Missing/invalid utilities and integrity mismatch must refuse without starting a listener or using a production URL. Run bash -n and applicable scoped checks. Avoid exercising downloads or mutating service files shared with transaction A while it is running. The orchestrator will independently run the full script on a clean staged snapshot. Report concise LANE NOTES.
