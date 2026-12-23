FORCE-Task: T-F10-postgres-protected-memory-retrieval
FORCE-Domain: postgres-persistence

# Goal
Correct scoped opt-in search draft in /Users/rishitsingh/Coding /Yantra. Inspect Git and affected files. Approved 2527–2569 and 2806–2877, especially current restore admission.

# Issues
The constant postgres.protected-keyword.v1 identifies an implementation, not the exact database or restored incarnation. Require a configured bounded opaque backend identity in the new opt-in protected constructor, assigned by the trusted host to the actual backend/incarnation and rotated on restore/replacement. Bind the authority request and result to this exact identity, not to URL/credentials or caller input. No defaults for the new constructor. Remove the misleading constant from public exports unless useful solely as a separate implementation label. Test two stores with same owner/tenant and different configured backend identities, with admission for one refused by the other before any query.
The exported admitted store's direct caller can receive results after revocation because it only confirms before query. Confirm again after awaited hydration before returning from the opt-in store. At HTTP, retain the final admission confirmation and verify/minimize the actual result after that awaited confirmation so expiration during it cannot escape. Preserve legacy plain store default and use safe generic errors. Adapt tests for the added boundary.

# Scope and checks
Prior PG-only changed service source, tests, contract and docs. Preserve the SQLite-only hunk in docs/database/memory-storage.md unchanged. No migrations, production DB, stage or commit; keep exact approved spec untouched. Run typecheck, build, component tests. Orchestrator will run disposable live fixture. Give LANE NOTES.
