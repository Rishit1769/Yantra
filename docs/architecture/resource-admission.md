# Resource Admission (P02)

**Status: Implemented and unit-tested in process; not yet wired into the execution engine.**
`yantra.runtime.admission` provides the atomic reservation ledger, bounded fair
queue, generation-bound execution lease and lease-split primitive required by
the approved specification (§4.5–4.7). Platform sampling, state persistence,
engine-driven retained-state handoff and per-service leases are explicitly out
of scope for this unit.

## Purpose

Every admission attempt acquires one complete resource vector or waits in a
bounded queue. Nested permits are never used, so a task cannot hold an
execution slot while waiting for another resource class, and a released vector
wakes only the waiters that can actually use it.

## Public interfaces

```python
from yantra.runtime.admission import AdmissionRequest, AdmissionScheduler, ResourceVector

scheduler = AdmissionScheduler(
    ResourceVector(execution=1, memory_bytes=512 * 1024**2),
    global_queue_limit=256,
    per_root_queue_limit=32,
)

request = AdmissionRequest(
    task_id=task_id,          # UUID, unique among queued and held tasks
    root_id=root_id,          # UUID of the root task
    owner_id=owner_id,        # host UUID that owns the root
    demand=ResourceVector(execution=1, memory_bytes=256 * 1024**2),
    deadline=asyncio.get_running_loop().time() + 30.0,  # absolute monotonic instant
)

async with await scheduler.acquire(request) as lease:
    ...  # run one bounded slice, then release
```

- `ResourceVector` is an immutable, validated vector over six integer
  dimensions: `execution`, `memory_bytes`, `cpu_millicores`, `disk_bytes`,
  `provider_requests`, `worker_slots`. Negative, fractional-free values outside
  the dimension set are rejected by Pydantic. Arithmetic helpers (`plus`,
  `minus`, `minus_clamped`, `fits_within`, `exceeds`, `is_zero`) never mutate.
- `AdmissionScheduler.acquire` returns an `AdmissionLease` or raises a typed
  error. It never blocks the event loop, never performs I/O and never invokes a
  user callback while holding its lock.
- An admission request reserves at least one resource. An empty vector is
  valid as capacity or an accounting snapshot.
- `AdmissionLease.release()` is idempotent by `(lease_id, generation)`; the
  lease is also an async context manager.
- `split(lease_id, generation, retained_task_id=..., retained=...)` atomically
  replaces one live lease with two generation-bound segments whose demands sum
  to the original: an active segment under the original task identity and a
  retained segment under `retained_task_id`. See "Lease split" below.
- `set_capacity` replaces effective capacity. Existing leases are never
  reclaimed, so a shrink only limits future grants.
- `expire_deadlines(now=None)` reaps queued requests whose monotonic deadline
  passed, resolves their `acquire` with `AdmissionDeadlineExceededError` and
  drains eligible waiters afterwards. The host adapter drives it from its
  bounded timer and on admission/completion events; there is no per-waiter
  timer here.
- `snapshot()` returns capacity, reserved and available vectors, queue depth,
  active lease count, queued task identifiers and grant/release/expiry
  counters. `limiting_dimension` on `DemandNotSatisfiableError` is the first
  canonical dimension that cannot ever fit.

## Atomicity and ordering

One `asyncio.Lock` guards the reservation ledger, queue membership, generation
counter and permit transitions. Granting a queued waiter removes it from the
queue, reserves the whole vector and resolves its future; the resulting task
wake-up is scheduled by the event loop after the lock is released.

`acquire` follows one deterministic order: duplicate check, permanent
feasibility check against capacity, deadline check, immediate grant when the
queue is empty, otherwise one bounded enqueue followed by a drain. Release and
expiry then re-drain until no further waiter fits.

## Fairness

Waiters are grouped by `(owner_id, root_id)`; within one group selection is
FIFO. A group whose head vector cannot fit today is skipped rather than
blocking the queue, so permanently oversized or memory-blocked work cannot
stall smaller work from the same or another root. After each grant the rotation
cursor advances past the served group, giving the next group the first
opportunity. Queue depth is bounded globally (default 256) and per root
(default 32); overflow raises `AdmissionQueueSaturatedError` with
`scope="global" | "root"` instead of growing without limit.

