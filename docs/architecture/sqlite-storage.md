# SQLite Storage

Status: implemented and tested for sessions, messages, execution events,
atomic run-state transitions with checkpoints and idempotent replay, an
optional verified emergency disk reserve for free-space admission, and the
durable effect journal (transactions A/B/C, pre-dispatch proof and trusted
approval/lease provisioning) through a principal-bound adapter. The
[local host](local-host-persistence.md) uses this adapter by default without a
reserve and therefore does not claim guaranteed effect durability.

This adapter implements the local durable half of the persistence contract in
the approved specification (dream_build.md §12.1, §12.2, §12.4, §12.7.1,
§12.8 and §13.1). It owns its SQL and migrations in Python; the optional
TypeScript/Prisma service still owns the PostgreSQL schema. No external
database, driver package or credential is required: only the Python standard
library `sqlite3` module is used.

## Public surface

```python
from yantra.storage.sqlite import SQLiteStorage

storage = await SQLiteStorage.open(
    path,                          # host-supplied local database file
    principal=principal,           # host-authenticated Principal
    writer_capacity=128,           # bounded in-flight ordinary write commands
    reader_pool_size=4,            # bounded read-only connections (max 4)
    allow_rollback_journal=False,
    wal_checkpoint_bytes=16 << 20, # passive checkpoint threshold (16 MiB)
    wal_soft_limit_bytes=64 << 20, # ordinary-write pause threshold (64 MiB)
    emergency_reserve=None,        # optional SQLiteReserveConfig, off by default
    effect_authority=None,         # optional host EffectAuthoritySource
)
```

`SQLiteStorage` implements the same `Storage` methods as `InMemoryStorage`:
`create_session`, `get_session`, `append_message`, `list_messages`,
`append_event` and `list_events`. It additionally implements
`PersistenceTransitionPort` and exposes:

* `transition(request)` to commit one atomic run-state transition;
* `capabilities()` reporting the negotiated persistence guarantees;
* `get_checkpoint(session_id, checkpoint_id)` for a committed safe boundary;
* `bind_principal(principal)` returning a `BoundSQLiteStorage` view of the same
  store for another host-authenticated principal;
* `guarantees` with the effective settings verified during construction;
* `check_integrity()` returning SQLite `quick_check` and foreign-key results;
* `wal_diagnostics()` returning a cached writer-owned
  `SQLiteWalDiagnostics` snapshot (journal mode, verified autocheckpoint, page
  size, frame counts, physical WAL bytes, pressure state and counters);
* `emergency_reserve_diagnostics()` returning a cached writer-owned
  `SQLiteReserveDiagnostics` snapshot when a reserve was configured, or an
  `unconfigured` snapshot otherwise;
