# Prisma

Prisma schema and generated Client live in the TypeScript persistence service. Conventions: explicit model/column mapping, stable identifiers, timestamps in UTC, database constraints mirrored by application validation, tenant ownership, and indexes justified by query plans. Prisma Client is instantiated per service process, configured with bounded pooling, and accessed through repository/service methods rather than exposed to Python.

Prisma Migrate migrations are reviewed, committed, and run as a controlled deployment job, not concurrently by every app replica. Expand/contract migrations preserve compatibility with old/new service versions where rolling deploys are supported. Transaction callbacks must be short and contain only database work. Database errors are mapped to stable persistence contract categories without leaking SQL or row contents. Prisma support for PostgreSQL extensions and custom types is version-sensitive; raw SQL for pgvector must be parameterized, narrowly scoped, reviewed, and tested against supported versions. Do not assume native support for every vector operation.

## Status

| Part | State |
|---|---|
| Scoped Node package, pinned Prisma 7 toolchain and lockfile | Implemented |
| Typed schema for the logical model in dream_build.md 12.3-12.5 | Implemented |
| Initial deterministic migration `20261202000000_init` | Implemented; immutable and pinned by checksum |
| Additive run-transition receipt migration `20261202010000_run_transition_receipts` | Implemented; applied to a disposable PostgreSQL 16.16 instance |
| Generated-client wiring with the PostgreSQL driver adapter | Implemented |
| Schema/migration invariant checks | Implemented and executed; multi-migration aware |
| HTTP/JSON session/message/event and run-transition handler with service authentication | Implemented and unit-tested with fixture identities and a fake store; deployment/TLS not included |
| Runtime cross-owner, concurrent append, run CAS and replay tests | Passed on a disposable PostgreSQL 16.16 instance with both migrations applied (49/49 tests) |

## Ownership boundary

The TypeScript service is the sole owner of PostgreSQL DDL, Prisma Client, migrations, transaction boundaries and query tuning. Python keeps its own SQLite and in-memory adapters and never opens a PostgreSQL connection (ADR 0005-0007). `infra/persistence-service` is optional infrastructure: simple local execution still requires no Node runtime and no external database.

## Package and toolchain

Located at `infra/persistence-service`:

- Node.js 24.20.0 on the development host, `node >= 24.0.0` declared in `package.json`.
- `prisma`, `@prisma/client` and `@prisma/adapter-pg` pinned to `7.10.1` (the current 7.x stable line; Prisma 8 pre-releases are not used).
- `pg` 8.23.1, `typescript` 5.9.3, `@types/node` 24.19.4, `@types/pg` 8.23.1.
- `package-lock.json` is committed; `npm ci` is the supported install.
- `prisma.config.ts` supplies the schema path, migration directory and `DATABASE_URL` reference from the process environment. Schema-only migration comparison uses an inert fixture URL. Applying a migration requires a configured database URL.
- `prisma/generated`, `dist`, `node_modules` and `.env*` are ignored; generated artifacts are never committed. Run `npm run prisma:generate` after checkout.

## Schema decisions

The schema maps the entities from dream_build.md 12.3 and the effect tables from 12.5, with explicit `@map`/`@@map` names.

- **Owner scope.** Every private model carries `owner_id` and `tenant_id`. Every foreign key is composite over both columns (`FOREIGN KEY (parent_id, owner_id, tenant_id) REFERENCES parent(...)`), so a row cannot reference another owner's or tenant's row even when its ID is known. The `Event` key additionally includes `session_id` so an event cannot be attached to a run in a different session.
- **Ordering.** `message(session_id, ordinal)` is unique, which makes "append order" and duplicate-ordinal conflicts a database decision. `event(run_id, sequence)` is unique, so the next-sequence allocation in the committing transaction and a stale append cannot both commit. `checkpoint(run_id, state_version)` is unique.
- **Transition replay.** `transition_receipt(owner_id, tenant_id, idempotency_key)` is unique and stores the canonical request digest beside the committed result JSON. The owner/tenant key prevents one workload from probing another's idempotency space; the run relation is composite and cascades with the run.
- **Run CAS.** `run.state_version` is a `BIGINT` compare-and-set counter updated only with an exact `(state, state_version)` predicate inside the transition transaction. The state read returns the maximum event sequence as the cursor.
- **Effect journal.** `effect(owner_id, idempotency_ref)` is unique; `effect_attempt(effect_id, attempt_number)` and `effect_attempt(invocation_id)` are unique. `approval(execution_id, proposal_hash)` binds one single-use approval to the exact execution and proposal; consumption is a compare-and-set on `consumed_at` by the service.
- **Schedules.** `schedule_occurrence(schedule_id, occurrence_key)` is the unique firing key, so a replayed occurrence cannot create a second run for the same due instant. Claim scans use `(status, due_at)` and `(schedule_id, status, due_at)`.
- **Indexes.** Owner/session/run lookups (`session(owner_id, updated_at)`, `run(session_id, created_at)`, `run(owner_id, state)`, `event(session_id, sequence)`), pending effects (`effect(owner_id, state)`), schedule due time (`schedule(enabled, next_due)`) and approval expiry (`approval(expires_at)`) are indexed. No broad JSONB GIN index exists without a measured query need.
- **Serialized values.** `RunState`, `MessageRole` and `ProvenanceSource` map to the lowercase strings already serialized by the Python contracts; `ReceiptState` keeps the distinct accepted/confirmed/partial/failed/unknown outcomes. Other state enums are service-owned.
- **No secrets.** Only `credential_ref`-style pointers exist; no token, password or key column is modeled.
- **Deletion.** `RESTRICT` is used for evidence-bearing parents (owner, session to run, run to effect, tool execution to approval) so retention jobs must delete or tombstone deliberately; dependent children such as messages, events, checkpoints and attempts cascade from their parent. This is conservative, not a retention policy implementation.
- **Task depth.** `task.depth` and `task.parent_task_id` are stored and indexed; acyclicity and the depth bound are enforced by the service in the inserting transaction because a self-referencing PostgreSQL constraint cannot express them.
- **Migration ledger.** The `migration(version, checksum)` table records service-visible ledger data; Prisma Migrate's own `_prisma_migrations` table remains the authority for applied migration state.

