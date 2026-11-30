"""Focused tests for the bounded provider attempt token/cost reservation ledger.

Every test is deterministic: reservations race only through ``asyncio.gather``
on one event loop, money is compared as ``Decimal`` and no test sleeps.
"""

from __future__ import annotations

import asyncio
import dataclasses
from decimal import Decimal, localcontext

import pytest
from pydantic import ValidationError

from yantra.providers.attempt_budget import (
    AttemptBudgetConfig,
    AttemptBudgetExceededError,
    AttemptBudgetSaturationError,
    AttemptBudgetUnconfiguredAccountError,
    AttemptBudgetUnestimableError,
    InvalidAttemptReservationError,
    ProviderAttemptBudget,
    UnknownSettlementReason,
)
from yantra.providers.attempt_gate import ProviderEndpointKey

KEY_A = ProviderEndpointKey("openai", "api-v1", "acct-alpha")
KEY_B = ProviderEndpointKey("openai", "api-v1", "acct-beta")
KEY_C = ProviderEndpointKey("openai", "api-v1", "acct-gamma")


def _budget(**overrides: object) -> ProviderAttemptBudget:
    settings: dict[str, object] = {
        "max_in_flight_total": 64,
        "max_in_flight_per_account": 16,
    }
    settings.update(overrides)
    return ProviderAttemptBudget(AttemptBudgetConfig(**settings))  # type: ignore[arg-type]


async def _accounts(budget: ProviderAttemptBudget) -> dict[str, object]:
    snapshot = await budget.snapshot()
    return {account.account_id: account for account in snapshot.accounts}


async def test_concurrent_reservations_never_oversubscribe_the_global_token_ceiling() -> None:
    budget = _budget(global_token_limit=1_000)
    keys = [ProviderEndpointKey("openai", "api-v1", f"acct-{index:02d}") for index in range(16)]

    results = await asyncio.gather(
        *(budget.reserve(key, tokens=400) for key in keys),
        return_exceptions=True,
    )

    granted = [result for result in results if not isinstance(result, BaseException)]
    denied = [result for result in results if isinstance(result, AttemptBudgetExceededError)]
    assert len(granted) == 2
    assert len(denied) == 14
    snapshot = await budget.snapshot()
    assert snapshot.reserved_tokens == 800
    assert snapshot.reserved_tokens <= snapshot.global_token_limit  # type: ignore[operator]
    assert snapshot.in_flight == 2


async def test_per_account_cost_ceiling_is_atomic_and_another_account_is_untouched() -> None:
    budget = _budget(account_cost_limit_usd=Decimal("1.00"))

    racing = await asyncio.gather(
        *(budget.reserve(KEY_A, cost_usd=Decimal("0.40")) for _ in range(10)),
        return_exceptions=True,
    )
    granted = [result for result in racing if not isinstance(result, BaseException)]
    assert len(granted) == 2

    await budget.reserve(KEY_B, cost_usd=Decimal("0.40"))

    accounts = await _accounts(budget)
    assert accounts["acct-alpha"].reserved_cost_usd == Decimal("0.80")  # type: ignore[attr-defined]
    assert accounts["acct-beta"].reserved_cost_usd == Decimal("0.40")  # type: ignore[attr-defined]


async def test_rejected_reservation_leaves_no_partial_mutation() -> None:
    budget = _budget(global_token_limit=100, account_cost_limit_usd=Decimal("1.00"))
    await budget.reserve(KEY_A, tokens=80, cost_usd=Decimal("0.50"))

    with pytest.raises(AttemptBudgetExceededError) as excinfo:
        await budget.reserve(KEY_A, tokens=40, cost_usd=Decimal("0.10"))

    assert excinfo.value.scope == "global"
    assert excinfo.value.dimension == "tokens"
    snapshot = await budget.snapshot()
    accounts = await _accounts(budget)
    assert snapshot.in_flight == 1
    assert snapshot.reserved_tokens == 80
    assert snapshot.reserved_cost_usd == Decimal("0.50")
    assert snapshot.spent_tokens == 0
    assert accounts["acct-alpha"].in_flight == 1  # type: ignore[attr-defined]
    assert snapshot.admission_rejections_total == 1


