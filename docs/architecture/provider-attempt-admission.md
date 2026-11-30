# Provider Attempt Admission and Circuit Breaking (P02)

**Status: Implemented and unit-tested in process; not yet wired into gateway dispatch.**
`yantra.providers.attempt_gate` implements the bounded attempt admission and
per-endpoint/account circuit breaker required by the approved specification
(§5.6). Gateway integration — which supplies one normalized outcome per attempt
and keeps a fresh invocation per retry — is a separate downstream unit.

## Purpose

Provider calls are admitted against two independent budgets before they reach
the transport:

- a **global** slot count shared by every run, provider and account;
- a **per-key** slot count for one provider endpoint policy and one account;
- a **bounded pending set** for callers that are willing to wait;
- a **circuit breaker** per key, so one failing endpoint/account cannot keep
  absorbing attempts while healthy accounts continue normally.

Attempts are counted separately from usage and billing. The gate never invents
tokens, cost or a provider result.

## Key model

```python
from yantra.providers.attempt_gate import ProviderEndpointKey

key = ProviderEndpointKey(
    provider_id="openai",        # provider catalog identifier
    endpoint_policy="api-v1",    # transport/endpoint policy identifier
    account_id="acct-alpha",     # opaque credential-store account identity
)
```

All three components are short validated tokens. `account_id` is an identifier
issued by the credential store, never a credential: raw keys, URLs, headers and
payloads cannot be represented in a key, an error or a snapshot.

## Public interfaces

```python
from yantra.providers.attempt_gate import (
    AttemptGateConfig,
    AttemptOutcome,
    ProviderAttemptGate,
)

gate = ProviderAttemptGate(
    AttemptGateConfig(
        global_capacity=32,
        per_key_capacity=8,
        max_pending_total=256,
        max_pending_per_key=32,
        max_known_keys=1024,
    ),
    clock=loop.time,  # injectable monotonic clock
)

permit = await gate.acquire(key, deadline=loop.time() + 30.0)
try:
    ...  # one bounded provider attempt
except ProviderTransientError:
    await permit.settle(AttemptOutcome.TRANSIENT_FAILURE)
else:
    await permit.settle(AttemptOutcome.SUCCESS)
```

- `acquire(key, *, deadline)` reserves a global and a key slot atomically, or
  waits in the bounded pending set. `deadline` is an absolute instant on the
  injected monotonic clock; `None` means wait without an admission deadline.
- `AttemptPermit.settle(outcome)` records exactly one normalized result and
  releases every counter. A second settlement raises
  `InvalidAttemptPermitError`, because duplicated evidence would corrupt the
  breaker.
- `AttemptPermit.release()` (also used by `async with gate.attempt(key)`) frees
  the permit without a result. It is idempotent and is the required path for
  cancellation, abandonment and teardown; no success or failure is invented.
- `expire_deadlines(now=None)` notifies expired waiters from the host timer,
  mirroring the runtime admission scheduler. A woken waiter re-checks its
  deadline before it can be granted, so an expired wait always fails with
  `AttemptDeadlineExceededError` and leaves no reservation.
- `snapshot()` returns an immutable `AttemptGateSnapshot` with global counters
  and one `AttemptCircuitSnapshot` per tracked key.
- `on_transition=` receives a redacted `CircuitTransition` after each breaker
  state change. Listeners run after the lock is released, so they may log but
  must not call back into the gate; a listener that raises is ignored so it
  cannot leak an already-reserved permit.

## Atomicity and ordering

One `asyncio.Condition` guards global capacity, per-key capacity, the pending
counts, the key table and every breaker. Nothing in the critical section awaits
I/O or runs a callback.

- A permit is granted only when both the global and the key slot are reserved in
  the same critical section.
- A waiter is never counted as an attempt. `pending` shrinking and `in_flight`
  growing happen in one step when the waiter is granted.
- Releasing a permit wakes all waiters; each re-evaluates its own capacity,
  deadline and breaker state under the lock, so no woken waiter can steal a slot
  that does not fit it.

## Circuit breaker

One breaker exists per key, independent of every other provider or account.

