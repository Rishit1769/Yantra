FORCE-Task: T-F08-postgres-capability-read
FORCE-Domain: postgres-persistence

# Goal
Expose checked PostgreSQL capabilities and owner-scoped checkpoint retrieval needed by the shared persistence port. Repository: /Users/rishitsingh/Coding /Yantra. Inspect Git and related code first. Do not commit, push or deploy.

## Decisions already made
Approved dream_build.md lines 2293–2309, 2483–2489 and 2525–2568 require the runtime to negotiate guarantees and recover the exact committed safe boundary. 4e0b6af publishes schema/drift checks, fd72408 commits checkpoints, a0270bf adapts transitions but uses only health schema currently. Add a versioned authenticated read route for actual persistence capabilities and a principal-scoped checkpoint read under a known run/session boundary. Advertise only verified implemented behavior; high-level effect/search/distributed capabilities are still false. Use stable exact scope authorization, uniform absent/foreign result, checked read bounds, strict response versions and data minimization. No direct database access from Python, no migrations unless an existing invariant is demonstrably impossible, and no Python edits in this task.

## Scope and checks
Allowed infra/persistence-service/src, wire schemas/checker, related Node tests and docs/database/persistence-service.md or docs/specifications/persistence-contract.md. Update drift fixtures together. Include live optional checkpoint retrieval with scope and foreign negative case where practical; orchestrator will run fixture. Run npm run check and npm test. Keep delta focused and report exact results plus concise LANE NOTES.