## Migration

`prisma/migrations/20261202000000_init/migration.sql` is the frozen initial migration, generated from an empty schema with:

```bash
DATABASE_URL=postgresql://127.0.0.1:1/yantra_schema npx prisma migrate diff --from-empty --to-schema prisma/schema.prisma --script
```

Its recorded SHA-256 is `baa2597c4c5d7a9fd1e2b5e0d22ab8c3acc23900222ebd9b0299c358fa38946c`. It must not be edited; later changes add a new directory.

`prisma/migrations/20261202010000_run_transition_receipts/migration.sql` is additive and contains only the `transition_receipt` table, its two indexes and its owner/run foreign keys. It was generated offline from the pre-change schema to the current schema:

```bash
DATABASE_URL=postgresql://127.0.0.1:1/yantra_schema \
  npx prisma migrate diff --from-schema <pre-change-schema> --to-schema prisma/schema.prisma \
  --script --config prisma.config.ts
```

Its SHA-256 is `fc5474a3bd3b0029f7ee059fafc123b4e83d0f3d387eb316bb35dac7cc842959`. Together the migrations create 26 tables, 25 composite owner/tenant foreign keys, 23 unique indexes and 38 non-unique indexes.

`scripts/check-migration-invariants.mjs` now reads every migration in order, pins the initial file's checksum, validates the invariant tuples across the union, and compares the union's normalized DDL statements with a fresh `migrate diff --from-empty` from the current schema. Ordering is not compared because a later additive migration is emitted at the end of the file set rather than at its global position in the full diff; the statement set must match exactly. Both files were applied in order to a disposable local PostgreSQL 16.16 fixture for the live tests described below; applying them to any deployed environment is a deployment-authority action and has not been performed:

```bash
DATABASE_URL=... npx prisma migrate deploy
```

Migrations must run once from the controlled job with migration credentials, never from application replicas. A destructive migration requires a verified backup and a rehearsed restore first (dream_build.md 12.7).

## Local verification

```bash
cd infra/persistence-service
npm ci
npm run check
npm run test
```

`npm run check` runs, in order: `prisma validate`, `prisma generate`, `tsc --noEmit`, the schema invariant check, the migration invariant check (including the reproducibility comparison) and the TypeScript build. `npm run test` builds and runs the focused handler tests with `node --test`; the handler cases use fixture identities and a fake store. A separate opt-in test can exercise the Prisma store against a disposable PostgreSQL instance.

The invariant scripts exist because Prisma validation cannot express "every foreign key is owner-scoped" or "this exact ordering tuple is unique". They parse the schema and the generated SQL and fail loudly; `scripts/fixtures/red-schema.prisma` is a deliberately invalid fixture used to prove the rejection path (the checker exits non-zero on it).

Observed on macOS arm64 with Node 24.20.0, Prisma 7.10.1, TypeScript 5.9.3: `npm ci` from the committed lockfile, `prisma validate`, `prisma generate`, `tsc --noEmit`, the schema check (26 models, 25 owner-scoped relations, 9 ordering/uniqueness tuples), the migration check (26 tables, 25 composite owner-scoped FKs, 23 unique indexes, 38 non-unique indexes) and the build all succeeded.

The initial migration applied successfully to a disposable PostgreSQL 16.16 instance on macOS; the additive receipt migration was then applied on top of it, and the full service suite passed 49 of 49 tests. The live tests verified cross-owner denial on session reads, message/event appends and run read/transition, concurrent message ordering, a single winner for competing event appends, run creation with its admission event, stale and competing run CAS, exact replay of a duplicate canonical request, key reuse with a changed digest, and rollback of state/event/checkpoint/receipt on a unique conflict. Without a fixture URL the suite reports 47 passed and 2 skipped.

## Remaining work

1. Continue live coverage with composite foreign-key rejection, duplicate schedule occurrences and migration/restore behavior.
2. Connect the Python runtime to the authenticated service and publish the versioned cross-language contract.
3. Add retention and backup jobs and map the remaining Prisma error categories as their operations are implemented.
4. Evaluate optional pgvector support separately (ADR 0008) with parameterized, reviewed raw SQL; it is intentionally absent from this foundation.

The locked Prisma CLI dependency graph overrides Effect to 3.22.6 to resolve the
reported build-time dependency advisory. Run `npm audit --audit-level=high`
when reviewing changes to the lockfile. [Prisma 7 PostgreSQL setup](https://www.prisma.io/docs/v7/prisma-orm/quickstart/postgresql).