| State | Admission | Exit |
|---|---|---|
| `closed` | allowed while capacity exists | five transient failures inside 60 s → `open` |
| `open` | rejected with `AttemptCircuitOpenError` and a retry hint | cooldown elapsed → `half_open` |
| `half_open` | exactly one probe; further acquires rejected | probe success → `closed`; probe transient failure → `open` with a longer cooldown |

Defaults are the candidate values from §5.6: threshold 5, window 60 s, cooldown
30 s. A failed probe reopens with `min(cooldown * 2**(n-1), max_cooldown)`, so
the cooldown doubles per consecutive probe failure and is capped by
`max_cooldown_seconds` (default 300 s). A successful probe clears the failure
history and the escalation counter.

Outcomes are classified deliberately:

- `SUCCESS` — healthy; closes a half-open circuit.
- `TRANSIENT_FAILURE` — timeouts, transport failures, unavailability and 5xx
  style service failures; the only outcome that opens a circuit.
- `AUTH_FAILURE`, `CONFIG_FAILURE`, `THROTTLED`, `AMBIGUOUS_ACCEPTANCE` —
  neutral. They release the permit but never add breaker evidence, so an auth or
  configuration problem on one account cannot trip another account's circuit. A
  neutral half-open probe returns the breaker to `open` for one more bounded
  cooldown without escalating it; abandoning a probe frees the probe slot and
  leaves the breaker half-open.

On a throttled result, pass the provider-directed delay to
`permit.settle(AttemptOutcome.THROTTLED, retry_after_seconds=delay)`.
New and queued attempts for that exact key fail before dispatch with the
remaining delay. Concurrent throttle observations may extend the pause. Other
accounts keep their own state, and a throttle adds no transient failure evidence
to the circuit breaker.

## Errors

| Error | Condition |
|---|---|
| `AttemptQueueSaturatedError` | the global or per-key pending bound would be exceeded (`scope`, `limit`, `key`) |
| `AttemptCircuitOpenError` | the key's circuit is open or its single probe is already in flight |
| `AttemptDeadlineExceededError` | the absolute deadline passed before or during admission |
| `AttemptKeyLimitError` | the bounded key table is full and every key is busy |
| `AttemptThrottledError` | new attempts paused for this account until the recorded retry delay elapses |
| `InvalidAttemptPermitError` | a permit was settled twice or belongs to another gate |

Rejections never leave a reservation, a pending slot or a half-reserved counter.

## Bounds

- `global_capacity`, `per_key_capacity`, `max_pending_total` and
  `max_pending_per_key` bound concurrency and waiting.
- `max_known_keys` bounds the key table. It can evict closed, unused keys
  with no recent failures or active throttles. Open and half-open circuits retain their state.
- Failure history stores at most `transient_failure_threshold` timestamps, all
  inside the configured window. Snapshotting prunes expired entries.
- Every configuration value is finite and range-checked by
  `AttemptGateConfig`; `max_cooldown_seconds` must be at least
  `open_cooldown_seconds`.

## Security and diagnostics

Snapshots and transitions contain provider id, endpoint policy, opaque account
id, state, counters, timestamps and a reason. They contain no credential, URL,
header, request body or upstream response. `CircuitTransition.diagnostic()`
returns that same redacted payload for logging.

## Known limitations

- Not integrated into `yantra.providers.gateway` yet: dispatch does not call
  this gate, and no production code supplies normalized outcomes.
- Retry budgets, `Retry-After` handling and ambiguous-acceptance accounting stay
  in `yantra.providers.retries`; this unit only decides admission.
- The gate is in-process and not persisted; breaker memory is lost on restart
  and is per-process, not shared across host processes.
- An admitted wait with a deadline expires automatically. Hosts with an injected
  clock can also drive expiry using `expire_deadlines`.
- Waiters are woken as a group and re-check their own eligibility, so admission
  is bounded but not FIFO-fair across keys.
- Outcomes from attempts issued before a breaker transition settle their permits
  and diagnostics without overwriting the current breaker state.
- Usage, cost and duplicate-charge reservations are out of scope here; unknown
  usage remains unknown.
