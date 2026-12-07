# Local Host Persistence

`yantra.runtime.host.LocalHost` is the composition root for one local runtime host. It acquires exactly one persistence adapter for one trusted principal, negotiates that adapter's capabilities before returning, and owns the adapter until the host is closed. It does not start providers, tools or the agent loop itself; the execution engine can run through it when durable run state is required.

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
   - memory mode must report `durable=False`;
   - when effect support was requested, the backend must also report `durable_effect_journal=True`.

If negotiation fails — or the open itself fails — startup raises the typed persistence or configuration error. SQLite initialization failure propagates as `SQLiteInitializationError` and is never converted into an implicit memory host. When the adapter was already acquired, it is released before the exception propagates, including when the failure is cancellation: the caller's cancellation is re-raised only after the release completes.

Error taxonomy:

- `LocalHostConfigurationError` — incoherent host configuration, including a missing or invalid data directory, a non-plain database name or a non-positive capacity. Subclass of `ConfigurationError`.
- `LocalHostEffectUnavailableError` — durable effect support was not configured for this host, or memory mode was asked for it. Subclass of `LocalHostConfigurationError` with code `local_host_effect_unavailable`.
- `SQLiteInitializationError` and the other `SQLiteStorageError` subclasses — the durable backend could not provide its required guarantees; propagated unchanged.
- `PersistenceCapabilityError` / `PersistenceSchemaError` — the backend contradicts the requested mode, cannot commit atomic transitions, reports an unknown schema version, or cannot currently prove the durable effect journal that the host requested.
- `LocalHostClosedError` — the host's storage was already released. Subclass of `StorageError`.
- `RunSettlementUncertainError` — a durable transition did not confirm inside its bounded wait and may still commit on the writer. Subclass of `StorageError`; see below.

## Host-backed run transitions

`AgentExecutionEngine.run_with_host(host, config, *, cancellation=None)` — equivalently `run(config, host=host)` — executes one bounded run whose state transitions are durable. Without a host, `run` keeps the legacy in-memory behaviour unchanged.

The host-backed path has these properties:

- The engine and host must share the trusted principal. A mismatch raises `ConfigurationError` before any provider, tool or admission work begins.
- A closed host raises `LocalHostClosedError` before provider acquisition.
- The run's absolute deadline is one monotonic instant, `monotonic_now + config.timeout_seconds`, taken in `run_with_host` *before* session association. A slow backend therefore cannot extend the run's total budget.
- Session lookup and creation are bounded by that deadline. An acquisition that overruns it raises `TimeoutError` before any transition is attempted and before any provider is dispatched; no run record is written.
- The run is associated with `config.session_id`. A missing session is created once under the host principal; an existing session must already belong to that principal, so a foreign session fails closed through the adapter's owner scope.
- Every state change is one CAS-guarded `TransitionRequest` committed through `host.storage.transition` before the engine adopts the new state. The request binds the principal, session, run, current and next state version, and the next durable event sequence.
- Every nonterminal transition must confirm within the same run deadline. If it does not, the run raises `RunSettlementUncertainError`: the adapter may still commit the issued request on its writer, so the engine neither adopts the new state nor issues another transition from an unconfirmed version.
- Terminal settlement (`COMPLETED`, `FAILED`, `CANCELLED`, `BUDGET_EXHAUSTED`, `DEADLINE_EXCEEDED`, `OUTCOME_UNKNOWN`) gets one documented settlement allowance beyond the deadline: `DEFAULT_TERMINAL_SETTLEMENT_ALLOWANCE_SECONDS` (5 seconds), configurable per engine through `terminal_settlement_allowance_seconds` (greater than 0 and at most 60). The allowance exists so a timeout or cooperative cancellation can still record an outcome on a busy writer. It is persistence time only — no provider, tool or approval work starts after the run deadline.
- The already-issued terminal commit is shielded, so a hard task cancellation cannot cancel it mid-flight; the caller waits at most the remaining allowance before its cancellation propagates. A terminal commit that still does not confirm inside the allowance raises `RunSettlementUncertainError` instead of reporting the run as complete.
- The durable event is `RunTransitionEvent`: a bounded activity label, the committed state and an optional bounded error code. It never contains prompt text, message content, tool arguments, observations, credentials or raw history.
- Durable events preserve runtime-defined error codes. Other values are recorded as `run_error`. The in-memory `AgentRunResult` keeps its existing error code.
- At the persistence deadline the runtime cancels its adapter wait so it cannot leave a task waiting indefinitely for a queue slot. A SQLite command already executing may still commit. Read the durable record before attempting recovery.
- The journal keeps its own durable sequence (`1, 2, 3, ...`), distinct from `ExecutionTraceEntry.sequence`. The diagnostic trace stays complete, includes non-state entries and is not a durable cursor.
- Reused ownership is rejected by existing CAS. A second run with the same `run_id` in the same session conflicts on the expected version (0) before its provider is called, and a `run_id` already bound to another session is rejected by the adapter's run/session binding.
- A persistence failure before, during or after a transition propagates as the adapter's typed `StorageError` subclass. The run aborts, no `AgentRunResult` is returned, and a failed terminal commit is never reported as success. The engine's existing `finally` still settles active and retained admission leases.

