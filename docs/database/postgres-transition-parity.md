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

## Running

The memory and SQLite arms need no external service:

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

Observed in this repository checkout on macOS (Python 3.12, HTTPX, Pydantic 2):

- Memory and SQLite arms: **12 passed**.
- Prisma arm: **6 skipped** — no `YANTRA_FIXTURE_POSTGRES_URL` was available in
  the session, and no local PostgreSQL server was installed. The live arm has
  **not** been exercised here.
- `YANTRA_REQUIRE_LIVE_PG=1` without a URL: **6 errors** (fail, not skip), as
  intended.
- `ruff check` and `ruff format --check` on the new test file: clean.
- `node --check` on the fixture script: clean.

To complete live verification, supply a disposable migrated PostgreSQL as shown
above; the same six shared bodies will then execute against the wire path.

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
