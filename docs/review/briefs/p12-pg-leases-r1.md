FORCE-Task: T-F20-postgres-leases
FORCE-Domain: postgres-coordination

# Goal
Repository: /Users/rishitsingh/Coding /Yantra (path has a space). Add a PostgreSQL-authoritative implementation of the distributed `LeaseStore` protocol. Spec: dream_build.md 26.1 Distributed row, 26.2 and 26.5 (lines 4264-4400); PostgreSQL is authoritative and Redis is not used. Do not edit dream_build.md.

# Existing pieces
- Python protocol and reference semantics: src/yantra/distributed/store.py (`LeaseStore`, `InMemoryLeaseStore`) and coordinator.py.
- The optional TypeScript/Prisma persistence service is in infra/persistence-service (src/*.ts, prisma/schema.prisma, prisma/migrations, tests/*.test.mjs, scripts/check-*.mjs). Its authenticated HTTP pattern is in http.ts/auth.ts/contracts.ts, and its frozen contracts are in infra/persistence-service/contracts. Follow the existing route/auth/versioning conventions exactly.
- The Python wire client pattern is src/yantra/storage/postgres_client.py.

# Decisions
- Add a new Prisma migration (a new timestamped directory; never edit existing migrations) with tables for coordination tasks, claims/leases (expiry, monotonic fence per task) and effects (state including outcome_unknown), with constraints enforcing fence monotonicity and a single live claim per task.
- Add service routes for each LeaseStore method. Every mutation is a single transaction that conditionally updates on (task_id, fence, lease_id) — compare-and-set — and returns the typed stale result rather than an error. Use the service's existing authentication. Expose no database credentials to the runtime.
- Add a Python `PostgresLeaseStore` in src/yantra/distributed/postgres_store.py implementing `LeaseStore` over the existing wire client conventions.
- Add a shared parity test module that runs the same behavioral scenarios against InMemoryLeaseStore always and against PostgresLeaseStore only when the live fixture env (YANTRA_FIXTURE_POSTGRES_URL / existing fixture skip conventions) is present. Scenarios: stale fence, split lease, duplicate claim, expiry, unknown-effect blocks reassignment.
- Node tests go in infra/persistence-service/tests/ following the existing patterns. Update the contract/schema/migration invariant scripts if they enumerate tables/routes.
- No new runtime dependencies.

# Scope
infra/persistence-service/{prisma,src,tests,contracts,scripts}/**, src/yantra/distributed/postgres_store.py, src/yantra/distributed/__init__.py (export only), tests/unit/test_v1_distributed_store_parity.py, scripts/verify-postgres-fixture.sh (only to add the new Python parity test to its run list), docs/features/distributed-workers.md.

# Checks
cd infra/persistence-service && npm run check && npm test; then from the repo root: uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q tests/unit -k distributed && uv run pytest -q

# Reply
Files, test counts, deviations, LANE NOTES. Do not commit.
