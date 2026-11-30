# Provider Attempt Token/Cost Reservation Ledger (P02)

**Status: Implemented and unit-tested in process; not yet wired into gateway dispatch.**
`yantra.providers.attempt_budget` implements the global and per-account
token/cost reservation accounting required by the approved specification
(§5.6). Gateway integration — supplying estimates before dispatch and one
settlement per attempt — is a separate downstream unit.

## Purpose

A provider attempt can be billed even when its response never arrives. Before
dispatch the gateway therefore reserves a *known* finite token estimate and a
`Decimal` USD estimate against every applicable ceiling:

- a **global** token and/or USD ceiling shared by every run, provider and
  account;
- a **per-account** token and/or USD ceiling for one opaque
  `ProviderEndpointKey`;
- bounded global and per-account **in-flight** reservations.

Reserving is not spending. Only a settlement records consumption, and a
settlement only reports observed usage when the caller actually supplied it.
The ledger never invents a token count, a price or a provider result.

## Key model

Accounts reuse `yantra.providers.attempt_gate.ProviderEndpointKey`, the same
trusted opaque key as attempt admission:

```python
from yantra.providers.attempt_gate import ProviderEndpointKey

key = ProviderEndpointKey(
    provider_id="openai",        # provider catalog identifier
    endpoint_policy="api-v1",    # transport/endpoint policy identifier
    account_id="acct-alpha",     # opaque credential-store account identity
)
```

`account_id` is an identifier issued by the credential store, never a
credential. No URL, header, key or payload can be represented in a key, an
error or a snapshot.

## Public interfaces

```python
from decimal import Decimal

from yantra.providers.attempt_budget import (
    AttemptBudgetConfig,
    ProviderAttemptBudget,
    UnknownSettlementReason,
)

budget = ProviderAttemptBudget(
    AttemptBudgetConfig(
        max_in_flight_total=256,
        max_in_flight_per_account=16,
        global_token_limit=2_000_000,
        global_cost_limit_usd=Decimal("25.00"),
        account_token_limit=500_000,
        account_cost_limit_usd=Decimal("10.00"),
        strict_estimates=True,
    )
)

reservation = await budget.reserve(
    key,
    tokens=estimate.total_tokens,
    cost_usd=pricing.estimate_maximum(
        input_tokens=estimate.input_tokens,
        output_tokens=estimate.output_tokens,
    ),
)
try:
    response = await transport.send(request)
except ProviderTransientError:
    # The request may have been accepted; actual usage is unknown.
    await reservation.settle_unknown(UnknownSettlementReason.AMBIGUOUS_ACCEPTANCE)
else:
    await reservation.settle_observed(
        tokens=response.usage.total_tokens if response.usage else None,
        cost_usd=response.usage.provider_reported_cost_usd if response.usage else None,
    )
```

- `reserve(key, *, tokens=None, cost_usd=None)` validates a known estimate
  against every applicable ceiling and returns an immutable
  `AttemptBudgetReservation` with its own `reservation_id`. It is
  non-blocking: an unaffordable or unestimable reservation is rejected, never
  queued.
- `reservation.settle_observed(tokens=..., cost_usd=...)` records actual
  values exactly once. A `None` dimension stays unknown: its reserved estimate
  is retained as labelled conservative spend, and the settlement is counted in
  `unknown_settlements_total`.
- `reservation.settle_unknown(reason)` records that the actual usage/cost
  cannot be known (ambiguous acceptance, timeout after submission, cancellation
  in flight, usage not reported). Both reserved estimates are retained and
  nothing is reported as observed.
- `reservation.release_unspent()` is the proven pre-dispatch rejection path: it
  frees the reservation without spending. It is idempotent and returns `True`
  only for the first call.
- `budget.snapshot()` returns an immutable `AttemptBudgetSnapshot` with global
  balances, rejection counters and one `AttemptAccountBudgetSnapshot` per
  retained account. Token and cost totals identify observed usage and retained
  estimates separately at both levels. Ledger arithmetic uses its own decimal
  context. Monetary inputs support up to 256 integer and fractional digits.
- `reservation.settled` and `budget.is_settled(handle)` are advisory reads.

## Accounting semantics