async def test_pre_dispatch_release_spends_nothing_and_is_idempotent() -> None:
    budget = _budget(global_token_limit=1_000)
    reservation = await budget.reserve(KEY_A, tokens=400, cost_usd=Decimal("0.40"))

    assert await reservation.release_unspent() is True
    assert await reservation.release_unspent() is False

    snapshot = await budget.snapshot()
    assert snapshot.in_flight == 0
    assert snapshot.reserved_tokens == 0
    assert snapshot.reserved_cost_usd == Decimal("0")
    assert snapshot.spent_tokens == 0
    assert snapshot.spent_cost_usd == Decimal("0")
    assert snapshot.released_pre_dispatch_total == 1
    assert snapshot.unknown_settlements_total == 0


async def test_observed_settlement_records_exact_actuals_once() -> None:
    budget = _budget(global_token_limit=10_000)
    reservation = await budget.reserve(KEY_A, tokens=100, cost_usd=Decimal("0.10"))

    settlement = await reservation.settle_observed(tokens=250, cost_usd=Decimal("0.25"))

    assert settlement.tokens_observed is True
    assert settlement.cost_observed is True
    assert settlement.tokens_spent == 250
    assert settlement.cost_usd_spent == Decimal("0.25")
    assert settlement.retained_estimate is False
    snapshot = await budget.snapshot()
    assert snapshot.spent_tokens == 250
    assert snapshot.spent_cost_usd == Decimal("0.25")
    assert snapshot.reserved_tokens == 0
    assert snapshot.in_flight == 0
    assert snapshot.unknown_settlements_total == 0
    assert snapshot.settlements_total == 1


async def test_unknown_cost_retains_estimate_without_claiming_observation() -> None:
    budget = _budget(global_token_limit=10_000, global_cost_limit_usd=Decimal("100"))
    reservation = await budget.reserve(KEY_A, tokens=100, cost_usd=Decimal("0.10"))

    settlement = await reservation.settle_observed(tokens=250, cost_usd=None)

    assert settlement.tokens_observed is True
    assert settlement.cost_observed is False
    assert settlement.tokens_spent == 250
    assert settlement.cost_usd_spent == Decimal("0.10")
    assert settlement.retained_estimate is True
    snapshot = await budget.snapshot()
    assert snapshot.spent_cost_usd == Decimal("0.10")
    for balance in (snapshot, snapshot.accounts[0]):
        assert balance.observed_tokens == 250
        assert balance.observed_cost_usd == 0
        assert balance.retained_tokens == 0
        assert balance.retained_cost_usd == Decimal("0.10")
    assert snapshot.unknown_settlements_total == 1
    assert snapshot.estimate_retained_total == 1


async def test_ambiguous_acceptance_retains_the_full_conservative_estimate() -> None:
    budget = _budget(global_token_limit=1_000, global_cost_limit_usd=Decimal("10"))
    reservation = await budget.reserve(KEY_A, tokens=400, cost_usd=Decimal("0.40"))

    settlement = await reservation.settle_unknown(UnknownSettlementReason.AMBIGUOUS_ACCEPTANCE)

    assert settlement.tokens_observed is False
    assert settlement.cost_observed is False
    assert settlement.tokens_spent == 400
    assert settlement.cost_usd_spent == Decimal("0.40")
    assert settlement.retained_estimate is True
    assert settlement.reason is UnknownSettlementReason.AMBIGUOUS_ACCEPTANCE
    snapshot = await budget.snapshot()
    assert snapshot.spent_tokens == 400
    assert snapshot.unknown_settlements_total == 1


async def test_actual_over_estimate_becomes_evidence_that_denies_future_admission() -> None:
    budget = _budget(global_token_limit=1_000, global_cost_limit_usd=Decimal("10"))
    reservation = await budget.reserve(KEY_A, tokens=400, cost_usd=Decimal("1"))
    await reservation.settle_observed(tokens=900, cost_usd=Decimal("9"))

    with pytest.raises(AttemptBudgetExceededError) as excinfo:
        await budget.reserve(KEY_B, tokens=200, cost_usd=Decimal("1"))

    assert excinfo.value.scope == "global"
    assert excinfo.value.dimension == "tokens"
    allowed = await budget.reserve(KEY_B, tokens=100, cost_usd=Decimal("1"))
    assert allowed.reserved_tokens == 100


async def test_overrun_evidence_is_visible_as_negative_remaining() -> None:
    budget = _budget(global_token_limit=1_000)
    reservation = await budget.reserve(KEY_A, tokens=100)
    await reservation.settle_observed(tokens=1_200, cost_usd=None)

    snapshot = await budget.snapshot()
    assert snapshot.spent_tokens == 1_200
    assert snapshot.remaining_tokens == -200
    with pytest.raises(AttemptBudgetExceededError):
        await budget.reserve(KEY_A, tokens=1)


