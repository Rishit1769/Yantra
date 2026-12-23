FORCE-Task: T-F08-postgres-wire-schema
FORCE-Domain: postgres-persistence

# Goal
Publish a versioned OpenAPI/JSON Schema artifact and enforce drift checks for implemented persistence routes. Repository: /Users/rishitsingh/Coding /Yantra. Check Git and relevant files first. Do not commit, push or deploy.

## Decisions already made
Approved dream_build.md lines 2525–2568 require a machine-readable cross-language agreement. fd72408 adds authenticated run creation, reads, CAS with checkpoint and canonical replay. Prior handlers cover sessions, messages and events; optional TLS binds them. Use concrete route methods, bounded inputs/responses, schema-version handling, bearer security and route scopes. Publish only implemented behavior. Check route/header/version/scope coverage and representative request/response fixtures against the artifact so future Python clients have an actual verified contract. Prefer a small reproducible drift check, avoid a new heavyweight toolchain.

## Scope and checks
Allowed new infra/persistence-service/contracts/openapi.v1.json, focused test or check script, package.json and docs/database/persistence-service.md or docs/specifications/persistence-contract.md. Avoid source or migration rewrites. Invalid/foreign/conflict/replay examples use fixtures only. Run npm run check, npm test and reproducible artifact checks from the package root. Report exact results and LANE NOTES.
