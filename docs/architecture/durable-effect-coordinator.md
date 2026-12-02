# Durable effect coordinator (host-only A/B/C seam)

Status: implemented and unit-tested against local controlled fixtures. Runtime
integration, live provider dispatch, recovery and reconciliation remain pending.

`yantra.runtime.durable_effects` joins the reviewed journal transactions for one
exact, host-approved effect (`dream_build.md` 1199–1215, 2490–2509 and
2710–2776). It is a host/boundary seam: not a model tool, not a CLI command and
not a transport endpoint. It never calls a network itself and has no provider or
credential configuration. See [SQLite effect authorization](sqlite-effect-authorization.md),
[redemption](sqlite-effect-redemption.md) and [settlement](sqlite-effect-settlement.md)
for the individual commits.

## Why this exists

The three commits were implemented and tested separately, and the SQLite writer
adapter already routes them through the single writer with a measured reserve.
Nothing yet proved that a *real* host could run them in order for one approved
effect without invoking an external executor before A and B committed, without
dispatching on a replayed claim, and without reporting success before C
confirmed. This unit closes that gap with one small coordinator and a controlled
executor.

## Public surface

```python
coordinator = DurableEffectCoordinator(
    journal,                      # SQLiteEffectJournal (structural protocol)
    executor,                     # trusted SealedEffectExecutor (natively async)
    settlement_allowance_seconds=5.0,
    cancellation=lambda: token.is_cancelled,
    monotone=None,                # loop.time by default
    utcnow=None,                  # datetime.now(UTC) by default
)

result = await coordinator.execute(
    authorize_request,            # exact proposal/decision/approval/lease/effect
    invocation_id=...,            # host-generated attempt identity
    claim_id=...,
    deadline=loop.time() + 30.0,  # absolute monotone deadline
    original_retry_grant=grant,   # optional host-verified original retry budget
)
```

`result.status` is one of:

| Status | Meaning |
|---|---|
| `SETTLED` | Transaction C committed a known receipt; read `result.settlement.receipt`. |
| `NOT_DISPATCHED` | No external request could have left the host. A `PRE_DISPATCH_FAILED` proof is present when it committed (`result.pre_dispatch`). |
| `UNKNOWN` | A request may have left the host and no known receipt is confirmed. `result.uncertainty_reason` is always set; `result.uncertainty_recorded` is true only when C committed the `unknown` settlement. |

`result` never implies a retry. Nothing in this module re-authorizes, re-redeems
or re-dispatches.

## Flow and commit order

1. **Pre-authorization guards.** Cooperative cancellation and the monotone
   deadline are checked before anything is written. A cancelled or expired call
   raises `DurableEffectCancelled` / `DurableEffectDeadlineExceeded` and touches
   neither the journal nor the executor.
2. **Transaction A.** `authorize_effect_attempt` runs on the writer (measured
   reserve lane), forwarding `original_retry_grant` when the host supplied one.
   The committed claim is re-validated against the approved binding, effect,
   invocation, attempt and proposal digest; a mismatch raises
   `DurableEffectIntegrityError` with nothing dispatched.
3. **Cancellation after A, before B.** The attempt is still `CLAIMED` with no
   outbound intent, so the only provable non-dispatch boundary is recorded with
   `record_pre_dispatch_failure` on the reserved lane and the result is
   `NOT_DISPATCHED`. If the proof cannot commit, the result is still
   `NOT_DISPATCHED` with `pre_dispatch = None`; the claim stays `CLAIMED` for
   recovery.
4. **Transaction B.** `redeem_effect_claim` rebuilds the exact persisted claim
   and commits outbound intent. The returned intent must repeat the claim
   digest, effect, invocation, attempt, approved target and exact tool name;
   otherwise the coordinator refuses before dispatch.
5. **Dispatch guard.** After B, cancellation, the deadline, or an executor
   exception can no longer prove absence of an external request, so the
   coordinator records a minimal `DISPATCH_UNCERTAIN` / `unknown` settlement on
   the reserved lane (or returns the typed unknown if that commit fails).
6. **Sealed executor.** `SealedEffectExecutor.execute(SealedDispatch, deadline=...)`
   is a natively asynchronous host component invoked **outside every SQL
   transaction**, only after A and B confirmed, and only while the deadline and
   cancellation signal still permit it. `SealedDispatch` repeats the redeemed
   claim digest, effect version, intent digest, approved target, exact
   operation, proposal digest, argument digest and idempotency reference. Its
   await is bounded by the same absolute monotone `deadline`; a late task is
   cancelled and drained (or observed and detached after a short drain bound),
   and a caller cancellation cancels the executor task before propagating.