| Event | Reserved | Spent | Unknown recorded |
|---|---|---|---|
| `reserve` with known estimate | added | unchanged | no |
| `reserve` with an unknown dimension under `strict_estimates=False` | not counted | unchanged | yes, in flight |
| `release_unspent` | released | unchanged | no |
| `settle_observed` with both actuals | released | actual values | no |
| `settle_observed` with one actual | released | actual + retained estimate | yes |
| `settle_unknown` after dispatch | released | both retained estimates | yes |

Ceilings apply to `spent + reserved + requested`. A settlement above the
estimate is still recorded; the negative `remaining_tokens` /
`remaining_cost_usd` is the evidence that denies later admission. Nothing is
clamped, rounded or forgotten.

## Unknown estimates

A configured ceiling makes its estimate mandatory while `strict_estimates=True`
(the default): `reserve` raises `AttemptBudgetUnestimableError` for that
dimension. This is the §5.6 rule that strict policy blocks requests whose cost
is not estimable.

`strict_estimates=False` is the explicit opt-out: such a reservation is
admitted, but it is not counted against either ceiling and is visible in
`unknown_estimates_in_flight`. The ledger reports that exposure instead of
pretending an unknown amount is zero cost.

If no ceiling is configured for a dimension, the estimate is optional in both
modes; a missing estimate is still labelled unknown and never treated as an
observed zero.

## Atomicity and ordering

One `asyncio.Lock` guards the account table, every balance and every counter.
Nothing in the critical section awaits I/O or runs a callback.

- Every check runs before the first mutation, so a rejected reservation leaves
  no partial balance, no in-flight slot and no account entry behind.
- The global and per-account reservations are taken in the same critical
  section; concurrent reservations cannot both pass a check that only one can
  afford.
- A settlement validates the handle before it mutates anything: duplicate,
  stale (released or settled) and foreign handles raise
  `InvalidAttemptReservationError` and are never double-counted.
- One account's settlement only touches that account's balance and the global
  aggregate; another account's reserved and spent values are unchanged.

## Bounds and eviction

- `max_in_flight_total` and `max_in_flight_per_account` bound outstanding
  reservations; exceeding either raises `AttemptBudgetSaturationError`.
- `max_known_accounts` bounds the account table. Only an idle account with no
  spend history is evicted. An account that has spent anything is retained, so
  a per-account ceiling cannot be reset by table churn; when every entry is
  retained, a new account is rejected instead.
- `configured_accounts` restricts admission to an explicit account set;
  `max_known_accounts` must be at least its size.
- Every configuration value is finite and range-checked by
  `AttemptBudgetConfig`; money is `Decimal` only, so binary floats are rejected
  rather than silently rounded.

## Errors

| Error | Condition |
|---|---|
| `AttemptBudgetExceededError` | a known estimate would push `reserved + spent` past a ceiling (`scope`, `dimension`, `limit`, `consumed`) |
| `AttemptBudgetUnestimableError` | a strict applicable ceiling has no estimate for its dimension |
| `AttemptBudgetSaturationError` | the global/per-account in-flight bound or the account table is full |
| `AttemptBudgetUnconfiguredAccountError` | the key is outside `configured_accounts` |
| `InvalidAttemptReservationError` | a handle was settled twice, after release, or against another ledger |

All derive from `ExecutionBudgetError` and carry no credential material.

## Security and diagnostics

Snapshots contain provider id, endpoint policy, opaque account id, token and
`Decimal` USD balances, counters and rejection totals. They contain no
credential, URL, header, request body or upstream response. Errors expose the
same non-secret key and accounting values.

## Known limitations

- Process-local and not persisted: reservations and spend evidence are lost on
  restart and are not shared across host processes.
- No automatic reset, rollover or period boundary; a caller that needs a new
  budget period constructs a new ledger.
- No external billing reconciliation or provider quota call is made here, and
  no provider billing guarantee is implied after a timeout.
- Pricing and token estimation are the gateway's responsibility; the ledger
  only compares the estimates it is given.
- Not integrated into `yantra.providers.gateway` yet: dispatch does not
  reserve or settle, and no production code supplies estimates.
- Account-table eviction is conservative: retained spend history can fill the
  table and cause saturation instead of silently resetting a per-account
  ceiling.
