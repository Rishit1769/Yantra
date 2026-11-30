"""Provider model discovery, truthful metadata, and bounded in-memory caching."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol, cast
from weakref import WeakValueDictionary

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from yantra.core.contracts import ModelCapability, ProviderCapabilities, TokenUsage
from yantra.core.errors import ProviderError, ProviderNotFoundError, UnsupportedCapabilityError
from yantra.providers.identifiers import ModelIdentifier
from yantra.providers.registry import ProviderRegistration, ProviderRegistry

DEFAULT_TTL_SECONDS = 900.0
DEFAULT_DISCOVERY_TIMEOUT_SECONDS = 30.0
DEFAULT_DISCOVERY_CANCEL_GRACE_SECONDS = 1.0


class ModelAvailability(StrEnum):
    LISTED = "listed"
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


class ModelPricing(BaseModel):
    """Provider-sourced pricing per million tokens; missing prices stay unknown.

    Prices carry their own currency, version and effective date so no caller has
    to infer them from a model name. Amounts are only comparable when the
    currency is known; estimates in another currency are reported as unknown
    rather than relabelled as USD.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_usd_per_million: Decimal | None = Field(default=None, ge=0)
    output_usd_per_million: Decimal | None = Field(default=None, ge=0)
    cached_input_usd_per_million: Decimal | None = Field(default=None, ge=0)
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    version: str | None = Field(default=None, max_length=128)
    effective_date: date | None = None
    source: str | None = Field(default=None, max_length=512)

    def _usd_rates(self) -> tuple[Decimal, Decimal] | None:
        if self.currency != "USD":
            return None
        if self.input_usd_per_million is None or self.output_usd_per_million is None:
            return None
        return self.input_usd_per_million, self.output_usd_per_million

    def estimate(self, usage: TokenUsage) -> Decimal | None:
        """Estimate cost for observed usage; unknown inputs stay unknown."""
        rates = self._usd_rates()
        if rates is None:
            return None
        input_rate, output_rate = rates
        cached = usage.cached_input_tokens or 0
        ordinary_input = usage.input_tokens - cached
        cached_rate = (
            input_rate
            if self.cached_input_usd_per_million is None
            else (self.cached_input_usd_per_million)
        )
        return (
            Decimal(ordinary_input) * input_rate
            + Decimal(cached) * cached_rate
            + Decimal(usage.output_tokens) * output_rate
        ) / Decimal(1_000_000)

    def estimate_maximum(self, *, input_tokens: int, output_tokens: int) -> Decimal | None:
        """Estimate a worst-case reservation; unknown inputs stay unknown."""
        rates = self._usd_rates()
        if rates is None:
            return None
        input_rate, output_rate = rates
        return (
            Decimal(input_tokens) * input_rate + Decimal(output_tokens) * output_rate
        ) / Decimal(1_000_000)


