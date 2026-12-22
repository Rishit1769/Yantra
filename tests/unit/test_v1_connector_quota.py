"""Focused tests for connector quota coordination (approved spec section 17.8)."""

from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from yantra.integrations.accounts.quota import (
    ConnectorQuota,
    QuotaConfig,
    QuotaExhaustedError,
    QuotaTrackingLimitError,
)

DAY = 86_400.0
BASE = 1_700_006_400.0  # exact UTC midnight
NEXT_RESET = BASE + DAY


class FakeClock:
    def __init__(self, now: float = BASE) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def _consume(quota: ConnectorQuota, account: str, operation: str) -> None:
    async with await quota.acquire(account, operation):
        pass


async def test_weighted_units_exhaust_account_while_other_continues() -> None:
    clock = FakeClock()
    quota = ConnectorQuota(
        QuotaConfig(per_account_daily_units=20, project_daily_units=100),
        clock=clock,
    )
    await _consume(quota, "acct-a", "list_drafts")
    await _consume(quota, "acct-a", "search_threads")

    with pytest.raises(QuotaExhaustedError) as exhausted:
        await quota.acquire("acct-a", "list_drafts")
    assert exhausted.value.reset_at == NEXT_RESET
    assert exhausted.value.cost_uncertain is True

    async with await quota.acquire("acct-b", "list_drafts") as permit:
        assert permit.cost == 10
        assert permit.account_key == "acct-b"
    assert quota.reset_at() == NEXT_RESET


async def test_project_cap_blocks_every_account() -> None:
    clock = FakeClock()
    quota = ConnectorQuota(
        QuotaConfig(per_account_daily_units=100, project_daily_units=15),
        clock=clock,
    )
    await _consume(quota, "acct-a", "list_drafts")
    with pytest.raises(QuotaExhaustedError):
        await quota.acquire("acct-b", "list_drafts")
    with pytest.raises(QuotaExhaustedError):
        await quota.acquire("acct-a", "list_drafts")


async def test_retry_after_blocks_until_time_passes_and_other_account_continues() -> None:
    clock = FakeClock()
    quota = ConnectorQuota(QuotaConfig(), clock=clock)
    permit = await quota.acquire("acct-a", "get_message")
    assert permit.cost == 1
    permit.record_retry_after(120)
    assert permit.release() is True
    assert permit.release() is False

    with pytest.raises(QuotaExhaustedError) as blocked:
        await quota.acquire("acct-a", "get_message")
    assert blocked.value.reset_at == BASE + 120
    assert blocked.value.cost_uncertain is True

    await _consume(quota, "acct-b", "get_message")

    clock.advance(119)
    with pytest.raises(QuotaExhaustedError):
        await quota.acquire("acct-a", "get_message")
    clock.advance(1)
    await _consume(quota, "acct-a", "get_message")


async def test_quota_exhausted_circuit_breaks_account_until_reset() -> None:
    clock = FakeClock()
    quota = ConnectorQuota(QuotaConfig(), clock=clock)
    permit = await quota.acquire("acct-a", "get_message")
    permit.record_quota_exhausted()
    permit.release()

    with pytest.raises(QuotaExhaustedError) as blocked:
        await quota.acquire("acct-a", "get_message")
    assert blocked.value.reset_at == NEXT_RESET
    await _consume(quota, "acct-b", "get_message")

    clock.now = NEXT_RESET
    await _consume(quota, "acct-a", "get_message")


async def test_quota_exhausted_project_wide_flag_blocks_all_accounts() -> None:
    clock = FakeClock()
    quota = ConnectorQuota(QuotaConfig(), clock=clock)
    permit = await quota.acquire("acct-a", "get_message")
    permit.record_quota_exhausted(project_wide=True)
    permit.release()

    with pytest.raises(QuotaExhaustedError) as blocked:
        await quota.acquire("acct-b", "get_message")
    assert blocked.value.reset_at == NEXT_RESET

    clock.now = NEXT_RESET
    await _consume(quota, "acct-b", "get_message")


