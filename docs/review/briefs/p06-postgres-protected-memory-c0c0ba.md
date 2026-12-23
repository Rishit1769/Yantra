FORCE-Task: T-F10-postgres-protected-memory-retrieval
FORCE-Domain: postgres-persistence

# Goal
In /Users/rishitsingh/Coding /Yantra compose the established optional /v1/memory/search port with the existing PostgreSQL protected keyword adapter. Inspect current Git and scoped files first. Approved lines 2527–2569 and 2806–2877. No changes to the other P06 worker files.

# Boundaries
Existing PostgresMemorySearchStore already checks scoped selection, current authority, bounded hydration and epoch. ac68ed3 adds private quarantined-copy memory reconciliation; its standalone receipt does not imply serving is permitted. A trusted host must confirm current admission for the exact backend and authenticated owner/tenant before the adapter is invoked and again before results leave HTTP. Require this in any added opt-in composition and fail closed on missing, denied or errored admission. Reuse existing trusted authority and resolver; do not add defaults, product policy, external request, vector strategy or restoration release. Keep legacy store API compatibility. Default advertises keywordSearch false; advertise available only under verified opt-in with appropriate memory scope, and keep scope checks and response minimization intact. No generic caller-supplied proof.

# Files
Only infra/persistence-service/src/{http,index,memory-hydration,store}.ts, directly applicable contract checks if necessary, focused memory-search/hydration tests, and docs/database/{memory-storage,persistence-service}.md. No migration, broader runtime edits, real DB, push, staging or commit.

# Checks
Fixture tests must demonstrate admission denial before queries/content access, denial before response on concurrent revocation, authenticated scoped successful bounded search from an opted-in private adapter, and default fail-closed/capabilities. Run component typecheck/test and report fixture limits. Orchestrator runs disposable PostgreSQL fixture. Include reviewed LANE NOTES.
