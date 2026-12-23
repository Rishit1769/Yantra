FORCE-Task: T-F08-prisma-foundation
FORCE-Domain: postgres-persistence

## Goal
Build only the optional TypeScript/Prisma/PostgreSQL persistence schema and project foundation in /Users/rishitsingh/Coding /Yantra. Use approved §12.1, §12.3–12.4, §12.7 and §12.9. Inspect git, existing compose/init scripts and docs; leave them unchanged.

## Decisions already made
The TypeScript service exclusively owns PostgreSQL and its migrations. Reuse portable session/message/event semantics and composite owner/tenant relations, exact order and unique next-run sequences in the schema. No Python DB access. Pin supported Prisma 7 and its PostgreSQL driver adapter plus TypeScript in a scoped Node package with lockfile. Current host uses Node 24.20.0. Use official version-specific Prisma documentation. Provide a deterministic initial Prisma migration; use disposable DB only if already available for testing. No deployment or real DB access.

## Code map
src/yantra/storage/base.py and memory.py establish existing shared method behavior. docs/database/persistence-service.md and ADRs 0005–0007 retain the TypeScript/Prisma service boundary. SQLite worker owns only separate Python files.

## Scope
infra/persistence-service/ package metadata, lockfile, typed Prisma project configuration, schema/migration, minimal generated-client wiring and no generated artifacts; docs/database/prisma.md. No HTTP endpoints, auth, distributed leases, Docker deployment, schema mutation outside scratch, Python changes or secrets. Local npm dependency operations in this package only. Preserve approved spec. Do not commit, push or deploy.

## Red first
Verify the schema fails or cannot generate before setup. Demonstrate composite owner/tenant scoping and ordering invariants in migration/schema checks. Record whether an actual disposable PostgreSQL test ran.

## Checks
npm ci from lock, Prisma validate and generate, TypeScript type-check, build if configured. Keep logs safe and provide reproducible commands.

## Parity
Use environment references and synthetic placeholders only; no cloud or production DB.

## Reply
Report exact files, command results, migration proof and residual API/auth/data evidence.
