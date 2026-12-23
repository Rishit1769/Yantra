FORCE-Task: T-F08-postgres-effect-authorize-http
FORCE-Domain: postgres-persistence

# Goal
In /Users/rishitsingh/Coding /Yantra, after checking current Git and scoped files, add the explicitly specified versioned POST /v1/effects/authorize-attempt surface (dream_build.md 2545–2547 and 2552–2566). Reuse verified private A at b551cbe. TLS service and exact verified workload identity are existing.

# Decisions already made
Use the existing route conventions, authenticated dedicated write scope, exact parser, and server-owned injected live authority. Unauthorized, foreign, stale or missing authority refuses. Owner and tenant come solely from identity. Return only minimal scoped authorization confirmation, never a usable dispatch claim or raw material; the private B and C remain private. Keep complete journal/lease capabilities false and optional backend intact. No consequence may dispatch from this route. If contractual claim provision/ownership conflicts with safe service admission, report exact issue rather than creating a new privilege.

# Code map
Existing src/http.ts/contracts.ts/store.ts/prisma-store.ts, authenticated lease route, and versioned OpenAPI check.

# Scope
Only infra/persistence-service/src and its versioned contract, contract check fixtures, focused tests, and docs/database/persistence-service.md or a narrow endpoint doc. No runtime Python, migrations, provider, deployment or external effects. Never stage, commit, push, deploy or expose credentials. Preserve approved spec.

# Red first
Scope denial, foreign owner/tenant, unknown body fields, stale claim, healthy authorized path with no external execution; public result must not surface raw claims or private evidence. Keep contract/runtime request and response schemas in parity.

# Checks
npm run check, npm test and private disposable host bash scripts/verify-postgres-fixture.sh from repo root.

# Parity
Host adapters without active authority fail closed. Existing routes unchanged.

# Reply
Exact checks, remaining limitations and LANE NOTES.
