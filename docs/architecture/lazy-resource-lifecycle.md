# Lazy Resource Lifecycle

**Status: Implemented (primitive only).** `src/yantra/runtime/resources.py` provides the keyed
single-flight factory and lease primitive required by the master specification (chapter 2.4 and
2.6). It is not yet wired into provider transports, the agent engine or the scheduler; those
owners adopt it in later work. Tests: `tests/unit/test_v1_lazy_resources.py`.

## Purpose

Optional components (browser workers, MCP sessions, connectors, embedding providers, vector
retrieval, evaluation workers, telemetry exporters, remote sockets) must activate after capability
check and task admission, not at startup. The pool owns that lazy boundary:

- one initialization per owner/configuration key,
- reference-counted leases instead of eager sharing,
- idle-only eviction and bounded shutdown.

The pool imports only the standard library. It never imports an optional component, adapter,
browser, provider or platform module; the host injects the factory.

## Key

`ResourceKey` is an immutable, hashable value with four required non-empty strings:

| Field | Meaning |
|---|---|
| `account_ref` | Opaque credential/account reference; never a raw secret |
| `trust_domain` | Trust boundary the resource is created in |
| `transport` | Transport or adapter kind (e.g. `stdio`, `https`) |
| `config_version` | Version of the effective configuration |

Any difference produces a distinct entry, so an account switch or configuration bump cannot reuse
a resource created for another owner.

## API

```python
pool: ResourcePool[Client] = ResourcePool(
    factory=create_client,          # Callable[[ResourceKey], Awaitable[Client]]
    close=close_client,             # Callable[[Client], Awaitable[None]]
    capacity=admission.scope,       # Callable[[], AbstractAsyncContextManager[None]]
    max_entries=16,
    initialization_timeout=30.0,
    close_timeout=10.0,
    retry_cooldown=5.0,
    idle_timeout=300.0,             # None disables idle eviction
    clock=time.monotonic,           # injectable for deterministic tests
)

lease = await pool.acquire(key)     # ResourceLease[Client]
lease.value                         # typed Client
lease.generation                    # creation generation of this instance
await lease.release()               # idempotent

await pool.evict_idle()             # bounded sweep; call from the host scheduler
report = await pool.shutdown(drain_timeout=5.0, settle_timeout=1.0)
```

`acquire` also works as `async with await pool.acquire(key) as lease:`. `shutdown` is idempotent
and returns the first `ShutdownReport`; concurrent callers share one shutdown task and report.

All durations must be finite. `initialization_timeout`, `close_timeout` must be positive;
`retry_cooldown`, `idle_timeout` and the `shutdown(drain_timeout, settle_timeout)` arguments must
be non-negative. `None` disables idle eviction only.

## Lifecycle guarantees

- **Single flight.** Concurrent acquisitions of the same key await one shared future and one
  factory call. Acquisition of different keys proceeds independently.
- **Cancellation isolation.** Waiting callers await a shielded future; cancelling one waiter
  releases only that caller and never cancels the shared initialization or a peer's lease.
- **Capacity before creation.** The factory enters the injected initialization-capacity context
  manager *before* creating the resource and leaves it as soon as creation settles (success,
  failure, timeout or cancellation), so initialization consumes the same admission budget as the
  work that requested it. No pool lock is held across factory or close awaits. The
  `initialization_timeout` deadline covers both the capacity wait and the factory call.
- **Independently bounded waiters.** Each waiter bounds its own wait by
  `initialization_timeout`, so a trusted initializer that swallows cancellation cannot suspend
  callers. A timed-out waiter marks that generation `FAILED`, cancels the initializer at most
  once, and keeps the entry reserved until the initializer actually settles. A late resource is
  closed exactly once before the key can be initialized again; new acquisitions during the
  reservation wait on the settling task rather than starting a second factory.
- **Bounded failure.** A failed or timed-out initialization raises
  `ResourceInitializationError` to every waiter, releases capacity, and marks the entry `FAILED`
  with `retry_at = now + retry_cooldown`. An acquisition before that deadline raises immediately
  with `retry_after`; after it, exactly one new attempt may run. There is no inline retry loop.
- **Leases.** `release` is idempotent and cancellation-safe: the refcount decrement runs in a
  shielded task, so cancelling the caller still lowers it exactly once. Refcounts are per entry;
  releasing a stale lease (one from an evicted generation) cannot close the replacement instance.
- **Idle eviction.** `evict_idle` closes only `READY` entries whose lease count and waiter count
  are zero and whose idle deadline has passed. The generation is captured under the pool lock and
  re-checked before closing; eviction only removes that entry and never affects other keys.
- **Shutdown.** Admission closes immediately (`ResourceClosedError`), pending initialization is
  cancelled and its waiters receive `ResourceShutdownError`, leases are drained for at most
  `drain_timeout`, then unleased resources are closed with `close_timeout` per resource. Entries
  still leased, and initializers that resist cancellation, are reported as unresolved; a late
  resource produced by such an initializer is closed as soon as it settles rather than cached.
  Close results are reported in `ShutdownReport.closed` / `cleanup_failures`; children are closed
  by the host in dependency order using the same mechanism. Concurrent callers share one
  operation and the same report, and cancelling one caller does not abort cleanup for the others.
- **Bounded close.** A closer runs in its own task, so a close that ignores cancellation still
  returns `False` to the report by `close_timeout`. The task remains referenced and is never
  cancelled by the deadline, so cleanup continues in the background without leaking or being
  retried twice.
  The closing key uses one pool slot until the callback settles.

`ShutdownReport` fields: `closed`, `unresolved`, `cancelled_initializations`,
`cleanup_failures`.

## Errors

| Error | Raised when |
|---|---|
| `ResourceClosedError` | `acquire` after shutdown began |
| `ResourceCapacityError` | bounded entry count (`max_entries`) is full |
| `ResourceInitializationError` | factory failure, timeout, cooldown, abandoned/settling generation, or entry replaced mid-wait |
| `ResourceShutdownError` | initialization was cancelled by shutdown |

Messages carry the failure type name only; they never include credential material, payloads or
paths.

## Known limitations

- Eviction is explicit (`evict_idle`); hosts must call it from their scheduler. There is no
  background sweeper.
- The pool is process-local and does not coordinate across processes or replicas.
- Cached bytes, sockets, subprocesses and threads are bounded by the host's `max_entries` and
  capacity gate, not measured by the pool.
- Generation is a pool-wide counter, not a per-key one, so it is monotonic but not contiguous.
- An initializer or closer that ignores cancellation cannot be forcibly stopped. The pool bounds
  its own reporting: the entry stays reserved until a resistant initializer settles, and a
  resistant closer keeps a referenced background task after the deadline. Both are reported as
  unresolved / failed rather than silently dropped.
- Integration with provider transports (`src/yantra/providers/http.py`) and the agent engine is
  outstanding.
