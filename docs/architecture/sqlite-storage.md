# SQLite Storage

Status: implemented and tested for sessions, messages and execution events.
It is not yet activated as the runtime default, and it is not a substitute for
the remaining durability work listed under "Remaining work".

This adapter implements the local durable half of the persistence contract in
the approved specification (dream_build.md §12.1, §12.2, §12.7.1, §12.8). It
owns its SQL and migrations in Python; the optional TypeScript/Prisma service
still owns the PostgreSQL schema. No external database, driver package or
credential is required: only the Python standard library `sqlite3` module is
used.

## Public surface

```python
from yantra.storage.sqlite import SQLiteStorage

storage = await SQLiteStorage.open(
    path,                      # host-supplied local database file
    principal=principal,       # host-authenticated Principal
    writer_capacity=128,       # bounded in-flight write commands
    reader_pool_size=4,        # bounded read-only connections (max 4)
    allow_rollback_journal=False,
)
```

`SQLiteStorage` implements the same `Storage` methods as `InMemoryStorage`:
`create_session`, `get_session`, `append_message`, `list_messages`,
`append_event` and `list_events`. It additionally exposes:

* `bind_principal(principal)` returning a `BoundSQLiteStorage` view of the same
  store for another host-authenticated principal;
* `guarantees` with the effective settings verified during construction;
* `check_integrity()` returning SQLite `quick_check` and foreign-key results;
* `close()` which drains pending work, checkpoints WAL and closes every
  connection;
* `pending_writes`, `writer_capacity`, `reader_pool_size` and `closed` for
  host diagnostics.

Only trusted host code may call `open` and `bind_principal`. Session metadata
never overrides the principal's ownership.

## Schema and migration ledger

Initial schema version 1 creates:

| Table | Purpose |
|---|---|
| `yantra_schema_migration` | version, checksum and applied time of each migration |
| `sessions` | session ID, owner/tenant scope and the canonical session payload |
| `runs` | one session association per run, enforcing run ownership |
| `messages` | per-session append ordinal plus the immutable message payload |
| `events` | per-session append ordinal, global event ID, per-run sequence |

Indexes cover owner/tenant/session lookups, session message order and
`(session_id, run_id, sequence)` event cursors.

Every open revalidates the ledger:

* a database with user tables but no ledger is rejected as unmanaged;
* every applied version must be known and its checksum must match the current
  schema statements;
* a newer or incomplete ledger is rejected;
* required tables must exist after the check.

The initial schema is applied under `BEGIN EXCLUSIVE` in one transaction. A
checksum mismatch, an unknown schema version or a missing ledger fails closed
with `SQLiteInitializationError`; the adapter never silently repairs or
downgrades an existing database.

## Verified guarantees

`SQLiteStorage.open` fails closed unless every required setting is effective:

| Guarantee | Value |
|---|---|
| `foreign_keys` | `ON`, verified per connection |
| `journal_mode` | `WAL` on a verified local filesystem |
| `synchronous` | `FULL` on the writer connection (value 2) |
| `busy_timeout` | 2000 ms |
| `wal_autocheckpoint` | 1000 pages, configured and verified |
| reader pool | at most 4 connections, `query_only=ON` |
| writer capacity | 128 ordinary commands by default |

If WAL cannot be enabled, the adapter refuses to open unless the host passes
`allow_rollback_journal=True`. That fallback activates a rollback journal,
still uses `synchronous=FULL`, and reduces the reader pool to one connection.
If neither journal mode can be verified, construction fails.

Filesystem locking is probed at startup: the adapter holds `BEGIN IMMEDIATE`
on one connection and verifies that a second connection is rejected. A
database location that cannot demonstrate real locking is rejected, so network
shared SQLite files are not silently accepted.

## Concurrency model

* One dedicated writer thread owns the only write connection. Commands are
  typed closures submitted by the asyncio loop and resolved through
  `call_soon_threadsafe`; no SQLite call runs on the event loop.
* At most `writer_capacity` write commands are in flight. The bound is enforced
  by an `asyncio.Semaphore` acquired before enqueueing, so excess callers wait
  instead of growing an unbounded queue. The writer queue itself has the same
  fixed capacity.
* A small bounded pool of reader threads owns read-only connections. Each read
  runs in a short `BEGIN`/`COMMIT` transaction and returns an immutable
  snapshot; readers cannot write.