```python
result = await engine.run_with_host(host, config)
```

Recovery of an ambiguous in-flight commit (for example a hard task cancellation while a commit has been sent but not acknowledged) remains outside this boundary; the last confirmed commit is the durable evidence. A commit that outruns its bound surfaces as `RunSettlementUncertainError` and recovery must read the durable record rather than retry from the caller's stale version. Cooperative cancellation through `CancellationToken` settles `CANCELLED` durably inside the settlement allowance; a hard task cancellation no longer cancels an already-issued terminal commit, but the caller still observes the cancellation.

## Durable effect support

Effect support is an explicit, host-owned option on the same host composition:

```python
from pathlib import Path

from yantra.runtime.host import LocalHost, LocalHostEffectConfig
from yantra.storage.disk_reserve import DiskReservePolicy
from yantra.storage.sqlite import SQLiteReserveConfig

effects = LocalHostEffectConfig(
    authority=my_trusted_authority,          # EffectAuthoritySource
    reserve=SQLiteReserveConfig(             # measured same-volume reserve
        directory=Path("/var/lib/yantra/reserve"),
        policy=DiskReservePolicy(...),
    ),
)

async with await LocalHost.open(
    principal=principal,
    data_directory=Path("/var/lib/yantra"),
    effects=effects,
) as host:
    support = host.effects
    if (await support.capability()).durable_effect_journal:
        await support.journal.authorize_effect_attempt(request)
```

- `LocalHostEffectConfig` pairs one trusted `EffectAuthoritySource` with one `SQLiteReserveConfig`. Both members are live host objects with behaviour, not strings, numbers or mappings, so no agent, model or transport parameter can construct or parse the configuration. Selecting one member without the other is refused with `LocalHostConfigurationError`.
- `effects` is off by default. Without it the host exposes ordinary session/message/event/transition storage only, `capabilities.durable_effect_journal` is false, and `host.effects` raises `LocalHostEffectUnavailableError`. The adapter still composes its journal surface internally, but every journal operation fails closed with `EffectJournalUnavailableError` because no host authority was bound.
- Memory mode rejects the option; ephemeral state cannot provide a durable journal.
- With SQLite selected, startup binds the reserve and authority once, then requires `durable_effect_journal=True` before returning. An unverified reserve, a failed allocation, a foreign-volume reserve or a missing authority fails the whole open with `PersistenceCapabilityError` or the adapter's typed `SQLiteInitializationError`, after releasing the acquired writer.
- `host.capabilities` is the startup snapshot. Reserve pressure can release the reserve without failing ordinary storage, so new consequential work must consult `await host.effects.capability()`. That value is read from the writer-owned cached reserve snapshot and performs no filesystem probe.
- `host.effects` is not re-gated on the live capability. The already-configured journal stays reachable for settlement and pre-dispatch proof, which run on the reserved critical writer lane; only admission of new consequential work is withdrawn while the reserve is unverified.
- The exposed journal is owner/tenant-bound: every operation joins the committed run to its owning session and samples the bound authority inside the writer transaction. `journal.principal` is the host principal.
- Closing the host releases the writer and removes the owned reserve file exactly as before. After `close`, `host.effects` raises `LocalHostClosedError`. Cancellation during close is still re-raised only after the release completes.

Starting external dispatch, provider reconciliation, engine wiring and automatic approval replay remain outside this boundary: this option grants access to the reviewed journal contract, not to an executor.

## Runtime recovery entry