* `effect_journal`, a principal-bound `SQLiteEffectJournal` exposing typed
  transaction A/B/C, pre-dispatch proof and trusted approval/lease provisioning
  (see [Durable effect journal wiring](#durable-effect-journal-wiring));
* `close()` which drains both writer lanes and pending reads, checkpoints WAL
  and closes every connection;
* `pending_writes`, `writer_capacity`, `critical_writer_capacity`,
  `reader_pool_size` and `closed` for host diagnostics.

Only trusted host code may call `open` and `bind_principal`. Session metadata
never overrides the principal's ownership.

The reserved settlement lane is reached only through the private
`_run_settlement(operation)` seam on `SQLiteStorage` and through the
`effect_journal` settlement/pre-dispatch operations. It is intentionally not
part of the ordinary write surface: no session, message, event or transition
caller can mark its work critical, so ordinary work cannot consume the 32
reserved slots. Effect settlement still runs on the single writer connection in
`synchronous=FULL`.

## Two version numbers

Two independent versions are reported and must not be confused:

| Report | Meaning |
|---|---|
| `storage.guarantees.schema_version` | on-disk migration-ledger version (`7` today) |
| `(await storage.capabilities()).schema_version` | shared persistence protocol version (`1`), checked against `MIN_SUPPORTED_BACKEND_SCHEMA_VERSION`/`SUPPORTED_BACKEND_SCHEMA_VERSION` |

Migrations 2 through 7 are local storage details. They add transition,
effect-journal, artifact metadata/lease, durable retained-memory and schedule
admission tables plus the additive memory keyword term-lookup index without
changing the canonical request, result or capability contract, so the shared
protocol version stays at 1.

## Schema and migration ledger

Initial schema version 1 creates:

| Table | Purpose |
|---|---|
| `yantra_schema_migration` | version, checksum and applied time of each migration |
| `sessions` | session ID, owner/tenant scope and the canonical session payload |
| `runs` | one session association per run, enforcing run ownership |
| `messages` | per-session append ordinal plus the immutable message payload |
| `events` | per-session append ordinal, global event ID, per-run sequence |

Additive migration version 2 creates:

| Table | Purpose |
|---|---|
| `run_state` | the last committed run state and `state_version` (CAS value) |
| `checkpoints` | committed safe-boundary checkpoints, one per run state version |
| `transition_receipts` | original committed result per `(owner, tenant, idempotency key)` |

Additive migration version 3 creates the durable effect journal:

| Table | Purpose |
|---|---|
| `effect_journal_effect` | logical effect identity, exact binding, state and version |
| `effect_journal_lease` | live `(owner, run)` fence token with policy/epoch stamp |
| `effect_journal_approval` | typed, digest-only approval grant and its consumption |
| `effect_journal_retry_authority` | original bounded retry authority |
| `effect_journal_attempt` | one claimed/redeemed/settled attempt per sequence |
| `effect_journal_outbound_intent` | committed intent before the network boundary |
| `effect_journal_event` | ordered authorization/redemption/settlement events |
| `effect_journal_settlement` | minimal receipt and committed effect version |
| `effect_journal_observation` | normalized evidence and uncertainty reason |
| `effect_journal_predispatch_evidence` | proven non-dispatch proof |
| `effect_journal_batch_continuation` | one-slot-at-a-time batch cursor |

Migration 3's statements are frozen in `sqlite_effect_schema.py` as a verbatim
copy of the committed effect-journal DDL. It deliberately does not import the
effect module's live setup tuple: a later effect-journal change must not alter
what migration 3 already recorded, and every existing v3 database fails closed
if the checksum ever stops matching. v1 and v2 statements and checksums are
unchanged by this migration.

Additive migration version 4 creates the artifact metadata and read-lease
tables:

| Table | Purpose |
|---|---|
| `artifact_metadata` | owner/tenant-scoped artifact identity, content reference, lineage and tombstone evidence |
| `artifact_leases` | bounded read lease bound to an exact artifact version and digest |

Migration 4's statements are frozen in `sqlite_artifacts.py` as a verbatim copy
of the reviewed DDL, and v1-v3 statement bodies and checksums are unchanged. A
v3 database is snapshotted and verified before v4 runs. Artifact byte staging is
wired through this ledger; see
[sqlite-artifact-writer.md](sqlite-artifact-writer.md).

Additive migration version 5 creates the frozen durable retained-memory tables
(`memory_record`, `memory_content`, `memory_keyword`, `memory_tombstone` and
`memory_epoch`; see [memory-storage.md](../database/memory-storage.md)).
Additive migration version 6 adds only the covering
`memory_keyword_term_lookup (owner_id, tenant_id, token, memory_id)` index for
bounded per-term keyword seeks. Both are additive: v1-v5 statement bodies and
recorded checksums are unchanged, an existing v5 database is snapshotted to a
verified `<database>.pre-migration-v5-*.bak` before the index is created, and
the backup verifier's frozen table map records that v6 owns the same exact
table set as v5. Migration 6 refuses any pre-existing same-name index, and both
open and snapshot verification check the exact v6 memory table columns and
covering-index columns/order before candidate work, failing closed without
modifying a suspicious index.

Additive migration version 7 creates the durable schedule admission tables
(§15.3, §15.6):

| Table | Purpose |
|---|---|
| `schedule_definition` | owner/tenant-scoped schedule id, monotonically increasing version, canonical definition JSON and digest, enabled flag, `next_due_utc`, `last_evaluated_utc` and update time |
| `schedule_occurrence` | scope-unique occurrence id, schedule id/version, canonical local time with fold, due UTC, state (`claimed`, `missed`, `completed`, `failed`, `cancelled`), optional unique `run_id`, claim/settle times |

Migration 7 also adds the `schedule_definition_next_due
(owner_id, tenant_id, next_due_utc)` index for earliest-due wake calculation.
Its statements are frozen in `sqlite_schedule_schema.py` and checksummed like
migrations 3-6; v1-v6 statement bodies and recorded checksums are unchanged. An
existing v6 database is snapshotted to a verified
`<database>.pre-migration-v6-*.bak` before v7 runs. Open and snapshot
verification require the exact v7 schedule table columns and earliest-due index
shape, and the backup verifier's frozen table map records that v7 owns exactly
the v6 tables plus the two schedule tables.

Indexes cover owner/tenant/session lookups, session message order,
`(session_id, run_id, sequence)` event cursors, run-state lookup by session and
checkpoint boundaries by run.

Every open revalidates the ledger:

* a database with user tables but no ledger is rejected as unmanaged;
* every applied version must be known; a newer or forged version is rejected;
* the checksum recorded for each applied version must match that migration's
  immutable statements; applied v1, v2 and v3 statements and checksums are
  never rewritten;
* applied versions must be contiguous from 1, so a gap is rejected rather than
  fabricated;
* any missing known migration is applied inside the migration write
  transaction that verified the ledger, and all required tables must exist
  afterwards.

A checksum mismatch, an unknown schema version or a missing ledger fails closed
with `SQLiteInitializationError`; the adapter never silently repairs or
downgrades an existing database. A v1-only or v2-only database is upgraded in
place and keeps its sessions, runs, events, ordering and transition rows; a
database that already records version 3 is never re-migrated.

## Pre-migration snapshot

An existing database whose ledger is older than this adapter is never upgraded
without a verified copy of its committed state. Inside the migration
transaction, after the ledger has been verified and before the first migration
statement, the adapter:

1. holds the single migration writer — `BEGIN EXCLUSIVE` in WAL, and `BEGIN
   IMMEDIATE` with a rollback journal, where `EXCLUSIVE` would block the
   snapshot reader while still excluding every other writer;
2. writes a snapshot beside the database with the SQLite backup API
   (`yantra.storage.sqlite_backup.backup_database`), so committed WAL content is
   included without copying live `-wal`/`-shm` files;
3. validates the snapshot fully — `integrity_check`, `foreign_key_check`, the
   recorded ledger and checksum, per-run event order and payload identity — and
   requires its ledger version to equal the version being migrated from;
4. publishes it only after validation, as
   `<database>.pre-migration-v<from>-<UTC timestamp>-<random>.bak`, with
   owner-only permissions, no overwrite and no existing journal sidecar.

The snapshot is therefore exactly the committed pre-migration state: the writer
holds the write lock for the whole operation, so no other connection can commit
between the copy and the migration. A snapshot that cannot be written, validated
or published aborts the open; the transaction rolls back, the old ledger and its
rows stay in place and readable, and no writer or reader thread is started.

Initial creation and a database already at the current ledger version do not
produce this snapshot. If the database directory cannot prove a private
destination — a symlinked or (on POSIX) group- or world-writable directory, an
environment where atomic no-overwrite publication is unavailable, or a source
that changes identity during the copy — the upgrade fails closed instead of
proceeding without a backup. Backup scheduling, rotation and restore wiring
remain separate, as documented in [sqlite-backup.md](sqlite-backup.md).

## Verified guarantees

`SQLiteStorage.open` fails closed unless every required setting is effective:

| Guarantee | Value |
|---|---|
| `foreign_keys` | `ON`, verified per connection |
| `journal_mode` | `WAL` on a verified local filesystem |
| `synchronous` | `FULL` on the writer connection (value 2) |
| `busy_timeout` | 2000 ms |
| `wal_autocheckpoint` | 1000 pages, set and read back on the writer connection itself |
| `wal_checkpoint_bytes` | 16 MiB outstanding frames, then a PASSIVE checkpoint |
| `wal_soft_limit_bytes` | 64 MiB outstanding frames, then ordinary writes pause |
| reader pool | at most 4 connections, `query_only=ON` |
| writer capacity | 128 ordinary commands by default |
| settlement capacity | 32 reserved critical commands, internal seam only |
| emergency reserve | off by default; when selected, allocated and verified on the database volume before the writer starts |
| reserve demand bounds | `ordinary_demand_bytes` / `critical_demand_bytes`, each within the reserve policy bound |

If WAL cannot be enabled, the adapter refuses to open unless the host passes
`allow_rollback_journal=True`. That fallback activates a rollback journal,
still uses `synchronous=FULL`, and reduces the reader pool to one connection.
If neither journal mode can be verified, construction fails.

Filesystem locking is probed at startup: the adapter holds `BEGIN IMMEDIATE`
on one connection and verifies that a second connection is rejected. A
database location that cannot demonstrate real locking is rejected, so network
shared SQLite files are not silently accepted.

## WAL checkpointing and pressure admission

The writer connection — not the short-lived setup connection — sets
`PRAGMA wal_autocheckpoint = 1000` and reads the value back; a writer that
cannot keep that setting fails closed before the engine starts. Two byte
thresholds bound the log and drive admission (§12.8 candidate values):

* after a command, once the physical `-wal` file reaches
  `wal_checkpoint_bytes` (16 MiB), the writer runs one bounded
  `PRAGMA wal_checkpoint(PASSIVE)` and records its result;
* if the frames that are committed but not yet copied into the database still
  exceed `wal_soft_limit_bytes` (64 MiB), ordinary writes are rejected with
  `SQLiteWalPressureError` until a checkpoint can free them; the reserved
  settlement lane is not subject to admission and keeps committing receipts;
* the next ordinary command re-runs the checkpoint before admission, so a
  reader that finished restores ordinary writes without operator action.

Only PASSIVE checkpoints run while the store is open, so SQLite never removes
frames a live reader still needs and the adapter never truncates a needed log.
The only TRUNCATE checkpoint runs during `close()`, after the reader pool has
stopped.

Pressure is measured from outstanding logical frames (`log - checkpointed` in
the checkpoint result), never from the physical file length: a WAL that was
fully checkpointed but keeps its preallocated file is reusable, reports zero
outstanding bytes and never pauses writes. When the result is not measurable
(the rollback-journal fallback reports `-1`), no pressure is reported and
admission is unchanged. `wal_diagnostics()` exposes these numbers, the busy
flag, the physical length and the checkpoint/rejection counters as a cached
snapshot without issuing SQL, so a host can poll pressure cheaply.

A slow reader therefore costs checkpoint progress and, past the soft limit,
temporary ordinary-write rejection — never its own snapshot and never a
settlement receipt.

## Emergency reserve admission

When the host passes `emergency_reserve=SQLiteReserveConfig(...)`, the adapter
opens the preallocated reserve described in
[sqlite-emergency-reserve](sqlite-emergency-reserve.md) with the database's
parent directory as `expected_volume_of`. A missing primitive, a symlinked or
relative directory, a reserve on another device or unproven allocation fails the
open with `SQLiteInitializationError`; the store never claims capacity it did
not verify. Without this argument the ordinary local mode is unchanged and
makes no guaranteed effect-durability claim.

Admission runs on the single writer thread for each dequeued command, after the
WAL-pressure check, and charges a bounded predicted growth bound:

* ordinary writes require `ordinary_demand + safety_margin + reserve` free
  bytes, otherwise they are rejected with `SQLiteDiskReserveError` and store
  nothing;
* a reserved-lane settlement under normal headroom needs `critical_demand + safety_margin`.
  If free space is short, the writer releases the reserve once for that pressure
  event, measures the freed space again and admits the settlement only when it
  genuinely fits; otherwise it refuses with `SQLiteDiskReserveError`;
* after a release, the next ordinary write attempts a guarded `recreate()`.
  Until that allocation is proven and normal headroom returns, ordinary writes
  stay refused. A persistent ENOSPC therefore leaves the store released with
  nothing new committed, so the host can stop external dispatch and reconcile.

The gate is a space decision only. It does not checkpoint or truncate WAL,
dispatch effects or charge artifact bytes; those remain separate units. It does
gate the new effect-journal work described below: without a configured reserve
there is no proven capacity to declare a new consequence, while settlement of
an already-authorized effect still uses the measured critical path.

## Durable effect journal wiring

`storage.effect_journal` returns a principal-bound `SQLiteEffectJournal` over
the same single writer. It exposes only typed, frozen contract models; no
operation accepts a connection, SQL text or callable:

| Operation | Commit | Writer lane |
|---|---|---|
| `persist_trusted_approval(request, decision, binding=...)` | approval grant | ordinary |
| `provision_lease_fence(request)` | lease insert/rotation | ordinary |
| `authorize_effect_attempt(request, invocation_id=..., claim_id=...)` | transaction A | ordinary + required reserve |
| `redeem_effect_claim(request)` | transaction B | ordinary + required reserve |
| `settle_effect_attempt(request)` | transaction C | reserved settlement |
| `record_pre_dispatch_failure(request)` | proven non-dispatch | reserved settlement |

The trusted clock, live policy version and authority epoch come from a
host-owned `EffectAuthoritySource` passed once to `SQLiteStorage.open`; it is
sampled by `effect_sql` after `BEGIN IMMEDIATE` on the writer thread, so a
caller cannot age a pre-lock sample or back-date an expiry. When no source is
configured, every effect operation fails closed with
`EffectJournalUnavailableError` and commits nothing.

Every persisted command is also bound to real scope. On the same writer
connection, and before the journal transaction starts, the adapter joins the
binding's `run_id` (and, for a trusted approval, its `session_id`) to the
committed `runs` and `sessions` rows. A run that does not exist, or whose
session belongs to another owner or tenant, is denied with
`EffectJournalDenied`; no lease, approval or effect row is written. The proof
runs inside the synchronous writer command that owns the single write
connection, so no other writer can insert or remove the run between the check
and the commit, and a rejection samples no host authority.

Deleting a session or run while an effect is still in flight therefore makes
further journal writes for that run fail closed; retention must remove
settled effect rows before the run they reference.

New consequential work requires proven space:

* `capabilities().durable_effect_journal` requires host-bound trusted authority
  and a currently verified same-volume reserve.
* authorization and redemption are ordinary commands with a hard
  `require_reserve` flag. Without a configured reserve the writer refuses with
  `SQLiteDiskReserveError(reason="reserve_unconfigured")` before the journal
  transaction starts; under pressure it refuses with the measured admission
  reason;
* settlement and pre-dispatch proof run on the reserved lane, so an effect that
  was already authorized can still record a truthful receipt or a proven
  non-dispatch after the reserve has been released once for that pressure
  event.

Each operation runs entirely inside one synchronous writer command. No
`await`, external provider call or other blocking I/O happens while a journal
transaction is open; the asyncio loop only schedules the command and awaits its
future. External dispatch, provider queries, recovery runs, retry-authority
provisioning and restore fencing remain separate units.

## Durable schedule admission

`storage.schedules` returns a principal-bound `SQLiteScheduleStore` over the
same single writer. Every mutation runs inside one `BEGIN IMMEDIATE`
transaction and only the bound principal's owner/tenant scope is read or
written:

| Operation | Behavior |
|---|---|
| `upsert(definition, now_utc=None)` | Persists a `ScheduleDefinition`; an existing schedule id requires a strictly greater version. Already claimed occurrence rows are preserved; `last_evaluated_utc` and the first `next_due_utc` are anchored at `now_utc` (current UTC wall clock when omitted). |
| `disable(schedule_id, now_utc=None)` | Marks the schedule disabled and clears `next_due_utc`. |
| `earliest_due()` | Returns the earliest enabled `next_due_utc` in scope, or `None`, over the reader pool. |
| `next_wake_delay(now_utc)` | Returns non-negative seconds until `earliest_due()`, or `None` when idle; monotonic waiting remains the host timer's job. |
| `claim_due(now_utc)` | Processes at most 64 due enabled schedules ordered by `next_due_utc`, calls pure `due_occurrences`, claims each runnable occurrence with a fresh `uuid4` run id, records missed occurrences as `missed` with no run id, settles overlap policy, then advances `last_evaluated_utc` to `now` and `next_due_utc` via `next_occurrence`. |
| `settle(occurrence_id, state, now_utc=None)` | Transitions one claimed occurrence to `completed`, `failed` or `cancelled`; foreign, missing or already settled rows fail closed. |

Occurrence ids are the deterministic hashes from
`yantra.workflows.schedule`, and `(owner_id, tenant_id, occurrence_id)` is the
primary key, so repeated polling, restarts and concurrent claimers insert at
most one row per firing and `claim_due` returns only rows newly claimed by that
call. `INSERT OR IGNORE` preserves an existing claimed row when a definition
version is edited. Catch-up is bounded by the definition's `catch_up_cap`
(prototype maximum 3) and `catch_up_window_seconds`; occurrences the pure
planner reports as missed are persisted as `missed` and never imply success.
Default overlap `no_overlap` (and `skip`) records newly due occurrences as
`missed` while any earlier occurrence of the schedule remains `claimed`;
`defer` leaves them unclaimed without advancing `last_evaluated_utc` so a
later claim retries them after settlement. No polling loop, execution engine,
scheduled email sending or outbound notification path is implemented in this
store.

## Concurrency model

* One dedicated writer thread owns the only write connection. Commands are
  typed closures submitted by the asyncio loop and resolved through
  `call_soon_threadsafe`; no SQLite call runs on the event loop.
* The writer has two bounded FIFO lanes: `writer_capacity` ordinary commands
  (128 by default) and a fixed 32-slot reserved settlement lane. Each lane has
  its own `asyncio.Semaphore` acquired before enqueueing, so an ordinary
  backlog can never consume settlement slots and excess callers wait instead of
  growing an unbounded queue. Each lane's deque has the same fixed capacity.
* Scheduling is fair and deterministic: while a settlement command waits, at
  most 16 ordinary commands run before it is served, and a continuous
  settlement stream still leaves ordinary commands progressing. FIFO order is
  preserved within each lane.
* WAL pressure admission happens on the writer as commands are dequeued: an
  ordinary command first re-runs the bounded PASSIVE checkpoint and is then
  rejected with `SQLiteWalPressureError` if the log is still pinned above the
  soft limit, while a settlement command is never rejected by WAL pressure.
* When an emergency reserve is configured, the writer next runs its
  free-space admission on the same thread, so space checks are serialized with
  the write. Ordinary and settlement commands then share the reserve decision
  described above instead of assuming queue priority proves capacity.
* A small bounded pool of reader threads owns read-only connections. Each read
  runs in a short `BEGIN`/`COMMIT` transaction and returns an immutable
  snapshot; readers cannot write.
* Every write runs in `BEGIN IMMEDIATE`/`COMMIT` and rolls back on any error,
  including domain conflicts. A failed event append therefore leaves no run
  row, no partial sequence and no partially inserted event.
* Cancellation is truthful: a command cancelled while queued is skipped by the
  writer and never commits, and the slot returned is the one belonging to that
  command's lane. A command already executing may still commit, and the adapter
  does not claim otherwise. A cancelled transition stores no receipt, so
  retrying the same request is a fresh commit rather than a replay.
* Close drains the ordinary lane, the settlement lane and the reader pool that
  were admitted before closing. New submissions after close fail with
  `SQLiteClosedError`; queued work that cannot be drained by a stopped writer
  is resolved with a typed `SQLiteStorageError` instead of hanging.

Messages use a per-session append ordinal assigned inside the write
transaction. Events use a per-session append ordinal for list order plus a
unique `(run_id, sequence)` constraint; the next sequence must be exactly the
current maximum plus one. Event IDs are unique across the database, and a run
cannot be associated with two sessions, matching `InMemoryStorage`.

## Atomic run-state transitions

`transition(request)` and `append_event(event)` share the same writer and the
same event-ordering rules, so a transition can follow legacy appends and vice
versa. One `BEGIN IMMEDIATE` transaction performs, in order:

1. the `require_principal` binding check and the owner/tenant session lookup,
   where a foreign session is indistinguishable from an absent one;
2. the idempotency receipt lookup for the authenticated owner/tenant;
3. the run/session binding check;
4. the compare-and-set against `run_state.state` and `run_state.state_version`
   (an absent row means `created` at version 0);
5. the duplicate-checkpoint check;
6. the ordered event append at the next sequence;
7. the optional checkpoint insert, the new run state and the receipt.

If any step fails, the transaction rolls back and nothing from the request is
stored. Two requests that expect the same version therefore cannot both
commit: the writer serializes them and the second observes the committed
version and raises `StorageConflictError`.

A repeated request with the same owner, tenant and idempotency key whose
canonical digest matches returns the original `TransitionResult` with
`replayed=True`, including its original commit time. The same key with a
different digest raises `IdempotencyConflictError` and appends nothing. The
receipt is scoped to the authenticated owner and tenant, so a foreign principal
cannot observe or collide with another owner's key. The stored result is
durable, so replay still works after close and reopen.

A checkpoint is stored only when the request commits, and only at the state
version and event cursor of that commit; checkpoints are unique per run state
version. `get_checkpoint` requires both the session scope and a run belonging
to that session. This supports §13.1 recovery: load a committed checkpoint,
validate policy and owner, and never resume from a partial stream or an
in-flight external call. It does not itself implement recovery or effect
reconciliation.

## Ownership and privacy

Sessions store `owner_id` and `tenant_id` assigned from the bound principal.
Every read and write includes both columns in the lookup, so an absent session
and a session owned by another principal or tenant are indistinguishable: both
raise `RecordNotFoundError` with the same message. Session IDs are globally
unique, so a duplicate creation attempt from another principal raises
`StorageConflictError` exactly as the in-memory adapter does. Transition
receipts are keyed by the request's owner and tenant, which the port requires
to equal the bound principal's.

Stored payloads are the versioned public message, event, checkpoint and
session encodings. Messages and events are decoded through the shared canonical
readers, so corrupt payloads fail closed with `SQLiteIntegrityError` rather than
becoming executable events. Returned objects are fresh decodes, never shared
mutable references.

## Error taxonomy

| Error | Meaning |
|---|---|
| `SQLiteInitializationError` | path, schema, journal mode, pragmas or locking cannot provide the required guarantees |
| `SQLiteIntegrityError` | stored payload or schema metadata failed validation |
| `SQLiteBusyError` | the database stayed locked beyond the busy timeout |
| `SQLiteFullError` | SQLite reported a full database or disk |
| `SQLiteCorruptError` | SQLite reported a malformed or unreadable database |
| `SQLiteClosedError` | the engine was closed before the operation ran |
| `SQLiteWalPressureError` | the WAL is pinned above the soft limit; ordinary writes are paused while critical settlement continues |
| `SQLiteDiskReserveError` | the emergency reserve does not admit this write or settlement at measured capacity; `reason` carries the typed admission reason |
| `RecordNotFoundError` | absent or foreign session or checkpoint, identical in both cases |
| `StorageConflictError` | duplicate session/event/checkpoint, run/session mismatch, wrong sequence or stale run state |
| `IdempotencyConflictError` | an idempotency key was reused with a changed canonical request |
| `PersistenceTransitionError` | the request does not bind the authenticated principal |

Messages never contain SQL text, payloads, credentials or absolute host paths.

## Verification in this repository

Run on the development host: macOS 26.5.1 (arm64), CPython 3.12.15 from the
locked uv environment and SQLite 3.53.1.

`tests/unit/test_v1_sqlite_storage.py` covers the baseline surface:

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

`tests/unit/test_v1_sqlite_transitions.py` covers the additive transition work:

* durable/atomic capability reporting and the two version numbers;
* state, event and checkpoint committed together in one transaction;
* eight concurrent writers from one expected version yielding exactly one
  winner and seven typed conflicts;
* concurrent identical requests committing once and replaying the rest;
* same-key/same-digest replay returning the original commit time, including
  after close and reopen;
* same-key/changed-digest rejection without a second event;
* stale-version conflicts leaving committed state untouched;
* cross-owner transitions not found, borrowed requests rejected, and no
  receipt written;
* rollback of state, checkpoint and receipt when the event sequence fails;
* a v1-only database (built from the frozen v1 statements) upgraded in place
  with a consistent pre-migration backup that remains a valid v1 file;
* unknown, gapped and checksum-mismatched ledgers failing closed;
* a queued transition cancelled before execution committing nothing and
  retrying successfully;
* legacy `append_event` interop sharing the same ordering.

`tests/unit/test_v1_sqlite_schedule.py` covers durable schedule admission:

* a v6 database upgrading to v7 with a verified `pre-migration-v6` snapshot
  and preserved session data;
* repeated `claim_due` calls and close/reopen returning each occurrence at most
  once with one persisted claimed row;
* ten missed daily occurrences after restart claiming at most three and
  recording the other seven as missed;
* default `no_overlap` recording a newly due occurrence as missed while a prior
  claim remains unsettled, and `defer` retrying after settlement;
* a version edit preserving an already claimed row while rejecting a
  non-increasing version;
* foreign scope unable to read, claim, settle, disable or write a mismatched
  definition;
* `earliest_due`, `next_wake_delay`, `disable` and settlement state validation,
  plus rejection of naive timestamps.

`tests/unit/test_v1_sqlite_migration_backup.py` covers the mandatory
pre-migration snapshot gate:

* a v1 database upgraded with exactly one verified
  `<db>.pre-migration-v1-*.bak` sibling that still records ledger 1, contains
  only v1 tables, and preserves session, message and event identity and order;
* a corrupted snapshot aborting the upgrade, leaving the old ledger, tables and
  rows untouched and independently readable, with nothing published;
* a database directory that cannot prove a private destination failing closed
  before any migration statement runs;
* no snapshot for a fresh database or an already current ledger;
* two concurrent opens serializing on the migration writer and producing
  exactly one snapshot;
* the rollback-journal fallback (`BEGIN IMMEDIATE`) taking and verifying the
  snapshot before migrating.

`tests/unit/test_v1_sqlite_critical_queue.py` covers the reserved settlement
lane with deterministic, gate-blocked backlogs rather than wall-clock races:

* the settlement lane admits and completes 32 commands while the ordinary lane
  is fully saturated, and a 33rd settlement command waits for a settlement
  slot rather than borrowing an ordinary slot;
* no public open or write method accepts a `critical` or `lane` argument, so
  ordinary callers cannot designate their work critical;
* saturated lanes make fair progress in FIFO order, with no more than 16
  ordinary commands between consecutive settlement commands and ordinary work
  still completing after a settlement burst;
* cancelling a queued settlement command releases a settlement slot (a
  replacement settlement command is admitted and runs), not an ordinary slot;
* `close()` drains both lanes' admitted work, leaves `pending_writes == 0`, and
  rejects later ordinary and settlement submissions with `SQLiteClosedError`.

`tests/unit/test_v1_sqlite_wal_pressure.py` covers checkpointing and pressure
admission with a real pinned reader connection:

* the writer connection reports the verified 1000-page autocheckpoint, its page
  size and the configured thresholds, and a writer that loses the setting fails
  the open closed;
* a pinned reader pushes outstanding frames past the soft limit, ordinary
  writes fail with `SQLiteWalPressureError` (storing nothing) while reads still
  work, and the next ordinary write after the reader closes is re-admitted
  because it re-runs the PASSIVE checkpoint;
* critical settlement commits and stays durable through close/reopen while
  pressure persists, and ordinary writes stay paused;
* the pinned snapshot is unchanged, the WAL is not truncated and
  `PRAGMA integrity_check` still reports `ok` during pressure;
* a fully checkpointed but physically large WAL reports zero outstanding bytes,
  no pressure and admits further writes;
* the rollback-journal fallback reports no WAL pressure and keeps writing;
* inconsistent threshold arguments are rejected.

`tests/unit/test_v1_sqlite_reserve_writer.py` covers emergency-reserve admission
with a scripted same-volume volume model and a real reserve allocation:

* a store opened without a reserve stays usable and reports an unconfigured
  snapshot;
* unsupported directory primitives, a reserve directory on another volume, a
  relative directory and an oversized predicted demand fail the open closed;
* a verified same-volume reserve admits ordinary writes and a normal-capacity
  settlement without releasing the reserve, and a clean close removes only that
  reserve file before a reopen re-allocates it;
* low space rejects ordinary writes with `SQLiteDiskReserveError` and stores
  nothing, while a bounded settlement releases the reserve exactly once, then a
  second settlement under the same pressure is refused with the release count
  unchanged;
* after space recovers, the next ordinary write recreates and re-verifies the
  reserve before committing; persistent ENOSPC leaves the store released and
  ordinary writes stopped; unmeasurable space denies both lanes.

The tests use temporary local files only. Linux shares the same stdlib code
path but has no dedicated run in this repository. Windows is not verified:
the code checks pragmas, locking and journal behavior at runtime, but this
repository has no Windows test evidence, so no Windows durability claim is
made here. The rollback-journal fallback is exercised end to end (open,
migration gate and writes) with the journal mode forced, because this host
always supports WAL.

## Remaining work

This unit deliberately excludes, and does not claim:

* persistence of transitions throughout the engine run loop;
* the durable effect journal and external-effect request/receipt settlement,
  crash reconciliation of ambiguous outcomes and settlement semantics on the
  reserved lane (this unit provides scheduling capacity only);
* backup/restore beyond the verified snapshot, retention, backup rotation and
  restore wiring of the [verified backup and restore primitives](sqlite-backup.md);
* the durable effect schema binding, external-effect dispatch and artifact byte
  demand; the emergency reserve gates admission by measured space, but effect
  settlement integration and artifact demand are separate units;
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

The writer checks the existing WAL at startup. If WAL pressure cannot be measured, ordinary writes pause until the probe recovers. Already confirmed writes and reserved settlement admission retain their outcomes.