* Every write runs in `BEGIN IMMEDIATE`/`COMMIT` and rolls back on any error,
  including domain conflicts. A failed event append therefore leaves no run
  row, no partial sequence and no partially inserted event.
* Cancellation is truthful: a command cancelled while queued is skipped by the
  writer and never commits. A command already executing may still commit, and
  the adapter does not claim otherwise.
* `close()` stops new operations, drains and releases all capacity slots,
  checkpoints WAL with `TRUNCATE`, and then stops the readers and writer.

Messages use a per-session append ordinal assigned inside the write
transaction. Events use a per-session append ordinal for list order plus a
unique `(run_id, sequence)` constraint; the next sequence must be exactly the
current maximum plus one. Event IDs are unique across the database, and a run
cannot be associated with two sessions, matching `InMemoryStorage`.

## Ownership and privacy

Sessions store `owner_id` and `tenant_id` assigned from the bound principal.
Every read and write includes both columns in the lookup, so an absent session
and a session owned by another principal or tenant are indistinguishable: both
raise `RecordNotFoundError` with the same message. Session IDs are globally
unique, so a duplicate creation attempt from another principal raises
`StorageConflictError` exactly as the in-memory adapter does.

Stored payloads are the versioned public message, event and session encodings.
Messages and events are decoded through the shared canonical readers, so
corrupt payloads fail closed with `SQLiteIntegrityError` rather than becoming
executable events. Returned objects are fresh decodes, never shared mutable
references.

## Error taxonomy

| Error | Meaning |
|---|---|
| `SQLiteInitializationError` | path, schema, journal mode, pragmas or locking cannot provide the required guarantees |
| `SQLiteIntegrityError` | stored payload or schema metadata failed validation |
| `SQLiteBusyError` | the database stayed locked beyond the busy timeout |
| `SQLiteFullError` | SQLite reported a full database or disk |
| `SQLiteCorruptError` | SQLite reported a malformed or unreadable database |
| `SQLiteClosedError` | the engine was closed before the operation ran |
| `RecordNotFoundError` | absent or foreign session, identical in both cases |
| `StorageConflictError` | duplicate session/event, run/session mismatch or wrong sequence |

Messages never contain SQL text, payloads, credentials or absolute host paths.

## Verification in this repository

Run on the development host: macOS 26.5.1 (arm64), CPython 3.12.15 from the
locked uv environment and SQLite 3.53.1.

`tests/unit/test_v1_sqlite_storage.py` covers:

* committed sessions, messages and events surviving close and reopen;
* verified WAL, `synchronous=FULL`, foreign keys, busy timeout and lock probe;
* an unmanaged database and a tampered migration checksum failing closed;
* foreign and absent sessions producing identical not-found results;
* concurrent message appends and exact per-run event sequences;
* cursor/run filtering and immutable decoded snapshots;
* rollback of run/sequence state after conflicts and duplicate event IDs;
* bounded writer backpressure with truthful cancellation of queued commands;
* closed-engine rejection and rejected open arguments;
* `quick_check`/`foreign_key_check` success.

The tests use temporary local files only. Linux shares the same stdlib code
path but has no dedicated run in this repository. Windows is not verified:
the code checks pragmas, locking and journal behavior at runtime, but this
repository has no Windows test evidence, so no Windows durability claim is
made here. The rollback-journal fallback is implemented and its fail-closed
rejection is tested, but this host always supports WAL, so the fallback was
not exercised end to end. A separate host-level probe also committed a
session, message and event and then terminated the process with `os._exit(0)`
before `close()`; a new process reopened the file and read all three back.

## Remaining work

This unit deliberately excludes, and does not claim:

* activation as the runtime default and configuration plumbing;
* run state transitions, compare-and-set versions, checkpoints and the
  durable effect journal with settlement receipts;
* detailed crash recovery, reconciliation of ambiguous outcomes, retention,
  backups and restore rehearsal;
* the preallocated emergency disk reserve, free-space admission and
  maintenance-queue priority;
* FTS5 keyword search and vector retrieval (neither is implemented in this
  adapter);
* artifact bytes, manifests, tombstones and orphan sweeps;
* database encryption (ordinary SQLite is not encrypted; OS ACLs and disk
  encryption remain host responsibilities);
* multi-process access. A single host runtime owns the write lock; other
  processes are expected to use authenticated IPC rather than opening this
  file directly.

Cancelled startup waits for initialization to settle so it can release any
connections and threads that opened. Concurrent close calls share one
shutdown task while admitted work drains.