## Lease lifecycle

A lease carries a scheduler-wide monotonically increasing generation and is
authorized only for that generation. Releasing a lease twice returns `False`;
releasing a stale generation raises `StaleLeaseError` and leaves the active
reservation intact; releasing an unknown lease raises `InvalidLeaseError`. The
retired-lease record is bounded (`MAX_RETIRED_LEASES`), so idempotency is
guaranteed within that window.

Cancellation is handled on both sides of a grant:

- cancelled while queued: the waiter is removed under the lock and the queue is
  drained, leaving no reservation;
- cancelled after the grant but before the coroutine resumes: the handler
  detects `waiter.lease` and releases the reservation in the same settlement
  path, so a cancellation can never leak capacity.

## Lease split

`AdmissionScheduler.split` implements the retained-state accounting required by
§4.7 without a second ledger. A suspended parent must release its execution
slot while remaining accountable for retained working set, so one live lease is
converted into two:

```python
async with await scheduler.acquire(
    AdmissionRequest(..., demand=ResourceVector(execution=1, memory_bytes=512 * 1024**2))
) as lease:
    active, retained = await scheduler.split(
        lease.lease_id,
        lease.generation,
        retained_task_id=uuid4(),                      # new, distinct task identity
        retained=ResourceVector(memory_bytes=512 * 1024**2),  # nonzero strict subset
    )
    await active.release()   # frees the execution slot, keeps memory reserved
    ...
    await retained.release() # only now can memory-blocked work be admitted
```

Under the single scheduler lock the operation validates the exact lease identity
and generation, validates the retained vector, checks that `retained_task_id` is
not already queued or leased, then retires the original and publishes both
segments. Owner, root and `acquired_at` are copied from the original, so
fairness and deadline accounting see the same origin. The original task
identity stays on the active segment.

Because `active.demand + retained.demand == original.demand`, the reserved total
is unchanged and `_reserved` is deliberately not touched: no waiter is drained
during the split and no intermediate capacity is ever observable. Rejection
leaves the ledger untouched — a zero, equal or oversized retained vector raises
`ValueError`, a stale generation raises `StaleLeaseError`, an unknown or already
retired lease raises `InvalidLeaseError`, and a colliding task identity raises
`DuplicateAdmissionError`.

The original lease is retired, so a later `release()` on it returns `False`
rather than double-releasing. Both segments release independently and
idempotently, and each carries its own generation, so a stale handle cannot
release a live segment. The split is a scheduler primitive only: deciding when
to split and releasing the engine's execution slot remain engine work.

## Errors

| Error | Code | Raised when |
|---|---|---|
| `AdmissionError` | `admission_error` | Base class for admission failures |
| `DemandNotSatisfiableError` | `demand_not_satisfiable` | Demand exceeds capacity in a dimension |
| `AdmissionQueueSaturatedError` | `admission_queue_saturated` | Global or per-root queue bound reached |
| `DuplicateAdmissionError` | `duplicate_admission` | Task ID already queued or leased |
| `AdmissionDeadlineExceededError` | `admission_deadline_exceeded` | Deadline passed before admission |
| `InvalidLeaseError` | `invalid_lease` | Release of an unknown lease |
| `StaleLeaseError` | `stale_lease` | Release with a non-active generation |

## Security and diagnostics

The scheduler accepts only already-authenticated UUID owner, root and task
identifiers; it treats them as opaque correlation values, never as
authorization. Error messages contain identifiers and dimension names only,
never payloads or credentials. Capacity is supplied by the caller, so the host
adapter is responsible for subtracting OS headroom before admission.

## Known limitations

- Capacity is not sampled or persisted here; the caller must pass effective
  capacity (including headroom and emergency reserve) and refresh it.
- Retained memory is now expressible through `split`, but the engine does not
  yet call it: a suspended parent's handoff of execution slot to retained-state
  lease, model/tool/provider service leases and durable task state transitions
  remain separate later units.
- Expiry depends on the adapter calling `expire_deadlines`; there is no
  background timer inside the scheduler.
- No cross-process or distributed lease fencing; the generation counter is
  process-local.
- Only in-process unit tests exist; engine wiring, Windows/macOS concurrency
  runs and load/backpressure measurements are pending.
