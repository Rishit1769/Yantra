# Transition/Checkpoint Parity Across Memory, SQLite and Prisma

`tests/unit/test_v1_persistence_transition_parity.py` runs one shared contract
against the three adapters that implement the overlap of
`yantra.storage.transitions.PersistenceTransitionPort`:

| Arm | Adapter | Durable | Transition path |
|---|---|---|---|
| `memory` | `InMemoryStorage` | No | in-process lock |
| `sqlite` | `SQLiteStorage` | Yes | one `BEGIN IMMEDIATE` writer transaction |
| `prisma-postgres` | `PostgresTransitionPort` over `PostgresServiceClient` | Yes | authenticated HTTPS to the TypeScript/Prisma service |

The contract is deliberately narrow. It covers only the guarantees every arm
actually shares today: exact transition replay, changed-request conflict under
a reused idempotency key, stale-version conflict, foreign-scope denial, and an
exact committed checkpoint read. It does not assert full `Storage` parity (see
[Limits](#limits)).

## Covered guarantees

Each test body runs unchanged against all three arms:

1. **Capabilities** — the adapter reports atomic transitions and a supported
   schema version. `durable` is asserted per arm (`False` for memory, `True`
   for SQLite and Prisma).
2. **Atomic commit and exact checkpoint read** — one transition commits the
   state, the ordered event and the optional checkpoint together; the returned
   `TransitionResult` matches the request; the checkpoint reads back equal to
   the committed boundary; the event cursor advances by exactly the new event.
3. **Exact replay** — repeating the same canonical request with the same key
   returns the original result with `replayed=True`, the same version, digest
   and `committed_at`, and inserts no second event.
4. **Changed canonical request conflicts** — reusing the key with a changed
   event payload (different `activity`, hence a different canonical digest)
   raises `StorageConflictError` and inserts no event; the unchanged request
   still replays.
5. **Stale version conflicts without mutation** — a request expecting the old
   version/state with a fresh key conflicts, and a correctly versioned follow-up
   transition still commits.
6. **Foreign authenticated scope is denied** — a second principal cannot
   transition the run (`RecordNotFoundError`); the owner's run remains
   unchanged and can still advance.

The two local arms raise the more specific `IdempotencyConflictError` (a
`StorageConflictError` subclass) for case 4. The Prisma service deliberately
reports a stale version, a stale cursor and a reused key as one redacted 409,
so the shared assertion is the common base class `StorageConflictError`; the
port cannot claim the narrower type.

## Provisioning boundaries

The two local adapters create a session and start a run's history at event
sequence 1. The Prisma service creates every run with a `run.created` admission
event at sequence 1, so its first transition is sequence 2. The test harness
encodes this per arm (`first_transition_sequence`) rather than renumbering
either history; the live arm provisions the run through
`PostgresServiceClient.create_run`.

## One-command clean-checkout verification

`scripts/verify-postgres-fixture.sh` performs the whole live check on a fresh
checkout. It needs no Docker, no provider credential, no global install and no
pre-existing database:

```bash
scripts/verify-postgres-fixture.sh
```

It resolves PostgreSQL binaries, installs the optional service, boots a
disposable cluster, migrates it, runs both live suites, then stops the cluster
and removes its temporary directory:

1. Preflight refuses before any listener starts when a required command is
   missing, an explicitly selected `YANTRA_PG_BINDIR` is invalid, the selected
   `initdb`/`pg_ctl` are inconsistent, or the embedded package fails its
   SHA-256 check.
2. It ignores any ambient `DATABASE_URL`, `YANTRA_FIXTURE_POSTGRES_URL` or
   `PG*` connection variable. It never connects to or migrates a
   caller-supplied server; only the URL it builds for its own temporary socket
   is used.
3. It runs `npm ci` and `npm run check` in `infra/persistence-service`, then
   `uv sync --locked` at the repository root.
4. `initdb` creates a fresh cluster as the isolated `fixture` superuser with
   `trust` authentication, a `0700` data directory and a `0700` Unix-socket
   directory. `listen_addresses` is empty and the port exists only as the
   socket filename, so no TCP listener is created.
5. The generated URL targets that socket (never `localhost` over TCP). The
   script creates the `yantra_fixture` database with the service's own `pg`
   dependency and applies the committed Prisma migrations with
   `prisma migrate deploy`.
6. It runs `npm test` (build, Node tests, contract check) and the Python parity
   file with `YANTRA_FIXTURE_POSTGRES_URL` set to the fixture and
   `YANTRA_REQUIRE_LIVE_PG=1`, so a missing live arm fails instead of skipping.
7. On exit it stops only the cluster it started (by its own data directory) and
   removes only its private `mktemp` directory.

PostgreSQL selection order:

- `YANTRA_PG_BINDIR` — explicit directory containing executable `initdb`,
  `pg_ctl` and `postgres`. An invalid value is fatal; it does not fall back.
- `initdb` and `pg_ctl` discovered together on `PATH`. A partial installation
  is fatal.
- On **macOS arm64 only**, when neither exists, the pinned
  `@embedded-postgres/darwin-arm64@16.16.0-beta.19` tarball is downloaded and
  its SHA-256 must equal
  `ebbd3298ae83e47bcb5f6966969e67505a9c8e42657d6e263c616fb083bd0dea` before it
  is unpacked. Only `native/bin/{initdb,pg_ctl,postgres}` inside that package
  are executed; the package's install scripts are not run.
- Other platforms must provide a host PostgreSQL 16 or newer. The embedded
  fallback is not offered there.

Requirements: `node` >= 24, `npm`, `uv`, `openssl`, `tar`, `mktemp`, and
`shasum` or `sha256sum`. The embedded path also needs `curl` unless a local
tarball is supplied. For air-gapped or repeated runs,
`YANTRA_PG_FIXTURE_TARBALL=/path/to/darwin-arm64-16.16.0-beta.19.tgz` uses an
already-downloaded package; the same SHA-256 check still applies.

## Running

The manual equivalent, if a disposable migrated PostgreSQL and a built service
are already available, is below. The memory and SQLite arms need no external
service:

```bash
uv run pytest tests/unit/test_v1_persistence_transition_parity.py -q
```

The Prisma arm is opt-in. It needs a disposable, migrated PostgreSQL and a
built persistence service, then starts a disposable self-signed HTTPS listener
over loopback (via the package's `startHttpsServer` and the host `openssl`). No
Docker, provider credential or outbound network is used.

```bash
export YANTRA_FIXTURE_POSTGRES_URL="<disposable PostgreSQL connection URL>"

# One-time preparation of the optional package.
cd infra/persistence-service
npm ci
npm run check
DATABASE_URL="$YANTRA_FIXTURE_POSTGRES_URL" npx prisma migrate deploy
cd -

uv run pytest tests/unit/test_v1_persistence_transition_parity.py -q
```

Without `YANTRA_FIXTURE_POSTGRES_URL` the Prisma arm is skipped with an explicit
reason. Set `YANTRA_REQUIRE_LIVE_PG=1` to turn that absence into a failure so a
required verification run cannot pass silently:

```bash
YANTRA_REQUIRE_LIVE_PG=1 uv run pytest \
    tests/unit/test_v1_persistence_transition_parity.py -q
```

The fixture script is
`infra/persistence-service/tests/fixtures/live-transition-server.mjs`. It
provisions one primary and one foreign owner with random identities, maps two
local fixture bearer tokens to them, writes `origin`, CA path and tokens to a
`0600` descriptor in a temporary directory, and blocks until the test terminates
it. It never reads production configuration and carries no real credential.

## Verification

`scripts/verify-postgres-fixture.sh` was exercised end-to-end on macOS arm64
over a clean `git archive HEAD` snapshot with the pinned embedded PostgreSQL
16.16 package. The run observed:

- Embedded package SHA-256 matched before unpacking.
- `npm ci` installed 157 packages; `npm run check` passed.
- `uv sync --locked` installed 23 packages.
- The fresh cluster started with a Unix socket only; **4 migrations** applied.
- `npm test`: **69 passed, 0 failed, 0 skipped**, including the 9 live
  PostgreSQL tests, plus the contract check (14 operations/routes).
- Python transition/checkpoint parity with `YANTRA_REQUIRE_LIVE_PG=1`:
  **18 passed, 0 skipped** — all three arms, including the Prisma wire path.
- Exit status **0**; the cluster was stopped and the temporary directory
  removed. No leftover fixture process or directory remained.

Refusal paths were also checked directly: an invalid `YANTRA_PG_BINDIR`, a
missing `node`, and a tarball with the wrong SHA-256 all exited non-zero before
any cluster started.

The script was not exercised on Windows or Linux, and the host-binary
(`YANTRA_PG_BINDIR`/`PATH`) selection path was not exercised in this session;
only the macOS arm64 embedded path is claimed as tested.

Earlier, the memory and SQLite arms alone reported **12 passed**. Without
`YANTRA_FIXTURE_POSTGRES_URL`, the Prisma arm is **6 skipped**;
`YANTRA_REQUIRE_LIVE_PG=1` without a URL reports **6 errors** (fail, not skip),
as intended. The earlier checks of `ruff check`, `ruff format --check` and
`node --check` on the Node live-transition fixture were clean.

## Limits

This is parity for the transition/checkpoint overlap only. It does not claim:

- full `Storage` parity — the Prisma boundary is reference-only and does not
  carry session message content or a session-wide event query;
- durable effect-journal, keyword/vector search or distributed-lease parity;
- the same exception subtype for idempotency conflicts on every arm (see
  above);
- identical event-log numbering at the admission boundary (local arms start at
  sequence 1, the service reserves sequence 1 for `run.created`).

Existing adapter-specific suites remain authoritative for their extra
guarantees: `test_v1_memory_transitions.py`, `test_v1_sqlite_transitions.py` and
`test_v1_postgres_transition_port.py`.