async def test_duplicate_foreign_and_stale_handles_are_rejected_without_spending() -> None:
    first = _budget(global_token_limit=1_000)
    second = _budget(global_token_limit=1_000)
    reservation = await first.reserve(KEY_A, tokens=100)

    foreign = dataclasses.replace(reservation, _ledger=second)
    with pytest.raises(InvalidAttemptReservationError):
        await foreign.settle_observed(tokens=1, cost_usd=None)

    await reservation.settle_observed(tokens=50, cost_usd=None)
    with pytest.raises(InvalidAttemptReservationError):
        await reservation.settle_observed(tokens=60, cost_usd=None)
    with pytest.raises(InvalidAttemptReservationError):
        await reservation.settle_unknown(UnknownSettlementReason.TIMEOUT_AFTER_SUBMISSION)

    snapshot = await first.snapshot()
    assert snapshot.spent_tokens == 50
    assert snapshot.in_flight == 0
    other = await second.snapshot()
    assert other.in_flight == 0
    assert other.spent_tokens == 0

    released = await first.reserve(KEY_A, tokens=10)
    assert await released.release_unspent() is True
    with pytest.raises(InvalidAttemptReservationError):
        await released.settle_observed(tokens=1, cost_usd=None)


async def test_unknown_estimate_under_a_strict_limit_is_rejected_before_reservation() -> None:
    budget = _budget(global_token_limit=1_000)

    with pytest.raises(AttemptBudgetUnestimableError) as excinfo:
        await budget.reserve(KEY_A, cost_usd=Decimal("0.10"))

    assert excinfo.value.dimension == "tokens"
    snapshot = await budget.snapshot()
    assert snapshot.in_flight == 0
    assert snapshot.reserved_tokens == 0
    assert snapshot.reserved_cost_usd == Decimal("0")
    assert snapshot.unestimable_rejections_total == 1

    cost_budget = _budget(global_cost_limit_usd=Decimal("1.00"))
    with pytest.raises(AttemptBudgetUnestimableError) as cost_info:
        await cost_budget.reserve(KEY_A, tokens=100)
    assert cost_info.value.dimension == "cost"


async def test_unknown_estimate_is_admitted_when_no_limit_applies_and_is_labelled_unknown() -> None:
    budget = _budget()
    reservation = await budget.reserve(KEY_A)

    assert reservation.reserved_tokens is None
    assert reservation.reserved_cost_usd is None
    assert reservation.estimate_is_unknown is True
    snapshot = await budget.snapshot()
    assert snapshot.unknown_estimates_in_flight == 1

    settlement = await reservation.settle_unknown(UnknownSettlementReason.USAGE_NOT_REPORTED)
    assert settlement.tokens_spent == 0
    assert settlement.cost_usd_spent == Decimal("0")
    assert settlement.retained_estimate is False
    snapshot = await budget.snapshot()
    assert snapshot.unknown_settlements_total == 1
    assert snapshot.estimate_retained_total == 0


async def test_non_strict_mode_admits_unknown_estimates_without_counting_them() -> None:
    budget = _budget(global_token_limit=1_000, strict_estimates=False)
    reservation = await budget.reserve(KEY_A)

    assert reservation.reserved_tokens is None
    snapshot = await budget.snapshot()
    assert snapshot.reserved_tokens == 0
    assert snapshot.unknown_estimates_in_flight == 1

    with pytest.raises(AttemptBudgetExceededError):
        await budget.reserve(KEY_B, tokens=1_001)


async def test_in_flight_and_account_tables_are_bounded() -> None:
    budget = _budget(
        max_in_flight_total=2,
        max_in_flight_per_account=1,
        max_known_accounts=4,
        global_token_limit=10_000,
    )
    await budget.reserve(KEY_A, tokens=10)

    with pytest.raises(AttemptBudgetSaturationError) as account_scope:
        await budget.reserve(KEY_A, tokens=10)
    assert account_scope.value.scope == "account"

    await budget.reserve(KEY_B, tokens=10)
    with pytest.raises(AttemptBudgetSaturationError) as global_scope:
        await budget.reserve(KEY_C, tokens=10)
    assert global_scope.value.scope == "global"


