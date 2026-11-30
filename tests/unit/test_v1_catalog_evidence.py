"""F02 catalog lifecycle, identity binding and pricing provenance evidence."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from yantra.core.contracts import TokenUsage
from yantra.core.errors import ProviderError
from yantra.providers.catalog import ModelCatalog, ModelCatalogEntry, ModelPricing
from yantra.providers.mock import MockProvider
from yantra.providers.registry import ProviderAvailability, ProviderRegistry


class GatedProvider(MockProvider):
    """Discovery adapter whose completion the test controls explicitly."""

    def __init__(
        self,
        models: Sequence[ModelCatalogEntry] = (),
        *,
        provider_id: str = "gated",
        delay: float = 0.0,
    ) -> None:
        super().__init__(provider_id=provider_id)
        self.models = tuple(models)
        self.discovery_calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.delay = delay

    async def list_models(self) -> tuple[ModelCatalogEntry, ...]:
        self.discovery_calls += 1
        self.started.set()
        if self.delay:
            await asyncio.sleep(self.delay)
        else:
            await self.release.wait()
        return self.models


def entry(provider_id: str, model_id: str = "model-a", **kwargs: Any) -> ModelCatalogEntry:
    return ModelCatalogEntry(provider_id=provider_id, model_id=model_id, **kwargs)


def model_names(models: Sequence[ModelCatalogEntry]) -> list[str]:
    return [model.model_id for model in models]


def test_default_ttl_is_fifteen_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1_000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    async def scenario() -> int:
        provider = GatedProvider([entry("gated")], delay=0.0)
        provider.release.set()
        registry = ProviderRegistry()
        registry.register(provider)
        catalog = ModelCatalog(registry)

        await catalog.list_models("gated")
        clock[0] += 899.0
        await catalog.list_models("gated")
        assert provider.discovery_calls == 1
        clock[0] += 2.0
        await catalog.list_models("gated")
        return provider.discovery_calls

    assert asyncio.run(scenario()) == 2


async def test_explicit_refresh_bypasses_a_fresh_cache() -> None:
    provider = GatedProvider([entry("gated")], delay=0.0)
    provider.release.set()
    registry = ProviderRegistry()
    registry.register(provider)
    catalog = ModelCatalog(registry, ttl_seconds=900)

    await catalog.list_models("gated")
    await catalog.list_models("gated")
    assert provider.discovery_calls == 1
    await catalog.list_models("gated", refresh=True)
    assert provider.discovery_calls == 2


async def test_adapter_replacement_discards_cached_discovery() -> None:
    old = GatedProvider([entry("gated", "old-model")], delay=0.0)
    old.release.set()
    registry = ProviderRegistry()
    registry.register(old)
    catalog = ModelCatalog(registry, ttl_seconds=900)
    assert model_names(await catalog.list_models("gated")) == ["old-model"]

    registry.unregister("gated")
    new = GatedProvider([entry("gated", "new-model")], delay=0.0)
    new.release.set()
    registry.register(new)

    assert model_names(await catalog.list_models("gated")) == ["new-model"]
    assert await catalog.peek("gated/old-model") is None
    assert new.discovery_calls == 1


async def test_credential_epoch_change_discards_cached_discovery() -> None:
    provider = GatedProvider([entry("gated")], delay=0.0)
    provider.release.set()
    registry = ProviderRegistry()
    registry.register(provider)
    catalog = ModelCatalog(registry, ttl_seconds=900)
    await catalog.list_models("gated")
    assert await catalog.peek("gated/model-a") is not None

    epoch = registry.advance_credential_epoch("gated")

    assert epoch > 0
    assert await catalog.peek("gated/model-a") is None
    await catalog.list_models("gated")
    assert provider.discovery_calls == 2


async def test_invalidation_during_discovery_cannot_repopulate_the_cache() -> None:
    provider = GatedProvider([entry("gated")], provider_id="gated")
    registry = ProviderRegistry()
    registry.register(provider)
    catalog = ModelCatalog(registry, ttl_seconds=900)

    pending = asyncio.create_task(catalog.list_models("gated"))
    await asyncio.wait_for(provider.started.wait(), timeout=1.0)

    catalog.invalidate("gated")
    provider.release.set()

    with pytest.raises(ProviderError) as caught:
        await asyncio.wait_for(pending, timeout=1.0)
    assert caught.value.retryable is True
    assert await catalog.peek("gated/model-a") is None

    provider.release.clear()
    retry = asyncio.create_task(catalog.list_models("gated"))
    await asyncio.wait_for(provider.started.wait(), timeout=1.0)
    provider.release.set()
    assert model_names(await retry) == ["model-a"]


async def test_replacement_during_discovery_is_not_cached_under_the_new_adapter() -> None:
    old = GatedProvider([entry("gated", "old-model")], provider_id="gated")
    registry = ProviderRegistry()
    registry.register(old)
    catalog = ModelCatalog(registry, ttl_seconds=900)

    pending = asyncio.create_task(catalog.list_models("gated"))
    await asyncio.wait_for(old.started.wait(), timeout=1.0)

    registry.unregister("gated")
    new = GatedProvider([entry("gated", "new-model")], provider_id="gated", delay=0.0)
    new.release.set()
    registry.register(new)
    catalog.invalidate("gated")
    old.release.set()

    with pytest.raises(ProviderError):
        await asyncio.wait_for(pending, timeout=1.0)
    assert await catalog.peek("gated/new-model") is None
    assert await catalog.peek("gated/old-model") is None
    assert model_names(await catalog.list_models("gated")) == ["new-model"]


async def test_mismatched_provider_identity_is_rejected_and_not_cached() -> None:
    provider = GatedProvider([entry("someone-else")], provider_id="gated", delay=0.0)
    provider.release.set()
    registry = ProviderRegistry()
    registry.register(provider)
    catalog = ModelCatalog(registry, ttl_seconds=900)

    with pytest.raises(ProviderError):
        await catalog.list_models("gated")
    assert await catalog.peek("gated/model-a") is None


async def test_discovery_deadline_is_independent_of_adapter_behaviour() -> None:
    provider = GatedProvider([entry("gated")], provider_id="gated", delay=30.0)
    registry = ProviderRegistry()
    registry.register(provider)
    catalog = ModelCatalog(registry, ttl_seconds=900, discovery_timeout_seconds=0.05)

    started = time.monotonic()
    with pytest.raises(ProviderError) as caught:
        await catalog.list_models("gated")
    elapsed = time.monotonic() - started

    assert caught.value.retryable is True
    assert elapsed < 5.0
    await asyncio.sleep(0)
    leaked = [task for task in asyncio.all_tasks() if task.get_name().startswith("yantra-catalog")]
    assert leaked == []


async def test_global_invalidation_cancels_inflight_discovery() -> None:
    provider = GatedProvider([entry("gated")], provider_id="gated")
    registry = ProviderRegistry()
    registry.register(provider)
    catalog = ModelCatalog(registry, ttl_seconds=900)

    pending = asyncio.create_task(catalog.list_models("gated"))
    await asyncio.wait_for(provider.started.wait(), timeout=1.0)

    catalog.invalidate()
    provider.release.set()

    with pytest.raises(ProviderError):
        await asyncio.wait_for(pending, timeout=1.0)
    assert await catalog.peek("gated/model-a") is None


class StubbornProvider(MockProvider):
    """Discovery adapter that swallows one cancellation, like a badly behaved client."""

    def __init__(self, *, provider_id: str = "stubborn") -> None:
        super().__init__(provider_id=provider_id)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def list_models(self) -> tuple[ModelCatalogEntry, ...]:
        self.started.set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            pass
        await self.release.wait()
        return (entry(self.provider_id),)


async def test_deadline_does_not_depend_on_adapter_cooperation() -> None:
    provider = StubbornProvider(provider_id="stubborn")
    registry = ProviderRegistry()
    registry.register(provider)
    catalog = ModelCatalog(
        registry,
        ttl_seconds=900,
        discovery_timeout_seconds=0.05,
        discovery_cancel_grace_seconds=0.02,
    )

    started = time.monotonic()
    with pytest.raises(ProviderError) as caught:
        await catalog.list_models("stubborn")
    elapsed = time.monotonic() - started

    assert caught.value.retryable is True
    assert elapsed < 1.0
    provider.release.set()
    await asyncio.sleep(0.01)
    leaked = [task for task in asyncio.all_tasks() if task.get_name().startswith("yantra-catalog")]
    assert leaked == []
    assert await catalog.peek("stubborn/model-a") is None


async def test_cancelled_but_running_discovery_retains_its_capacity() -> None:
    busy = StubbornProvider()
    unrelated = GatedProvider([entry("other")], provider_id="other")
    unrelated.release.set()
    registry = ProviderRegistry()
    registry.register(busy)
    registry.register(unrelated)
    catalog = ModelCatalog(
        registry,
        max_inflight_discoveries=1,
        discovery_timeout_seconds=0.03,
        discovery_cancel_grace_seconds=0,
    )

    try:
        with pytest.raises(ProviderError, match="deadline"):
            await catalog.list_models("stubborn")
        # A late adapter occupies its existing slot even after global invalidation.
        with pytest.raises(ProviderError, match="capacity"):
            await catalog.list_models("other")
        with pytest.raises(ProviderError, match="capacity"):
            await catalog.list_models("stubborn")
        catalog.invalidate()
    finally:
        busy.release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert await catalog.peek("stubborn/model-a") is None
    assert len(await catalog.list_models("other")) == 1


async def test_unrelated_provider_discovery_is_not_blocked() -> None:
    slow = GatedProvider([entry("slow-provider")], provider_id="slow-provider")
    fast = GatedProvider([entry("fast-provider")], provider_id="fast-provider", delay=0.0)
    fast.release.set()
    registry = ProviderRegistry()
    registry.register(slow)
    registry.register(fast)
    catalog = ModelCatalog(registry, ttl_seconds=900, discovery_timeout_seconds=5.0)

    pending = asyncio.create_task(catalog.list_models("slow-provider"))
    await asyncio.wait_for(slow.started.wait(), timeout=1.0)

    assert model_names(await asyncio.wait_for(catalog.list_models("fast-provider"), 0.5)) == [
        "model-a"
    ]

    slow.release.set()
    assert model_names(await asyncio.wait_for(pending, 1.0)) == ["model-a"]


async def test_concurrent_callers_share_one_discovery() -> None:
    provider = GatedProvider([entry("gated")], provider_id="gated")
    registry = ProviderRegistry()
    registry.register(provider)
    catalog = ModelCatalog(registry, ttl_seconds=900)

    first = asyncio.create_task(catalog.list_models("gated"))
    await asyncio.wait_for(provider.started.wait(), timeout=1.0)
    second = asyncio.create_task(catalog.list_models("gated"))
    await asyncio.sleep(0.01)
    provider.release.set()

    await asyncio.wait_for(first, 1.0)
    await asyncio.wait_for(second, 1.0)
    assert provider.discovery_calls == 1


async def test_catalog_model_limit_is_enforced_before_caching() -> None:
    provider = GatedProvider(
        [entry("gated", f"model-{index}") for index in range(3)],
        provider_id="gated",
        delay=0.0,
    )
    provider.release.set()
    registry = ProviderRegistry()
    registry.register(provider)
    catalog = ModelCatalog(registry, ttl_seconds=900, max_models_per_provider=2)

    with pytest.raises(ProviderError):
        await catalog.list_models("gated")
    assert await catalog.peek("gated/model-0") is None


async def test_registry_availability_does_not_invalidate_catalog_identity() -> None:
    provider = GatedProvider([entry("gated")], provider_id="gated", delay=0.0)
    provider.release.set()
    registry = ProviderRegistry()
    registry.register(provider)
    catalog = ModelCatalog(registry, ttl_seconds=900)
    await catalog.list_models("gated")

    registry.set_availability("gated", ProviderAvailability.UNAVAILABLE)

    assert await catalog.peek("gated/model-a") is not None
    assert provider.discovery_calls == 1


def test_unknown_pricing_is_preserved_as_unknown() -> None:
    pricing = ModelPricing()

    assert pricing.input_usd_per_million is None
    assert pricing.output_usd_per_million is None
    assert pricing.cached_input_usd_per_million is None
    assert pricing.currency == "USD"
    assert pricing.version is None
    assert pricing.effective_date is None
    assert pricing.estimate(TokenUsage(input_tokens=10, output_tokens=5, total_tokens=15)) is None
    assert pricing.estimate_maximum(input_tokens=10, output_tokens=5) is None


def test_zero_prices_are_valid_and_zero_cached_price_is_honoured() -> None:
    free = ModelPricing(input_usd_per_million=Decimal("0"), output_usd_per_million=Decimal("0"))
    usage = TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000, total_tokens=2_000_000)

    assert free.estimate(usage) == Decimal("0")
    assert free.estimate_maximum(input_tokens=1, output_tokens=1) == Decimal("0")

    free_cache = ModelPricing(
        input_usd_per_million=Decimal("10"),
        output_usd_per_million=Decimal("10"),
        cached_input_usd_per_million=Decimal("0"),
    )
    cached_usage = TokenUsage(
        input_tokens=1_000_000,
        output_tokens=0,
        total_tokens=1_000_000,
        cached_input_tokens=1_000_000,
    )

    assert free_cache.estimate(cached_usage) == Decimal("0")
    uncached_usage = cached_usage.model_copy(update={"cached_input_tokens": 0})
    assert free_cache.estimate(uncached_usage) == Decimal("10")


def test_missing_cached_price_falls_back_to_input_rate() -> None:
    pricing = ModelPricing(input_usd_per_million=Decimal("2"), output_usd_per_million=Decimal("8"))
    usage = TokenUsage(
        input_tokens=500_000,
        output_tokens=1_000_000,
        total_tokens=1_500_000,
        cached_input_tokens=500_000,
    )

    assert pricing.estimate(usage) == Decimal("9")


def test_partial_pricing_cannot_produce_an_estimate() -> None:
    pricing = ModelPricing(input_usd_per_million=Decimal("1"))

    assert pricing.estimate(TokenUsage(input_tokens=10, output_tokens=5, total_tokens=15)) is None
    assert pricing.estimate_maximum(input_tokens=10, output_tokens=5) is None


def test_non_usd_pricing_does_not_masquerade_as_usd() -> None:
    pricing = ModelPricing(
        input_usd_per_million=Decimal("1"),
        output_usd_per_million=Decimal("1"),
        currency="EUR",
    )
    usage = TokenUsage(input_tokens=1_000_000, output_tokens=0, total_tokens=1_000_000)

    assert pricing.estimate(usage) is None
    assert pricing.estimate_maximum(input_tokens=1, output_tokens=0) is None


def test_dated_version_metadata_is_immutable_and_carried_through_the_catalog() -> None:
    pricing = ModelPricing(
        input_usd_per_million=Decimal("3"),
        output_usd_per_million=Decimal("15"),
        currency="USD",
        version="openai-price-list-2026-01-15",
        effective_date=date(2026, 1, 15),
        source="official price list",
    )
    assert pricing.version == "openai-price-list-2026-01-15"
    assert pricing.effective_date == date(2026, 1, 15)
    with pytest.raises(ValidationError):
        pricing.version = "rewritten"  # type: ignore[misc]

    model = ModelCatalogEntry(
        provider_id="gated",
        model_id="model-a",
        pricing=pricing,
        last_refreshed_at=datetime(2026, 1, 15, tzinfo=UTC),
    )
    assert model.pricing is not None
    assert model.pricing.version == "openai-price-list-2026-01-15"
    assert model.pricing.currency == "USD"
