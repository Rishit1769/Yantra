# Local Host Persistence

`yantra.runtime.host.LocalHost` is the composition root for one local runtime host. It acquires exactly one persistence adapter for one trusted principal, negotiates that adapter's capabilities before returning, and owns the adapter until the host is closed. It does not start providers, tools or the agent loop.

## Public surface

```python
from pathlib import Path

from yantra.core.identity import Principal
from yantra.runtime import LocalHost, LocalPersistenceMode

principal: Principal = ...  # host authentication result

async with await LocalHost.open(
    principal=principal,
    data_directory=Path("/var/lib/yantra"),
) as host:
    assert host.capabilities.durable is True
    await host.storage.create_session(session)
    await host.storage.transition(request)
```

`LocalHost.open` is the only supported constructor. It returns a host whose `storage` property is a `HostStorage` port: the existing `Storage` session/message/event contract plus the `PersistenceTransitionPort` capability and transition contract. Embedding code does not import `SQLiteStorage`, `InMemoryStorage` or their bound views directly.

Properties:

- `principal` — the trusted principal every storage operation is bound to.
- `mode` — the explicitly selected `LocalPersistenceMode`.
- `storage` — the composed storage port; raises `LocalHostClosedError` after close.
- `capabilities` — the `PersistenceCapabilities` validated at startup.
- `database_path` — the durable database file, or `None` in memory mode.
- `closed` — whether close has begun releasing storage.

`LocalHost` is also an async context manager; `close` runs on exit.

## Modes

`LocalPersistenceMode.SQLITE` is the default. The caller must pass an explicit `data_directory`; the host never chooses a home-directory or application-support location on its own. The database file is `data_directory / database_name` with `database_name` defaulting to `yantra.db`. The data directory must already exist and be a directory, and `database_name` must be a plain file name (letters, digits, `.`, `_`, `-`), so traversal and drive-qualified names are rejected before any open. `writer_capacity`, `reader_pool_size` and `allow_rollback_journal` are passed to the adapter unchanged.

`LocalPersistenceMode.MEMORY` is explicit ephemeral state. It rejects a `data_directory` argument rather than silently ignoring it, and it reports `durable=False` with `atomic_transitions=True`. Nothing survives process exit, so consequential external effects must not be authorized against this mode.

The mode is validated before acquisition; an unknown value raises `LocalHostConfigurationError`.

## Startup and failure semantics

1. Configuration is validated (mode, data directory, database name, capacities).
2. The adapter is acquired: `SQLiteStorage.open` for SQLite, an `InMemoryStorage` view bound to the principal for memory.
3. `capabilities()` is negotiated and validated:
   - `require_transition_support()` must pass (atomic transitions and a known schema version);
   - SQLite mode must report `durable=True`;
   - memory mode must report `durable=False`.

If negotiation fails — or the open itself fails — startup raises the typed persistence or configuration error. SQLite initialization failure propagates as `SQLiteInitializationError` and is never converted into an implicit memory host. When the adapter was already acquired, it is released before the exception propagates, including when the failure is cancellation: the caller's cancellation is re-raised only after the release completes.

Error taxonomy:

- `LocalHostConfigurationError` — incoherent host configuration, including a missing or invalid data directory, a non-plain database name or a non-positive capacity. Subclass of `ConfigurationError`.
- `SQLiteInitializationError` and the other `SQLiteStorageError` subclasses — the durable backend could not provide its required guarantees; propagated unchanged.
- `PersistenceCapabilityError` / `PersistenceSchemaError` — the backend contradicts the requested mode, cannot commit atomic transitions, or reports an unknown schema version.
- `LocalHostClosedError` — the host's storage was already released. Subclass of `StorageError`.

## Shutdown

`close` is idempotent and safe to call concurrently. Repeated calls return after the first release, and a second call never opens or re-releases the adapter. A cancellation delivered during close is re-raised only after the underlying writer and reader pool are released, so ownership is never abandoned mid-shutdown. Once close begins, `host.closed` is true and `host.storage` raises `LocalHostClosedError`.

Memory mode has no external resource; its close path is a completed no-op.

## Limitations

- One host instance owns one adapter and one database file. A single process writer is assumed, matching the SQLite adapter's bounded writer model; other processes must use authenticated IPC rather than opening the same writer.
- There is no process-global host and no lazy singleton. Applications compose a host explicitly per principal and lifetime.
- Event sourcing inside the agent loop, durable effect authorization/execution, checkpoint recovery, disk-reserve integration and the optional remote (Prisma/PostgreSQL) backend are not wired by this boundary. The host exposes the transition port; it does not drive the run loop.
- The host does not create directories, credentials or provider clients. Configuration and authentication remain the embedding application's responsibility.
- No CLI command selects a host mode yet.

## Related contracts

- [Persistence architecture](persistence-architecture.md) — modes, guarantees and transport.
- [Persistence transition contract](persistence-transition-contract.md) — atomic request, CAS, idempotency and checkpoints.
- [SQLite storage](sqlite-storage.md) — adapter lifecycle, pragmas and migrations.
