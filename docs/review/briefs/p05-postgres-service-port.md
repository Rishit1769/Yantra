FORCE-Task: T-F08-optional-postgres
FORCE-Domain: postgres-persistence

## Goal
Implement the optional authenticated persistence service for the existing session/message/event overlap in /Users/rishitsingh/Coding /Yantra. Read Git status, 8d8755a foundation and approved §12.1, §12.4, §12.6–12.7 and §12.9.

## Decisions already made
Node/TypeScript service owns Prisma SQL operations and authenticated versioned HTTPS/JSON. Use explicit injected verified workload identity scoped to owner/tenant and scopes; caller JSON does not grant identity. Use fixed routes with bounded request/response and safe status/error mapping. Ensure each query/transaction uses owner and tenant, append messages atomically and reject non-next event sequences and conflicts. Tests use injected narrow store and TLS/auth fixtures only unless a disposable local PostgreSQL instance is already provisioned. No production credentials, Docker bootstrap or deployment. Later shared CAS/effect journal join the same boundary.

## Code map
infra/persistence-service existing Prisma schema/client and docs/database/persistence-service.md. src/yantra/storage/base.py and memory.py define overlap semantics; storage/transitions.py covers the later atomic transition port.

## Scope
Only infra/persistence-service/src/ service files, tests, needed package scripts and docs/database/persistence-service.md. Avoid dependencies beyond the pinned project. No Python adapter, new schema entity changes, external endpoints or deployment. Preserve approved spec. Do not commit or push.

## Red first
Fixtures reject missing or invalid authenticators, mismatched owner/tenant, unauthorized scopes, oversized or malformed request and invalid version. Check existing session/message/event behavior, strict sequence and authorization error mapping. Report real DB cases only if actually run.

## Checks
From package, npm ci, npm run check, new focused tests, relevant audit. Report exact Node/Prisma results.

## Parity
Use fixture workload identities, no real credential material, localhost fixtures only. No hosted service.

## Reply
Summarize files, checks, limitations and required follow-on client/live adapter verification.