async def test_account_table_recycles_only_idle_accounts_without_spend_history() -> None:
    budget = _budget(max_known_accounts=2, global_token_limit=10_000)
    released = await budget.reserve(KEY_A, tokens=10)
    await released.release_unspent()
    await budget.reserve(KEY_B, tokens=10)

    await budget.reserve(KEY_C, tokens=10)

    accounts = await _accounts(budget)
    assert set(accounts) == {"acct-beta", "acct-gamma"}

    settled = await budget.reserve(KEY_B, tokens=10)
    await settled.settle_observed(tokens=10, cost_usd=None)
    with pytest.raises(AttemptBudgetSaturationError) as excinfo:
        await budget.reserve(ProviderEndpointKey("openai", "api-v1", "acct-delta"), tokens=10)
    assert excinfo.value.scope == "accounts"


async def test_configured_account_set_rejects_unknown_accounts() -> None:
    budget = _budget(configured_accounts=(KEY_A,))

    with pytest.raises(AttemptBudgetUnconfiguredAccountError):
        await budget.reserve(KEY_B, tokens=10)

    assert (await budget.snapshot()).unconfigured_account_rejections_total == 1


async def test_settlement_of_one_account_never_changes_another_balance() -> None:
    budget = _budget(account_token_limit=1_000)
    alpha = await budget.reserve(KEY_A, tokens=300)
    beta = await budget.reserve(KEY_B, tokens=200)

    await alpha.settle_observed(tokens=900, cost_usd=None)

    accounts = await _accounts(budget)
    assert accounts["acct-alpha"].spent_tokens == 900  # type: ignore[attr-defined]
    assert accounts["acct-beta"].spent_tokens == 0  # type: ignore[attr-defined]
    assert accounts["acct-beta"].reserved_tokens == 200  # type: ignore[attr-defined]
    assert accounts["acct-beta"].remaining_tokens == 800  # type: ignore[attr-defined]
    assert beta.settled is False
    snapshot = await budget.snapshot()
    assert snapshot.spent_tokens == 900
    assert snapshot.reserved_tokens == 200


async def test_negative_observed_values_are_rejected_before_any_mutation() -> None:
    budget = _budget(global_token_limit=1_000)
    reservation = await budget.reserve(KEY_A, tokens=100)

    with pytest.raises(ValueError):
        await reservation.settle_observed(tokens=-1, cost_usd=None)
    with pytest.raises(TypeError):
        await reservation.settle_observed(tokens=1.5, cost_usd=None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        await budget.reserve(KEY_A, tokens=10, cost_usd=0.5)  # type: ignore[arg-type]

    snapshot = await budget.snapshot()
    assert snapshot.in_flight == 1
    assert snapshot.spent_tokens == 0
    assert reservation.settled is False


def test_config_rejects_negative_and_non_finite_limits() -> None:
    with pytest.raises(ValidationError):
        AttemptBudgetConfig(global_cost_limit_usd=Decimal("-0.01"))
    with pytest.raises(ValidationError):
        AttemptBudgetConfig(account_cost_limit_usd=Decimal("NaN"))
    with pytest.raises(ValidationError):
        AttemptBudgetConfig(max_in_flight_total=0)


async def test_ambient_decimal_rounding_cannot_bypass_strict_ceiling() -> None:
    budget = _budget(global_cost_limit_usd=Decimal("0.099"))
    with localcontext() as ambient:
        ambient.prec = 2
        first = await budget.reserve(KEY_A, cost_usd=Decimal("0.0495"))
        second = await budget.reserve(KEY_A, cost_usd=Decimal("0.0495"))
        with pytest.raises(AttemptBudgetExceededError):
            await budget.reserve(KEY_B, cost_usd=Decimal("0.000001"))
        await second.release_unspent()
        await first.settle_observed(tokens=1, cost_usd=Decimal("0.0497"))
        snapshot = await budget.snapshot()
    assert snapshot.spent_cost_usd == Decimal("0.0497")
    assert snapshot.remaining_cost_usd == Decimal("0.0493")
    assert snapshot.reserved_cost_usd == 0


async def test_excessive_decimal_exponents_cannot_change_a_balance() -> None:
    budget = _budget()
    reservation = await budget.reserve(KEY_A, cost_usd=Decimal("0.05"))
    with pytest.raises(ValueError, match="amount or precision"):
        await reservation.settle_observed(tokens=1, cost_usd=Decimal("1e1000000"))
    assert not reservation.settled
    assert (await budget.snapshot()).reserved_cost_usd == Decimal("0.05")
    await reservation.release_unspent()
