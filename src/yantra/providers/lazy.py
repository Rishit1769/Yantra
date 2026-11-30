"""Lazy provider adapter backed by the keyed resource pool.

The adapter is cheap registry metadata: constructing it performs no I/O and creates no provider
client. It declares its configured capabilities immediately and only resolves the real provider
through host-admitted initialization and a keyed pool lease (approved specification
§2.4–§2.6). The host owns the adapter, its factory, its closer and the admission context, and it
is responsible for calling :meth:`LazyProviderAdapter.shutdown` or
:meth:`LazyProviderAdapter.evict_idle`.

This module imports no optional provider transport and never reads credentials. The
``ResourceKey`` carries only an opaque account reference, trust domain, transport and
configuration version, so no raw secret can reach the pool or its diagnostics.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import cast

from yantra.core.contracts import ProviderCapabilities
from yantra.core.errors import ProviderError, UnsupportedCapabilityError, YantraError
from yantra.providers.base import (
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    StreamingModelProvider,
)
from yantra.runtime.resources import (
    DEFAULT_CLOSE_TIMEOUT,
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_INITIALIZATION_TIMEOUT,
    DEFAULT_RETRY_COOLDOWN,
    ResourceError,
    ResourceKey,
    ResourceLease,
    ResourcePool,
    ResourceState,
    ShutdownReport,
)

__all__ = ["LazyProviderAdapter", "build_resource_key"]

ResourceContext = Callable[[], AbstractAsyncContextManager[None]]
ProviderFactory = Callable[[ResourceKey], Awaitable[ModelProvider]]
ProviderCloser = Callable[[ModelProvider], Awaitable[None]]

MAX_KEY_FIELD_LENGTH = 128


def build_resource_key(
    *,
    account_ref: str,
    trust_domain: str,
    transport: str,
    config_version: str,
) -> ResourceKey:
    """Build a bounded resource key from non-secret identity fields.

    Lengths are capped so an accidental raw token or credential blob cannot silently become part
    of a pool key. Values must already be opaque references supplied by host configuration.
    """

    key = ResourceKey(
        account_ref=account_ref,
        trust_domain=trust_domain,
        transport=transport,
        config_version=config_version,
    )
    _require_bounded_key(key)
    return key


def _require_bounded_key(key: ResourceKey) -> None:
    for name in ("account_ref", "trust_domain", "transport", "config_version"):
        value = getattr(key, name)
        if len(value) > MAX_KEY_FIELD_LENGTH:
            raise ValueError(
                f"resource key {name} must be at most {MAX_KEY_FIELD_LENGTH} characters"
            )


class _ProviderIdentityMismatch(YantraError):
    """Factory output did not declare the configured provider identity."""

    code = "lazy_provider_identity_mismatch"

    def __init__(self) -> None:
        super().__init__("lazy provider factory returned a different provider identity")


class LazyProviderAdapter:
    """Provider contract proxy that activates its real adapter on first admitted use."""

    def __init__(
        self,
        *,
        provider_id: str,
        capabilities: ProviderCapabilities,
        key: ResourceKey,
        factory: ProviderFactory,
        close: ProviderCloser,
        admission: ResourceContext,
        capacity: ResourceContext | None = None,
        max_entries: int = 1,
        initialization_timeout: float = DEFAULT_INITIALIZATION_TIMEOUT,
        close_timeout: float = DEFAULT_CLOSE_TIMEOUT,
        retry_cooldown: float = DEFAULT_RETRY_COOLDOWN,
        idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(provider_id, str) or not provider_id.strip():  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ValueError("provider_id must be a non-empty string")
        if not isinstance(capabilities, ProviderCapabilities):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("capabilities must be a ProviderCapabilities model")
        if not isinstance(key, ResourceKey):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("key must be a ResourceKey")
        _require_bounded_key(key)
        for name, value in (
            ("factory", factory),
            ("close", close),
            ("admission", admission),
        ):
            if not callable(value):
                raise TypeError(f"{name} must be callable")

        self._provider_id = provider_id
        self._capabilities = capabilities
        self._key = key
        self._factory = factory
        self._close = close
        self._admission = admission
        # The default gate handles initialization and requests sequentially.
        self._capacity = admission if capacity is None else capacity
        self._pool: ResourcePool[ModelProvider] = ResourcePool(
            factory=self._create_provider,
            close=self._close_provider,
            capacity=self._capacity,
            max_entries=max_entries,
            initialization_timeout=initialization_timeout,
            close_timeout=close_timeout,
            retry_cooldown=retry_cooldown,
            idle_timeout=idle_timeout,
            clock=clock,
        )

    # -- provider contract ------------------------------------------------------------

    @property
    def provider_id(self) -> str:
        """Configured identity, available without activation."""
        return self._provider_id

    @property
    def capabilities(self) -> ProviderCapabilities:
        """Declared capabilities, available without activation."""
        return self._capabilities

    async def complete(self, request: ModelRequest) -> ModelResponse:
        """Delegate one completion while holding this caller's lease."""
        async with await self._acquire() as lease:
            async with self._admission():
                return await lease.value.complete(request)

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        """Delegate a supported stream; cancellation releases only this caller's lease."""
        if self._capabilities.streaming is not True:
            raise UnsupportedCapabilityError(
                "lazy provider does not declare streaming capability",
                provider_id=self._provider_id,
            )
        async with await self._acquire() as lease:
            async with self._admission():
                provider = lease.value
                if not callable(getattr(provider, "stream", None)):
                    raise UnsupportedCapabilityError(
                        "lazy provider implementation has no streaming method",
                        provider_id=self._provider_id,
                    )
                streaming_provider = cast(StreamingModelProvider, provider)
                events = streaming_provider.stream(request)
                try:
                    async for event in events:
                        yield event
                finally:
                    close_stream = getattr(events, "aclose", None)
                    if callable(close_stream):
                        await cast(Callable[[], Awaitable[None]], close_stream)()

    # -- host-owned lifecycle ---------------------------------------------------------

    async def evict_idle(self, *, now: float | None = None) -> tuple[ResourceKey, ...]:
        """Reuse the pool's idle-only, generation-checked eviction."""
        return await self._pool.evict_idle(now=now)

    async def shutdown(
        self,
        *,
        drain_timeout: float = 5.0,
        settle_timeout: float = 1.0,
    ) -> ShutdownReport:
        """Close the owned pool and return its bounded shutdown report."""
        return await self._pool.shutdown(
            drain_timeout=drain_timeout,
            settle_timeout=settle_timeout,
        )

    @property
    def closed(self) -> bool:
        """Whether host shutdown has closed admission."""
        return self._pool.closed

    def snapshot(self) -> Mapping[ResourceKey, ResourceState]:
        """Read-only diagnostic view of keyed entry states."""
        return self._pool.snapshot()

    # -- internals --------------------------------------------------------------------

    async def _acquire(self) -> ResourceLease[ModelProvider]:
        try:
            return await self._pool.acquire(self._key)
        except ResourceError:
            # Pool diagnostics may mention configuration keys; expose only a typed, generic
            # provider failure to callers and drop the cause chain.
            raise ProviderError(
                "lazy provider resource is unavailable",
                provider_id=self._provider_id,
            ) from None

    async def _create_provider(self, key: ResourceKey) -> ModelProvider:
        provider = await self._factory(key)
        if getattr(provider, "provider_id", None) != self._provider_id:
            await self._discard(provider)
            raise _ProviderIdentityMismatch()
        return provider

    async def _discard(self, provider: ModelProvider) -> None:
        """Close invalid factory output without letting details escape."""
        try:
            await self._close(provider)
        except Exception:  # noqa: BLE001 - cleanup must not mask the identity failure
            return

    async def _close_provider(self, provider: ModelProvider) -> None:
        await self._close(provider)