class ModelCatalogEntry(BaseModel):
    """Normalized catalog metadata; listing never asserts inference access."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider_id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")
    model_id: str = Field(min_length=1, max_length=512)
    display_name: str | None = Field(default=None, max_length=256)
    is_local: bool = False
    capabilities: ProviderCapabilities = Field(default_factory=ProviderCapabilities)
    availability: ModelAvailability = ModelAvailability.LISTED
    context_window_tokens: int | None = Field(default=None, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)
    input_modalities: tuple[str, ...] = ("text",)
    output_modalities: tuple[str, ...] = ("text",)
    pricing: ModelPricing | None = None
    protocol: str | None = Field(default=None, max_length=64)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    last_refreshed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @property
    def reference(self) -> str:
        return str(ModelIdentifier(provider_id=self.provider_id, model_id=self.model_id))


class ModelDiscovery(Protocol):
    async def list_models(self) -> Sequence[ModelCatalogEntry]:
        """Return provider catalog metadata without claiming account access."""
        ...


# Registration generation and credential/policy epoch, with no credential values.
_CacheToken = tuple[int, int]


@dataclass(slots=True, weakref_slot=True)
class _DiscoveryCoordination:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    revision: int = 0


@dataclass(frozen=True, slots=True)
class _CachedCatalog:
    expires_at: float
    token: _CacheToken
    models: tuple[ModelCatalogEntry, ...]


class ModelCatalog:
    """Async catalog cache backed by registered adapters that implement discovery.

    Cached catalogs are bound to the trusted registry identity of the adapter
    registration and to credential/policy epochs. Re-registering a provider ID,
    advancing its credential epoch or calling :meth:`invalidate` discards the
    previous discovery, and an in-flight discovery that finishes afterwards is
    reported as retryable instead of being cached.
    """

    def __init__(
        self,
        registry: ProviderRegistry,
        *,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        max_models_per_provider: int = 10_000,
        max_cached_providers: int = 100,
        max_inflight_discoveries: int = 100,
        discovery_timeout_seconds: float = DEFAULT_DISCOVERY_TIMEOUT_SECONDS,
        discovery_cancel_grace_seconds: float = DEFAULT_DISCOVERY_CANCEL_GRACE_SECONDS,
    ) -> None:
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if min(max_models_per_provider, max_cached_providers, max_inflight_discoveries) < 1:
            raise ValueError("catalog cache limits must be positive")
        if not math.isfinite(discovery_timeout_seconds) or discovery_timeout_seconds <= 0:
            raise ValueError("discovery_timeout_seconds must be positive")
        if not math.isfinite(discovery_cancel_grace_seconds) or discovery_cancel_grace_seconds < 0:
            raise ValueError("discovery_cancel_grace_seconds must not be negative")
        self._registry = registry
        self._ttl_seconds = ttl_seconds
        self._max_models_per_provider = max_models_per_provider
        self._max_cached_providers = max_cached_providers
        self._max_inflight_discoveries = max_inflight_discoveries
        self._discovery_timeout_seconds = discovery_timeout_seconds
        self._discovery_cancel_grace_seconds = discovery_cancel_grace_seconds
        self._cache: dict[str, _CachedCatalog] = {}
        # Calls keep their coordination alive while holding or waiting for a lock.
        self._coordination: WeakValueDictionary[str, _DiscoveryCoordination] = WeakValueDictionary()
        self._inflight: dict[str, asyncio.Task[tuple[ModelCatalogEntry, ...]]] = {}

    async def list_models(
        self,
        provider_id: str,
        *,
        refresh: bool = False,
        required_capabilities: Iterable[ModelCapability] = (),
    ) -> tuple[ModelCatalogEntry, ...]:
        """List provider models, optionally filtering only positively supported capabilities."""
        models = await self._models(provider_id, refresh=refresh)
        required = tuple(required_capabilities)
        if not required:
            return models
        return tuple(
            model
            for model in models
            if all(model.capabilities.supports(capability) for capability in required)
        )

    async def get(self, reference: str, *, refresh: bool = False) -> ModelCatalogEntry | None:
        """Look up the exact provider/model reference, preserving nested slashes."""
        identifier = ModelIdentifier.parse(reference)
        models = await self.list_models(identifier.provider_id, refresh=refresh)
        return next((model for model in models if model.model_id == identifier.model_id), None)

    async def peek(self, reference: str) -> ModelCatalogEntry | None:
        """Return a still-fresh cached entry without triggering network discovery."""
        identifier = ModelIdentifier.parse(reference)
        record = self._cache.get(identifier.provider_id)
        if record is None or not self._record_is_current(identifier.provider_id, record):
            return None
        return next(
            (entry for entry in record.models if entry.model_id == identifier.model_id), None
        )

    def invalidate(self, provider_id: str | None = None) -> None:
        """Invalidate one provider cache or all cached catalogs.

        Any discovery already running for the invalidated provider is cancelled
        so a stale result cannot repopulate the cache afterwards.
        """
        if provider_id is None:
            self._cache.clear()
            targets = set(self._coordination) | self._inflight.keys()
        else:
            self._cache.pop(provider_id, None)
            targets = (provider_id,)
        for target in targets:
            coordination = self._coordination.get(target)
            if coordination is not None:
                coordination.revision += 1
            task = self._inflight.get(target)
            if task is not None and not task.done():
                task.cancel()

    async def _models(self, provider_id: str, *, refresh: bool) -> tuple[ModelCatalogEntry, ...]:
        if not refresh:
            record = self._cache.get(provider_id)
            if record is not None and self._record_is_current(provider_id, record):
                return record.models
            if record is not None:
                self._cache.pop(provider_id, None)
        self._registry.get(provider_id)
        coordination = self._coordination.get(provider_id)
        if coordination is None:
            coordination = _DiscoveryCoordination()
            self._coordination[provider_id] = coordination
        async with coordination.lock:
            if not refresh:
                record = self._cache.get(provider_id)
                if record is not None and self._record_is_current(provider_id, record):
                    return record.models
                if record is not None:
                    self._cache.pop(provider_id, None)
            registration = self._registry.get(provider_id)
            token = self._token(registration)
            revision = coordination.revision
            task = self._start_discovery(provider_id, registration)
            discovered = await self._await_discovery(provider_id, task)
            current_registration = self._current_registration(provider_id)
            if (
                current_registration is None
                or self._token(current_registration) != token
                or coordination.revision != revision
            ):
                raise ProviderError(
                    f"provider {provider_id!r} catalog was invalidated or replaced "
                    "during discovery",
                    provider_id=provider_id,
                    retryable=True,
                )
            refreshed_at = datetime.now(UTC)
            models = tuple(
                model.model_copy(
                    update={
                        "last_refreshed_at": refreshed_at,
                        "is_local": current_registration.metadata.is_local,
                    }
                )
                for model in discovered
            )
            if provider_id not in self._cache and len(self._cache) >= self._max_cached_providers:
                oldest_provider = min(self._cache, key=lambda key: self._cache[key].expires_at)
                del self._cache[oldest_provider]
            self._cache[provider_id] = _CachedCatalog(
                expires_at=time.monotonic() + self._ttl_seconds,
                token=token,
                models=models,
            )
            return models

    @staticmethod
    def _token(registration: ProviderRegistration) -> _CacheToken:
        return registration.generation, registration.credential_epoch

    def _current_registration(self, provider_id: str) -> ProviderRegistration | None:
        try:
            return self._registry.get(provider_id)
        except ProviderNotFoundError:
            return None

    def _record_is_current(self, provider_id: str, record: _CachedCatalog) -> bool:
        if record.expires_at <= time.monotonic():
            return False
        registration = self._current_registration(provider_id)
        if registration is None:
            return False
        return self._token(registration) == record.token

    def _start_discovery(
        self, provider_id: str, registration: ProviderRegistration
    ) -> asyncio.Task[tuple[ModelCatalogEntry, ...]]:
        if provider_id in self._inflight or len(self._inflight) >= self._max_inflight_discoveries:
            raise ProviderError(
                "provider catalog discovery capacity is occupied",
                provider_id=provider_id,
                retryable=True,
            )
        task = asyncio.create_task(
            self._discover(provider_id, registration),
            name=f"yantra-catalog-discovery:{provider_id}",
        )
        self._inflight[provider_id] = task
        task.add_done_callback(lambda done, pid=provider_id: self._retire(pid, done))
        return task

    def _retire(self, provider_id: str, task: asyncio.Task[tuple[ModelCatalogEntry, ...]]) -> None:
        if self._inflight.get(provider_id) is task:
            del self._inflight[provider_id]
        if not task.cancelled():
            # Consume the exception so a deadline or invalidation cancellation
            # never surfaces as an unretrieved task exception.
            task.exception()

    async def _await_discovery(
        self, provider_id: str, task: asyncio.Task[tuple[ModelCatalogEntry, ...]]
    ) -> tuple[ModelCatalogEntry, ...]:
        try:
            done, _ = await asyncio.wait({task}, timeout=self._discovery_timeout_seconds)
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            raise
        if not done:
            # The deadline is enforced here, not by the adapter coroutine, so a
            # non-cooperative adapter cannot extend it. Cancellation is reaped
            # for a bounded grace period and the task reference is released by
            # `_retire`, which also consumes any late exception.
            task.cancel()
            await asyncio.wait({task}, timeout=self._discovery_cancel_grace_seconds)
            raise ProviderError(
                f"provider {provider_id!r} model discovery exceeded its "
                f"{self._discovery_timeout_seconds:g}s deadline",
                provider_id=provider_id,
                retryable=True,
            )
        if task.cancelled():
            raise ProviderError(
                f"provider {provider_id!r} model discovery was invalidated before completion",
                provider_id=provider_id,
                retryable=True,
            )
        return task.result()

    async def _discover(
        self, provider_id: str, registration: ProviderRegistration
    ) -> tuple[ModelCatalogEntry, ...]:
        discovery_method = getattr(registration.adapter, "list_models", None)
        if not callable(discovery_method):
            raise UnsupportedCapabilityError(
                f"provider {provider_id!r} does not support model discovery",
                provider_id=provider_id,
            )
        discovery = cast(ModelDiscovery, registration.adapter)
        try:
            raw: Sequence[object] = cast(Sequence[object], await discovery.list_models())
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"provider {provider_id!r} model discovery failed",
                provider_id=provider_id,
                retryable=True,
            ) from exc
        discovered: list[ModelCatalogEntry] = []
        for model in raw:
            if len(discovered) >= self._max_models_per_provider:
                raise ProviderError(
                    "provider catalog exceeds configured model limit",
                    provider_id=provider_id,
                )
            if not isinstance(model, ModelCatalogEntry):
                raise ProviderError(
                    "provider catalog returned a non-catalog entry",
                    provider_id=provider_id,
                )
            if model.provider_id != provider_id:
                raise ProviderError(
                    "provider catalog returned an entry with a different provider ID",
                    provider_id=provider_id,
                )
            discovered.append(model)
        return tuple(discovered)