async def test_concurrency_is_bounded_per_account_and_project() -> None:
    clock = FakeClock()
    quota = ConnectorQuota(
        QuotaConfig(max_concurrent_per_account=1, max_concurrent_project=3),
        clock=clock,
    )
    held_a = await quota.acquire("acct-a", "get_message")
    waiting_a = asyncio.create_task(quota.acquire("acct-a", "get_message"))
    for _ in range(10):
        await asyncio.sleep(0)
    assert not waiting_a.done()

    held_b = await quota.acquire("acct-b", "get_message")
    waiting_c = asyncio.create_task(quota.acquire("acct-c", "get_message"))
    for _ in range(10):
        await asyncio.sleep(0)
    assert not waiting_c.done()

    held_a.release()
    second_a = await asyncio.wait_for(waiting_a, timeout=1.0)
    second_a.release()
    third_c = await asyncio.wait_for(waiting_c, timeout=1.0)
    third_c.release()
    held_b.release()


async def test_project_concurrency_cap_blocks_across_accounts() -> None:
    clock = FakeClock()
    quota = ConnectorQuota(
        QuotaConfig(max_concurrent_per_account=2, max_concurrent_project=2),
        clock=clock,
    )
    held_a = await quota.acquire("acct-a", "get_message")
    held_b = await quota.acquire("acct-b", "get_message")
    waiting_c = asyncio.create_task(quota.acquire("acct-c", "get_message"))
    for _ in range(10):
        await asyncio.sleep(0)
    assert not waiting_c.done()

    held_a.release()
    permit_c = await asyncio.wait_for(waiting_c, timeout=1.0)
    permit_c.release()
    held_b.release()


async def test_day_reset_clears_daily_usage() -> None:
    clock = FakeClock()
    quota = ConnectorQuota(
        QuotaConfig(per_account_daily_units=10, project_daily_units=20),
        clock=clock,
    )
    await _consume(quota, "acct-a", "list_drafts")
    with pytest.raises(QuotaExhaustedError):
        await quota.acquire("acct-a", "list_drafts")

    clock.advance(DAY)
    assert quota.reset_at() == NEXT_RESET + DAY
    await _consume(quota, "acct-a", "list_drafts")


async def test_failed_operation_does_not_refund_units() -> None:
    clock = FakeClock()
    quota = ConnectorQuota(
        QuotaConfig(per_account_daily_units=10, project_daily_units=10),
        clock=clock,
    )
    with pytest.raises(RuntimeError):
        async with await quota.acquire("acct-a", "list_drafts"):
            raise RuntimeError("provider call failed")

    with pytest.raises(QuotaExhaustedError):
        await quota.acquire("acct-a", "list_drafts")


async def test_year_tables_are_bounded_and_idle_accounts_evict_lru() -> None:
    clock = FakeClock()
    quota = ConnectorQuota(
        QuotaConfig(max_tracked_accounts=2, max_concurrent_project=4),
        clock=clock,
    )
    await _consume(quota, "acct-a", "op")
    await _consume(quota, "acct-b", "op")
    await _consume(quota, "acct-c", "op")

    held_c = await quota.acquire("acct-c", "op")
    held_d = await quota.acquire("acct-d", "op")
    with pytest.raises(QuotaTrackingLimitError):
        await quota.acquire("acct-e", "op")

    held_c.release()
    held_d.release()
    await _consume(quota, "acct-e", "op")


def test_configuration_defaults_and_validation() -> None:
    config = QuotaConfig()
    assert config.project_daily_units == 5000
    assert config.operation_weights["list_drafts"] == 10
    assert config.operation_weights["search_threads"] == 10
    assert config.max_tracked_accounts == 4096
    assert config.cost_for("unknown") == 1
    assert QuotaConfig(operation_weights={"default": 3}).cost_for("unknown") == 3

    with pytest.raises(ValidationError):
        QuotaConfig(project_daily_units=0)
    with pytest.raises(ValidationError):
        QuotaConfig(operation_weights={"bad": 0})
    with pytest.raises(ValidationError):
        QuotaConfig(max_tracked_accounts=4097)


async def test_invalid_identifier_and_retry_after_values_are_rejected() -> None:
    clock = FakeClock()
    quota = ConnectorQuota(QuotaConfig(), clock=clock)
    with pytest.raises(ValueError):
        await quota.acquire("", "get_message")

    permit = await quota.acquire("acct-a", "get_message")
    with pytest.raises(ValueError):
        permit.record_retry_after(-1)
    with pytest.raises(ValueError):
        permit.record_retry_after(float("inf"))
    permit.release()
