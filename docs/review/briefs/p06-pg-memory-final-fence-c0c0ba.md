FORCE-Task: T-F10-postgres-memory-final-fence
FORCE-Domain: postgres-persistence

# Goal
In /Users/rishitsingh/Coding /Yantra close the post-hydration revocation gap introduced by e767633. Verify current Git and source. Approved 2838–2877. The opt-in store and HTTP await serving authority after the core adapter's final exact candidate policy/epoch/evidence check. Revocation during the await can leave a verified old snippet in memory and release it. Timestamp validation alone cannot detect an epoch change.

# Direction
Reuse the private PostgresMemorySearchStore's established renewal and last #recheck. Finish the opt-in adapter's live serving confirmation after awaited payload hydration but before exact hydration renewal and final database recheck. Keep pre-query backend/scope admission. HTTP can verify/minimize synchronously after the protected port returns, without any additional awaited serving callback after exact evidence was checked. Preserve prior secure host port behavior and response contracts. Empty results cannot disclose a snippet. If legacy plain host ports are supported, preserve their existing contract. Avoid storing protected result receipts, duplicate queries or exposing candidate digests/locators. Document ordering and remaining normal concurrency semantics precisely.

# Scope and checks
Only the existing PG memory-search composition/hydration files, tests, and directly relevant docs/OpenAPI. Add a real disposable live test or focused fake test that flips an exact tombstone/epoch or expiry during the final serving authority callback and observes no result both directly and at HTTP. Preserve admission denial, backend scope and existing tests. Do not stage, commit, touch SQLite or connect to a real DB. Typecheck/build/component tests; orchestrator runs live fixture. Include LANE NOTES.