7. **Transaction C.** The executor receipt is turned into a `SettlementReceipt`
   and committed by `settle_effect_attempt` (reserved lane) with
   `expected_attempt_state = REDEEMED` and the B-committed effect version. Only
   a committed C produces `SETTLED`.

## Deadline and settlement allowance

`deadline` is an absolute monotone value (`loop.time()` based), supplied once per
call, finite, and forwarded unchanged to the trusted executor. Authorization,
redemption, dispatch admission and the executor await must all start inside it,
and a journal command or executor that does not confirm inside it is abandoned
with `DurableEffectDeadlineExceeded` / a conservative `UNKNOWN` — a non-cooperative
task is cancelled and drained rather than allowed to hold the run past the
deadline. A coroutine is only created once its bound is known to be live, so an
already-expired call never leaks an unawaited coroutine; a non-finite deadline
fails closed before any write. Terminal settlement (and the pre-dispatch proof)
may use one finite grace of `settlement_allowance_seconds` beyond the deadline,
because a timeout or cancellation must still record its outcome; the default is
5 seconds and the maximum is 60. The grace is a persistence allowance, never
extra dispatch time.

## Conservative readings

- `utcnow` must be the same host clock that the journal's authority source
  reports. B and C compare caller timestamps with the trusted clock, so a
  mismatched coordinator clock fails closed rather than back-dating evidence.
- A cancellation observed *after* B without any executor call is still reported
  as `UNKNOWN`: outbound intent is already committed and the journal cannot
  prove the request never left. This follows the spec's "reconcile
  conservatively" rule rather than the coordinator's private knowledge.
- An executor receipt claiming `PRE_DISPATCH_FAILED` after B is refused and
  downgraded to `UNKNOWN`; only the dedicated before-B proof may claim
  non-dispatch. A malformed or wrong-typed return value is likewise never
  attributed as a result.
- A valid executor `UNKNOWN` receipt is recorded as unknown evidence and reported
  as `UNKNOWN`; it is never converted into `SETTLED`.
- A failed C after a real dispatch returns `UNKNOWN` with
  `RECEIPT_NOT_RECORDED` and `uncertainty_recorded = False`; it never raises a
  success and never retries.
- The executor is natively asynchronous and is awaited, outside any transaction,
  under the same absolute deadline. The coordinator cancels and drains (or
  observes) a late task rather than awaiting arbitrary callables without a
  bound, and it re-raises a caller cancellation only after the conservative
  unknown is recorded.

## Verified by tests

`tests/unit/test_v1_durable_effect_coordinator.py` covers:

- full A/B/C through the real single-writer SQLite fixture with a real
  provisioned approval and lease, including an independent read connection
  inside the executor that proves A and B are committed before dispatch;
- commit order (`authorize`, `redeem`, execute, `settle`) and the exact sealed
  dispatch fields;
- duplicate claim: a second execution with the same invocation/claim conflicts
  before any second dispatch;
- fail-before-A and fail-before-B: the executor is never invoked and no
  settlement is attempted;
- committed-claim and committed-intent mismatches (foreign proposal digest,
  foreign target) refused before dispatch;
- cancellation before A, after A (pre-dispatch proof) and after B (typed
  unknown), plus an uncommitted proof and an uncommitted unknown;
- executor failure/timeout after B, an executor claiming pre-dispatch failure,
  and a settlement failure: all return typed unknown, never success;
- a hanging async executor bounded by the deadline (cancelled, one dispatch),
  and a real caller cancellation during dispatch that records the unknown and
  then propagates `CancelledError`;
- wrong invocation and claim identifiers in transaction A refused before
  dispatch;
- a malformed executor return and a valid executor `UNKNOWN` receipt both
  reported as typed `UNKNOWN`, never `SETTLED`;
- an expired deadline after redemption that never builds the executor coroutine,
  so no unawaited-coroutine warning is emitted;
- the original retry grant is forwarded through the real writer and persisted;
- settlement allowance validation (finite and bounded).

## Deliberately out of scope

- Normal runtime engine integration (`engine.py` is untouched), broad runtime
  dispatch, and any executor that speaks to a real provider or network.
- Provider reconciliation, recovery runs, restore fencing, retry authorization
  beyond forwarding the host-verified original grant, and batch continuation.
- Choosing `invocation_id`/`claim_id`, the deadline, the cancellation token or
  the trusted clock; the host owns all of them.
- Windows verification. Tests run on macOS with local temporary databases.
