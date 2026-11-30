"""Keyed lazy resource lifecycle for optional, late-bound YANTRA components.

The pool implements the single-flight keyed factory plus lease contract described by the
approved specification (§2.4/§2.6): one initialization per immutable key, reference-counted
leases, idle-only generation-checked eviction, and bounded shutdown. It owns no imports beyond
the standard library and never imports an optional component.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from enum import StrEnum
from types import TracebackType
from typing import Any, Generic, TypeVar, cast

from yantra.core.errors import YantraError

T = TypeVar("T")

DEFAULT_MAX_ENTRIES = 32
DEFAULT_INITIALIZATION_TIMEOUT = 30.0
DEFAULT_CLOSE_TIMEOUT = 10.0
DEFAULT_RETRY_COOLDOWN = 5.0
DEFAULT_IDLE_TIMEOUT = 300.0
DEFAULT_DRAIN_TIMEOUT = 5.0
DEFAULT_SETTLE_TIMEOUT = 1.0

__all__ = [
    "DEFAULT_CLOSE_TIMEOUT",
    "DEFAULT_DRAIN_TIMEOUT",
    "DEFAULT_IDLE_TIMEOUT",
    "DEFAULT_INITIALIZATION_TIMEOUT",
    "DEFAULT_MAX_ENTRIES",
    "DEFAULT_RETRY_COOLDOWN",
    "DEFAULT_SETTLE_TIMEOUT",
    "ResourceCapacityError",
    "ResourceClosedError",
    "ResourceError",
    "ResourceInitializationError",
    "ResourceKey",
    "ResourceLease",
    "ResourcePool",
    "ResourceShutdownError",
    "ResourceState",
    "ShutdownReport",
]


def _validate_duration(name: str, value: float, *, positive: bool) -> None:
    """Reject non-finite or out-of-range lifecycle durations.

    The bound must be enforceable before the event loop starts the operation; infinity and NaN
    would silently defeat ``asyncio.timeout``, so they are configuration errors.
    """

    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:  # pragma: no cover - defensive
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite")
    if positive:
        if numeric <= 0:
            raise ValueError(f"{name} must be positive")
    elif numeric < 0:
        raise ValueError(f"{name} must not be negative")


class ResourceError(YantraError):
    """Base class for lazy resource lifecycle failures."""

    code = "resource_error"


class ResourceClosedError(ResourceError):
    """The pool has closed admission and refuses new acquisitions."""

    code = "resource_closed"

    def __init__(self, message: str = "resource pool is closed") -> None:
        super().__init__(message)


class ResourceCapacityError(ResourceError):
    """The bounded pool already holds the maximum number of entries."""

    code = "resource_capacity_exhausted"

    def __init__(self, message: str = "resource pool entry capacity exhausted") -> None:
        super().__init__(message)


class ResourceInitializationError(ResourceError):
    """A keyed factory failed, timed out, or is cooling down after a failure."""

    code = "resource_initialization_failed"

    def __init__(
        self,
        message: str,
        *,
        key: ResourceKey,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.key = key
        self.retry_after = retry_after


class ResourceShutdownError(ResourceError):
    """Initialization was cancelled because the pool shut down."""

    code = "resource_shutdown"

    def __init__(self, message: str = "resource pool shut down during initialization") -> None:
        super().__init__(message)


class ResourceState(StrEnum):
    """Lifecycle state of one keyed resource entry."""

    UNINITIALIZED = "uninitialized"
    INITIALIZING = "initializing"
    READY = "ready"
    DRAINING = "draining"
    CLOSED = "closed"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ResourceKey:
    """Immutable identity of one lazily created resource.

    Account, trust domain, transport and configuration version must all match before a cached
    resource may be reused; any change resolves to a distinct entry.
    """

    account_ref: str
    trust_domain: str
    transport: str
    config_version: str

    def __post_init__(self) -> None:
        for name in ("account_ref", "trust_domain", "transport", "config_version"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"resource key {name} must be a non-empty string")


@dataclass(frozen=True, slots=True)
class ShutdownReport:
    """Outcome of a bounded pool shutdown."""

    closed: tuple[ResourceKey, ...] = ()
    unresolved: tuple[ResourceKey, ...] = ()
    cancelled_initializations: int = 0
    cleanup_failures: tuple[ResourceKey, ...] = ()


@dataclass(slots=True)
class _Entry:
    key: ResourceKey
    state: ResourceState = ResourceState.UNINITIALIZED
    generation: int = 0
    leases: int = 0
    waiters: int = 0
    resource: object | None = None
    ready: asyncio.Future[object] | None = None
    task: asyncio.Task[None] | None = None
    idle_since: float | None = None
    retry_at: float | None = None
    failure: ResourceError | None = None


class ResourceLease(Generic[T]):  # noqa: UP046 - T is used at runtime by cast() in the pool
    """Reference-counted claim on one initialized resource.

    ``release`` is idempotent and cancellation-safe; it never affects another caller's lease.
    """

    __slots__ = ("_entry", "_pool", "_released", "_value", "generation", "key")

    def __init__(
        self,
        pool: ResourcePool[T],
        entry: _Entry,
        value: T,
        generation: int,
    ) -> None:
        self._pool = pool
        self._entry = entry
        self._value = value
        self._released = False
        self.key = entry.key
        self.generation = generation

    @property
    def value(self) -> T:
        return self._value

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        # Same-module lease/pool pair; the release hook is intentionally not public API.
        await self._pool._release(self._entry)  # pyright: ignore[reportPrivateUsage]

    async def __aenter__(self) -> ResourceLease[T]:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.release()


class ResourcePool(Generic[T]):  # noqa: UP046 - T is used at runtime by cast()
    """Bounded single-flight pool of keyed lazy resources.

    The factory is trusted host code and receives the immutable key. Before creation it must
    acquire initialization capacity through the injected async context manager; the capacity is
    released as soon as creation settles, on success or failure. No pool lock is held across
    factory or close awaits.
    """

    def __init__(
        self,
        *,
        factory: Callable[[ResourceKey], Awaitable[T]],
        close: Callable[[T], Awaitable[None]],
        capacity: Callable[[], AbstractAsyncContextManager[None]],
        max_entries: int = DEFAULT_MAX_ENTRIES,
        initialization_timeout: float = DEFAULT_INITIALIZATION_TIMEOUT,
        close_timeout: float = DEFAULT_CLOSE_TIMEOUT,
        retry_cooldown: float = DEFAULT_RETRY_COOLDOWN,
        idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        _validate_duration("initialization_timeout", initialization_timeout, positive=True)
        _validate_duration("close_timeout", close_timeout, positive=True)
        _validate_duration("retry_cooldown", retry_cooldown, positive=False)
        if idle_timeout is not None:
            _validate_duration("idle_timeout", idle_timeout, positive=False)

        self._factory = factory
        self._close = close
        self._capacity = capacity
        self._max_entries = max_entries
        self._initialization_timeout = initialization_timeout
        self._close_timeout = close_timeout
        self._retry_cooldown = retry_cooldown
        self._idle_timeout = idle_timeout
        self._clock = clock
        self._condition = asyncio.Condition()
        self._entries: dict[ResourceKey, _Entry] = {}
        self._closed = False
        self._generation = 0
        self._report: ShutdownReport | None = None
        self._shutdown_task: asyncio.Task[ShutdownReport] | None = None
        # Closers that outlive their deadline stay referenced here until they actually settle.
        self._close_tasks: set[asyncio.Task[bool]] = set()
        self._closing_keys: set[ResourceKey] = set()

    # -- inspection -------------------------------------------------------------------

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def closed(self) -> bool:
        return self._closed

    def snapshot(self) -> Mapping[ResourceKey, ResourceState]:
        """Read-only copy of entry states; intended for diagnostics and tests."""
        return {key: entry.state for key, entry in self._entries.items()}

    # -- acquisition ------------------------------------------------------------------

    async def acquire(self, key: ResourceKey) -> ResourceLease[T]:
        """Return a lease for ``key``, initializing at most once per concurrent caller set.

        Each waiter bounds its own wait by ``initialization_timeout`` so a trusted initializer
        that swallows cancellation cannot suspend callers indefinitely. A timed-out waiter
        abandons its generation: the initializer is cancelled once, the entry stays reserved until
        it actually settles, and a late resource is closed exactly once before the key can be
        initialized again.
        """
        while True:
            future: asyncio.Future[object] | None = None
            settling: asyncio.Task[None] | None = None
            entry: _Entry | None = None
            generation = 0

            async with self._condition:
                if self._closed:
                    raise ResourceClosedError()
                if key in self._closing_keys:
                    raise ResourceCapacityError("resource key is still closing")
                entry = self._entries.get(key)
                if entry is None:
                    if len(self._entries.keys() | self._closing_keys) >= self._max_entries:
                        raise ResourceCapacityError()
                    entry = _Entry(key=key)
                    self._entries[key] = entry

                if entry.state is ResourceState.READY and entry.resource is not None:
                    entry.leases += 1
                    entry.idle_since = None
                    return ResourceLease(self, entry, cast(T, entry.resource), entry.generation)

                if entry.state is ResourceState.INITIALIZING:
                    future = entry.ready
                    generation = entry.generation
                    entry.waiters += 1
                elif (
                    entry.state is ResourceState.FAILED
                    and entry.task is not None
                    and not entry.task.done()
                ):
                    # An abandoned initializer may still be settling. Reserve the entry instead of
                    # multiplying cancellation-resistant work per key.
                    settling = entry.task
                    entry.waiters += 1
                else:
                    if entry.state is ResourceState.FAILED:
                        retry_at = entry.retry_at
                        now = self._clock()
                        if retry_at is not None and now < retry_at:
                            raise ResourceInitializationError(
                                "resource initialization is cooling down after a failure",
                                key=key,
                                retry_after=retry_at - now,
                            )
                    self._generation += 1
                    entry.generation = self._generation
                    entry.state = ResourceState.INITIALIZING
                    entry.failure = None
                    entry.retry_at = None
                    entry.idle_since = None
                    loop = asyncio.get_running_loop()
                    created: asyncio.Future[object] = loop.create_future()
                    entry.ready = created
                    future = created
                    generation = entry.generation
                    entry.waiters += 1
                    entry.task = asyncio.create_task(self._initialize(entry))

            assert entry is not None

            if settling is not None:
                try:
                    async with asyncio.timeout(self._initialization_timeout):
                        await asyncio.shield(settling)
                except TimeoutError:
                    await self._drop_waiter(entry)
                    raise ResourceInitializationError(
                        "resource initialization is still settling",
                        key=key,
                        retry_after=self._retry_cooldown,
                    ) from None
                except BaseException:
                    await self._drop_waiter(entry)
                    raise
                await self._drop_waiter(entry)
                continue

            if future is None:  # pragma: no cover - shutdown raced this admission
                await self._drop_waiter(entry)
                raise ResourceShutdownError()

            try:
                async with asyncio.timeout(self._initialization_timeout):
                    value = await asyncio.shield(future)
            except TimeoutError:
                await self._abandon_initialization(key, entry, generation)
                raise ResourceInitializationError(
                    "resource initialization timed out",
                    key=key,
                    retry_after=self._retry_cooldown,
                ) from None
            except BaseException:
                await self._drop_waiter(entry)
                raise

            async with self._condition:
                entry.waiters = max(0, entry.waiters - 1)
                self._condition.notify_all()
                if self._closed:
                    raise ResourceShutdownError()
                if not self._still_ready(key, entry, generation):
                    raise ResourceInitializationError(
                        "resource entry was replaced during initialization",
                        key=key,
                    )
                entry.leases += 1
                entry.idle_since = None
                return ResourceLease(self, entry, cast(T, value), generation)

    async def _drop_waiter(self, entry: _Entry) -> None:
        async with self._condition:
            entry.waiters = max(0, entry.waiters - 1)
            self._condition.notify_all()

    async def _abandon_initialization(
        self, key: ResourceKey, entry: _Entry, generation: int
    ) -> None:
        """Fail one timed-out generation without starting or cancelling extra work twice.

        The entry is marked ``FAILED`` immediately so new acquisitions cannot start a second
        factory, but ``entry.task`` is deliberately retained until the initializer actually
        settles. ``_publish`` closes any late resource exactly once and then releases the
        reservation.
        """
        error = ResourceInitializationError(
            "resource initialization timed out",
            key=key,
            retry_after=self._retry_cooldown,
        )
        task: asyncio.Task[None] | None = None
        ready: asyncio.Future[object] | None = None
        async with self._condition:
            if (
                self._entries.get(key) is entry
                and entry.generation == generation
                and entry.state is ResourceState.INITIALIZING
            ):
                entry.state = ResourceState.FAILED
                entry.retry_at = self._clock() + self._retry_cooldown
                entry.failure = error
                task = entry.task
                ready = entry.ready
                entry.ready = None
            entry.waiters = max(0, entry.waiters - 1)
            self._condition.notify_all()
        if ready is not None and not ready.done():
            ready.set_exception(error)
        if task is not None and not task.done():
            task.cancel()

    def _still_ready(self, key: ResourceKey, entry: _Entry, generation: int) -> bool:
        return (
            self._entries.get(key) is entry
            and entry.state is ResourceState.READY
            and entry.generation == generation
            and entry.resource is not None
        )

    # -- release and eviction ---------------------------------------------------------

    async def _release(self, entry: _Entry) -> None:
        """Release one lease without losing the decrement if the caller is cancelled.

        The actual bookkeeping runs in a shielded task, so cancelling ``release`` still lowers
        the refcount exactly once and a shutdown drain can proceed.
        """
        worker = asyncio.create_task(self._release_once(entry))
        await asyncio.shield(worker)

    async def _release_once(self, entry: _Entry) -> None:
        close_value: object | None = None
        async with self._condition:
            if entry.leases > 0:
                entry.leases -= 1
            if entry.leases == 0:
                entry.idle_since = self._clock()
                if entry.state is ResourceState.DRAINING and entry.resource is not None:
                    close_value = entry.resource
                    entry.resource = None
                    entry.state = ResourceState.CLOSED
                    self._entries.pop(entry.key, None)
            self._condition.notify_all()
        if close_value is not None:
            await self._close_bounded(entry.key, close_value)

    async def evict_idle(self, *, now: float | None = None) -> tuple[ResourceKey, ...]:
        """Close ready entries with zero leases and zero waiters whose idle timeout expired.

        The entry generation is captured under the pool lock and re-checked before closing; a
        lease handed out for another generation is never closed here.
        """
        if self._idle_timeout is None:
            return ()
        current = self._clock() if now is None else now
        candidates: list[tuple[_Entry, int, object]] = []
        async with self._condition:
            if self._closed:
                return ()
            for entry in list(self._entries.values()):
                if (
                    entry.state is ResourceState.READY
                    and entry.leases == 0
                    and entry.waiters == 0
                    and entry.resource is not None
                    and entry.idle_since is not None
                    and current - entry.idle_since >= self._idle_timeout
                ):
                    resource = entry.resource
                    entry.resource = None
                    entry.state = ResourceState.DRAINING
                    self._entries.pop(entry.key, None)
                    candidates.append((entry, entry.generation, resource))

        closers: list[tuple[ResourceKey, asyncio.Task[bool]]] = []
        for entry, generation, resource in candidates:
            if entry.generation == generation:
                entry.state = ResourceState.CLOSED
                closers.append((entry.key, self._start_close(entry.key, resource)))
        evicted: list[ResourceKey] = []
        for key, task in closers:
            if await self._wait_for_close(task):
                evicted.append(key)
        return tuple(evicted)

    # -- shutdown ---------------------------------------------------------------------

    async def shutdown(
        self,
        *,
        drain_timeout: float = DEFAULT_DRAIN_TIMEOUT,
        settle_timeout: float = DEFAULT_SETTLE_TIMEOUT,
    ) -> ShutdownReport:
        """Deny admission, cancel pending initialization, drain leases and close children.

        Entries still leased after ``drain_timeout`` are reported as unresolved; their resource is
        closed when the final lease is released. Initialization that resists cancellation is
        reported as unresolved and its late resource is closed as soon as it settles.

        Concurrent callers share one shutdown task and one report. Cancelling a caller detaches it
        but does not abort cleanup, so the remaining callers still receive the settled report.
        """
        _validate_duration("drain_timeout", drain_timeout, positive=False)
        _validate_duration("settle_timeout", settle_timeout, positive=False)
        if self._report is not None:
            return self._report
        task = self._shutdown_task
        if task is None:
            # Close admission synchronously so no acquisition slips in before the task first runs.
            self._closed = True
            task = asyncio.create_task(self._shutdown(drain_timeout, settle_timeout))
            self._shutdown_task = task
            task.add_done_callback(_consume_task_result)
        return await asyncio.shield(task)

    async def _shutdown(self, drain_timeout: float, settle_timeout: float) -> ShutdownReport:
        cancelled: list[asyncio.Task[None]] = []
        pending_keys: list[ResourceKey] = []
        settling: list[asyncio.Task[None]] = []
        settling_keys: list[ResourceKey] = []
        async with self._condition:
            self._closed = True
            for entry in list(self._entries.values()):
                if entry.state is ResourceState.INITIALIZING:
                    ready = entry.ready
                    entry.ready = None
                    entry.state = ResourceState.DRAINING
                    if entry.task is not None:
                        entry.task.cancel()
                        cancelled.append(entry.task)
                        pending_keys.append(entry.key)
                    if ready is not None and not ready.done():
                        ready.set_exception(ResourceShutdownError())
                elif (
                    entry.state is ResourceState.FAILED
                    and entry.task is not None
                    and not entry.task.done()
                ):
                    # Already abandoned and cancelled once; do not cancel resistant work again.
                    settling.append(entry.task)
                    settling_keys.append(entry.key)
            self._condition.notify_all()

        try:
            async with asyncio.timeout(drain_timeout):
                async with self._condition:
                    while any(entry.leases > 0 for entry in self._entries.values()):
                        await self._condition.wait()
        except TimeoutError:
            pass

        unresolved: list[ResourceKey] = []
        awaitable = cancelled + settling
        awaitable_keys = pending_keys + settling_keys
        if awaitable:
            done, still_pending = await asyncio.wait(awaitable, timeout=settle_timeout)
            for task in done:
                _consume_task_result(task)
            for task in still_pending:
                task.add_done_callback(_consume_task_result)
            settled = {id(task) for task in done}
            for task, key in zip(awaitable, awaitable_keys, strict=True):
                if id(task) not in settled:
                    unresolved.append(key)

        closed: list[ResourceKey] = []
        failures: list[ResourceKey] = []
        closable: list[tuple[ResourceKey, object]] = []
        async with self._condition:
            for entry in list(self._entries.values()):
                if entry.leases > 0:
                    unresolved.append(entry.key)
                    if entry.state is ResourceState.READY:
                        entry.state = ResourceState.DRAINING
                    continue
                resource = entry.resource
                entry.resource = None
                entry.state = ResourceState.CLOSED
                self._entries.pop(entry.key, None)
                if resource is not None:
                    closable.append((entry.key, resource))

        for key, resource in closable:
            if await self._close_bounded(key, resource):
                closed.append(key)
            else:
                failures.append(key)

        report = ShutdownReport(
            closed=tuple(closed),
            unresolved=tuple(dict.fromkeys([*unresolved, *self._closing_keys])),
            cancelled_initializations=len(cancelled),
            cleanup_failures=tuple(failures),
        )
        self._report = report
        return report

    # -- initialization ---------------------------------------------------------------

    async def _initialize(self, entry: _Entry) -> None:
        resource: T | None = None
        try:
            async with asyncio.timeout(self._initialization_timeout):
                async with self._capacity():
                    resource = await self._factory(entry.key)
        except asyncio.CancelledError:
            if self._closed:
                error: ResourceError = ResourceShutdownError(
                    "resource initialization cancelled during shutdown"
                )
            else:
                error = ResourceInitializationError(
                    "resource initialization was cancelled",
                    key=entry.key,
                    retry_after=self._retry_cooldown,
                )
            await self._settle_failure(entry, error)
            raise
        except TimeoutError:
            await self._settle_failure(
                entry,
                ResourceInitializationError(
                    "resource initialization timed out",
                    key=entry.key,
                    retry_after=self._retry_cooldown,
                ),
            )
            return
        except Exception as exc:
            await self._settle_failure(
                entry,
                ResourceInitializationError(
                    f"resource initialization failed with {type(exc).__name__}",
                    key=entry.key,
                    retry_after=self._retry_cooldown,
                ),
            )
            return
        await self._publish(entry, resource)

    async def _settle_failure(self, entry: _Entry, error: ResourceError) -> None:
        async with self._condition:
            ready = entry.ready
            entry.ready = None
            if entry.state is ResourceState.INITIALIZING:
                entry.state = ResourceState.FAILED
                entry.retry_at = self._clock() + self._retry_cooldown
                entry.failure = error
            if entry.task is asyncio.current_task():
                entry.task = None
            self._condition.notify_all()
        if ready is not None and not ready.done():
            ready.set_exception(error)

    async def _publish(self, entry: _Entry, resource: T) -> None:
        task = asyncio.current_task()
        cancelled = task is not None and task.cancelling() > 0
        ready: asyncio.Future[object] | None
        publish = False
        async with self._condition:
            ready = entry.ready
            entry.ready = None
            if entry.state is ResourceState.INITIALIZING:
                if cancelled or self._closed:
                    entry.state = ResourceState.FAILED
                    entry.retry_at = self._clock() + self._retry_cooldown
                else:
                    entry.state = ResourceState.READY
                    entry.resource = resource
                    entry.idle_since = self._clock()
                    publish = True
                    if entry.task is task:
                        entry.task = None
            self._condition.notify_all()

        if publish:
            if ready is not None and not ready.done():
                ready.set_result(resource)
            return

        # The entry stopped accepting users (shutdown or waiter timeout): never leak the late
        # resource, and keep the reservation until this exactly-once close attempt returns.
        try:
            await self._close_bounded(entry.key, resource)
        finally:
            async with self._condition:
                if entry.task is task:
                    entry.task = None
                self._condition.notify_all()
            if ready is not None and not ready.done():
                ready.set_exception(
                    ResourceShutdownError()
                    if self._closed
                    else ResourceInitializationError(
                        "resource initialization was abandoned",
                        key=entry.key,
                        retry_after=self._retry_cooldown,
                    )
                )

    async def _close_bounded(self, key: ResourceKey, resource: object) -> bool:
        return await self._wait_for_close(self._start_close(key, resource))

    def _start_close(self, key: ResourceKey, resource: object) -> asyncio.Task[bool]:
        # Run the closer in its own task so a cancellation-resistant close cannot extend the
        # advertised deadline. The task stays referenced until it settles, and the deadline never
        # cancels it, so cleanup continues safely in the background.
        self._closing_keys.add(key)
        task = asyncio.create_task(self._run_close(key, resource))
        self._close_tasks.add(task)
        task.add_done_callback(self._close_tasks.discard)
        return task

    async def _wait_for_close(self, task: asyncio.Task[bool]) -> bool:
        try:
            async with asyncio.timeout(self._close_timeout):
                return await asyncio.shield(task)
        except TimeoutError:
            return False
        except asyncio.CancelledError:
            raise
        except BaseException:  # pragma: no cover - defensive, closer failures are False
            return False

    async def _run_close(self, key: ResourceKey, resource: object) -> bool:
        try:
            await self._close(cast(T, resource))
        except BaseException:  # pragma: no cover - a failed closer is reported as False
            return False
        finally:
            self._closing_keys.discard(key)
        return True


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    try:
        task.exception()
    except BaseException:  # pragma: no cover - defensive, consumes stored exceptions
        return