`LocalHost.compose_recovery(checkpoints=..., authority=..., lifecycle=..., evidence=..., current_evidence=..., reconciliation_authority=...)` binds one `LocalHostRecovery` to an open SQLite host exactly once. Every member is a live host capability: the verified protected checkpoint reader, the fresh authority/clock sampler, the optional host-owned current-evidence reader for approvals/references/settlements and the optional reconciliation verifier. `lifecycle` and `evidence` default to host-created adapters over the host's own SQLite storage: the scoped pooled `read_run_state` and the bounded pooled `read_recovery_evidence` (which runs `read_effect_recovery_evidence` in one read transaction). An explicit port may still be supplied for compatibility, but the host-created path reuses the adapter's reader pool, principal scope and digest verification, so recovery never opens an independent or raw read path. The host refuses composition when it is closed, in memory mode, opened without durable effect support, already composed, or when the checkpoint reader is bound to another storage instance or principal (`LocalHostRecoveryUnavailableError`).

`await host.propose_recovery(request)` then loads the committed lifecycle state, the exact scoped checkpoint and the durable journal snapshot, samples current authority and clock, reads current approvals, references and settlement evidence from the host-owned reader, then rechecks authority and clock before delegating to `propose_journal_recovery`. The request model carries only the checkpoint identity, the new run identifier and its explicit budget; it has no field for the snapshot, checkpoint row, retained metadata, original state, authority, clock, approvals, references or settlements, so a deserialized request cannot fabricate missing evidence or replay a stale grant. A current-evidence payload for another owner/tenant/run/task or another authority epoch is refused, as is any unreadable trusted input (`HostRecoveryEvidenceError` or `RecoveryPolicyDriftError`); an active, completed or drifted run is refused by the shared admission contract. If the host begins closing during an async read, admission refuses with `LocalHostClosedError`. The entry writes nothing, opens no provider connection and creates no run. Without an injected `current_evidence` reader the host binds an empty reader, so approval- or settlement-dependent recoveries hold rather than being fabricated.

## Shutdown

`close` is idempotent and safe to call concurrently. Repeated calls return after the first release, and a second call never opens or re-releases the adapter. A cancellation delivered during close is re-raised only after the underlying writer and reader pool are released, so ownership is never abandoned mid-shutdown. Once close begins, `host.closed` is true and `host.storage` raises `LocalHostClosedError`.

Memory mode has no external resource; its close path is a completed no-op.

## Limitations

- One host instance owns one adapter and one database file. A single process writer is assumed, matching the SQLite adapter's bounded writer model; other processes must use authenticated IPC rather than opening the same writer.
- There is no process-global host and no lazy singleton. Applications compose a host explicitly per principal and lifetime.
- The host-backed run persists state transitions and their sanitized events only. Recovery of an ambiguous commit, full message history, checkpoints/resume, engine wiring for durable effect authorization/settlement and the optional remote (Prisma/PostgreSQL) backend remain follow-up work. The explicit `effects` option exposes the reviewed journal through the host, but no engine or tool starts external dispatch from it.
- The recovery entry publishes its own lifecycle and journal-evidence reads through the local adapter (`read_run_state` and `read_recovery_evidence`), so composition no longer needs embedding-supplied adapters for them. It still needs a current-evidence reader for approvals, retained references and settlements; without one the host binds a fail-closed empty reader, so approval- or settlement-dependent recoveries hold.
- `LocalHost.open` forwards an explicit `artifact_root` and `artifact_clock` to the existing protected checkpoint opt-in; both default to `None` and either may be supplied only together. The host still does not create the root, so an embedding application must prepare the private directory before opening. A verified `LocalCheckpointStore` is then built over `host.storage.artifacts`.
- The host does not create directories, credentials or provider clients. Configuration and authentication remain the embedding application's responsibility.
- No CLI command selects a host mode yet.

## Related contracts

- [Persistence architecture](persistence-architecture.md) — modes, guarantees and transport.
- [Persistence transition contract](persistence-transition-contract.md) — atomic request, CAS, idempotency and checkpoints.
- [SQLite storage](sqlite-storage.md) — adapter lifecycle, pragmas and migrations.
- [SQLite effect authorization](sqlite-effect-authorization.md) and [SQLite effect redemption](sqlite-effect-redemption.md) — transaction A/B semantics and the reserved settlement lane.
- [Effect journal contract](effect-journal-contract.md) — logical effects, attempts, claims and receipts.
