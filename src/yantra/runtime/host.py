"""Composition root for the local runtime host and its persistence lifecycle.

The host owns exactly one storage adapter for one trusted principal. SQLite is
the default durable backend and must be given an explicit data directory; the
in-memory backend is only selected by an explicit ``LocalPersistenceMode.MEMORY``
request. There is no process-global host, no implicit home-directory write and
no downgrade from a failed durable open to ephemeral state.

Startup performs capability negotiation before the host is returned. A backend
that cannot commit atomic domain transitions, or that contradicts the requested
mode, fails closed with a typed persistence error after the acquired adapter is
released. Durable effect support is an explicit host option that pairs a trusted
authority source with a measured emergency reserve; without it the journal
surface is unreachable and fails closed. Event sourcing inside the run loop,
external effect dispatch and the optional remote backend remain separate
concerns.

See ``docs/architecture/local-host-persistence.md`` for the public contract.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Any, Final, Protocol, runtime_checkable

from yantra.core.errors import ConfigurationError, StorageError
from yantra.core.identity import Principal
from yantra.storage.base import Storage
from yantra.storage.memory import InMemoryStorage
from yantra.storage.sqlite import (
    DEFAULT_READER_POOL_SIZE,
    DEFAULT_WRITER_CAPACITY,
    SQLiteReserveConfig,
    SQLiteStorage,
)
from yantra.storage.sqlite_effects import EffectAuthoritySource, SQLiteEffectJournal
from yantra.storage.transitions import (
    PersistenceCapabilities,
    PersistenceCapabilityError,
    PersistenceTransitionPort,
)

# File name used when the host is given a data directory but no explicit name.
DEFAULT_DATABASE_NAME: Final = "yantra.db"

# A bounded plain file name; separators, drive letters and traversal are denied.
_DATABASE_NAME_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_StorageRelease = Callable[[], Coroutine[Any, Any, None]]


class LocalHostConfigurationError(ConfigurationError):
    """The local host was asked to compose an incoherent configuration."""

    code = "local_host_configuration_error"


class LocalHostClosedError(StorageError):
    """The host's storage was already released by ``close``."""

    code = "local_host_closed"


class LocalHostEffectUnavailableError(LocalHostConfigurationError):
    """Durable effect support was not configured for this host."""

    code = "local_host_effect_unavailable"


class LocalPersistenceMode(StrEnum):
    """Explicit persistence selection for one local host instance."""

    SQLITE = "sqlite"
    MEMORY = "memory"


@dataclass(frozen=True, slots=True)
class LocalHostEffectConfig:
    """Host-owned pairing of a trusted authority source and emergency reserve.

    The host constructs this from its own objects; both members are live
    Python capabilities rather than strings, numbers or mappings. No agent,
    model or transport parameter can express or parse one, so consequential
    effect support cannot be requested through model-visible configuration.

    ``authority`` supplies the trusted clock, policy version and authority
    epoch sampled inside each effect write. ``reserve`` is the measured
    same-volume emergency reserve that gates new consequential work. Selecting
    one without the other is refused; there is no partially configured mode.
    """

    authority: EffectAuthoritySource
    reserve: SQLiteReserveConfig

    def __post_init__(self) -> None:
        if not isinstance(self.reserve, SQLiteReserveConfig):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise LocalHostConfigurationError(
                "durable effect support requires a SQLiteReserveConfig reserve"
            )
        if not callable(getattr(self.authority, "sample", None)):
            raise LocalHostConfigurationError(
                "durable effect support requires an authority source with sample()"
            )


class LocalHostEffectSupport:
    """Trusted host seam for one principal-bound durable effect journal.

    ``journal`` stays reachable for settlement and pre-dispatch proof after
    reserve pressure makes :meth:`capability` report
    ``durable_effect_journal=False``: settlement runs on the reserved critical
    writer lane, which the host does not disable. Only new consequential work
    must consult the live capability. Access to this seam is granted once at
    ``LocalHost.open`` and never depends on a per-operation argument.
    """

    __slots__ = ("_journal", "_storage")

    def __init__(self, journal: SQLiteEffectJournal, storage: HostStorage) -> None:
        self._journal = journal
        self._storage = storage

    @property
    def journal(self) -> SQLiteEffectJournal:
        """Return the owner-bound journal; never gated on current capability."""
        return self._journal

    async def capability(self) -> PersistenceCapabilities:
        """Return the backend's live guarantees, not the startup snapshot."""
        return await self._storage.capabilities()


@runtime_checkable
class HostStorage(Storage, PersistenceTransitionPort, Protocol):
    """Public storage surface exposed by a local host.

    Embedding code depends on this port instead of importing an internal
    adapter. Every implementation is bound to the host-supplied principal and
    reports its own guarantees through :meth:`capabilities`.
    """


class LocalHost:
    """One composed local runtime host.

    Construct with :meth:`open`; the host owns the acquired storage until
    :meth:`close` runs. Closing is idempotent and releases the durable writer
    before returning, including when the caller is cancelled.
    """

    def __init__(
        self,
        *,
        principal: Principal,
        mode: LocalPersistenceMode,
        storage: HostStorage,
        capabilities: PersistenceCapabilities,
        database_path: Path | None,
        release: _StorageRelease,
        effects: LocalHostEffectSupport | None = None,
    ) -> None:
        self._principal = principal
        self._mode = mode
        self._storage = storage
        self._capabilities = capabilities
        self._database_path = database_path
        self._effects = effects
        self._release: _StorageRelease | None = release
        self._closed = False
        self._close_lock = asyncio.Lock()

    @classmethod
    async def open(
        cls,
        *,
        principal: Principal,
        mode: LocalPersistenceMode = LocalPersistenceMode.SQLITE,
        data_directory: str | os.PathLike[str] | None = None,
        database_name: str = DEFAULT_DATABASE_NAME,
        writer_capacity: int = DEFAULT_WRITER_CAPACITY,
        reader_pool_size: int = DEFAULT_READER_POOL_SIZE,
        allow_rollback_journal: bool = False,
        effects: LocalHostEffectConfig | None = None,
    ) -> LocalHost:
        """Acquire one storage adapter and negotiate its capabilities.

        SQLite mode requires an existing, explicit ``data_directory``; the
        database file is ``data_directory / database_name``. Memory mode
        rejects a data directory so ephemeral state cannot be requested by
        accident. Any failure after acquisition releases the adapter before the
        original exception propagates, so a failed durable open never leaves a
        writer running or silently becomes memory mode.

        ``effects`` is the host-owned pairing of a trusted authority source and
        a measured emergency reserve. It is off by default: without it the host
        exposes ordinary storage only, and any effect-journal operation fails
        closed. It is rejected for memory mode, and SQLite startup fails closed
        unless the adapter reports a durable effect journal with the reserve
        currently verified. Model and transport parameters have no way to
        express this option.
        """
        resolved_mode = _resolve_mode(mode)
        if effects is not None and resolved_mode is LocalPersistenceMode.MEMORY:
            raise LocalHostEffectUnavailableError(
                "memory mode cannot provide a durable effect journal"
            )
        storage, release, database_path, journal = await _acquire(
            resolved_mode,
            principal=principal,
            data_directory=data_directory,
            database_name=database_name,
            writer_capacity=writer_capacity,
            reader_pool_size=reader_pool_size,
            allow_rollback_journal=allow_rollback_journal,
            effects=effects,
        )
        try:
            capabilities = await storage.capabilities()
            _require_compatible_capabilities(resolved_mode, capabilities)
            effect_support: LocalHostEffectSupport | None = None
            if effects is not None:
                _require_effect_support(capabilities)
                effect_support = LocalHostEffectSupport(
                    journal=_require_journal(journal), storage=storage
                )
        except BaseException:
            await _release_after_failed_startup(release)
            raise
        return cls(
            principal=principal,
            mode=resolved_mode,
            storage=storage,
            capabilities=capabilities,
            database_path=database_path,
            release=release,
            effects=effect_support,
        )

    @property
    def principal(self) -> Principal:
        """Return the trusted principal every storage operation is bound to."""
        return self._principal

    @property
    def mode(self) -> LocalPersistenceMode:
        """Return the explicitly selected persistence mode."""
        return self._mode

    @property
    def storage(self) -> HostStorage:
        """Return the storage port or raise once the host is closed."""
        if self._closed:
            raise LocalHostClosedError("local host storage is closed")
        return self._storage

    @property
    def capabilities(self) -> PersistenceCapabilities:
        """Return the guarantees negotiated at startup.

        This is a startup snapshot. A host that selected effect support must
        use :meth:`LocalHostEffectSupport.capability` before admitting new
        consequential work, because reserve pressure can withdraw the effect
        guarantee without failing ordinary storage.
        """
        return self._capabilities

    @property
    def effects(self) -> LocalHostEffectSupport:
        """Return the trusted effect seam or raise when it was not configured.

        Access is decided once at ``open``. It is deliberately not re-gated on
        the live capability, so settlement and pre-dispatch proof remain
        reachable after reserve pressure stops new effect admission.
        """
        if self._closed:
            raise LocalHostClosedError("local host storage is closed")
        if self._effects is None:
            raise LocalHostEffectUnavailableError(
                "this host was opened without a durable effect configuration"
            )
        return self._effects

    @property
    def database_path(self) -> Path | None:
        """Return the durable database file, or ``None`` in memory mode."""
        return self._database_path

    @property
    def closed(self) -> bool:
        """Whether ``close`` has begun releasing the host's storage."""
        return self._closed

    async def close(self) -> None:
        """Release the acquired storage exactly once.

        Repeated and concurrent calls return without error. A cancellation
        delivered while closing is re-raised only after the underlying release
        completes, so the caller never abandons ownership of an open writer.
        """
        async with self._close_lock:
            release = self._release
            if release is None:
                return
            self._release = None
            self._closed = True
            await _close_owned(release)

    async def __aenter__(self) -> LocalHost:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()


def _resolve_mode(mode: LocalPersistenceMode) -> LocalPersistenceMode:
    """Return a validated mode, rejecting values outside the public enum."""
    try:
        return LocalPersistenceMode(mode)
    except ValueError as exc:
        raise LocalHostConfigurationError("unsupported local persistence mode") from exc


async def _acquire(
    mode: LocalPersistenceMode,
    *,
    principal: Principal,
    data_directory: str | os.PathLike[str] | None,
    database_name: str,
    writer_capacity: int,
    reader_pool_size: int,
    allow_rollback_journal: bool,
    effects: LocalHostEffectConfig | None,
) -> tuple[HostStorage, _StorageRelease, Path | None, SQLiteEffectJournal | None]:
    """Acquire the adapter for the selected mode without negotiating it."""
    if mode is LocalPersistenceMode.MEMORY:
        if data_directory is not None:
            raise LocalHostConfigurationError("memory mode does not accept a data directory")
        if effects is not None:
            raise LocalHostEffectUnavailableError(
                "memory mode cannot provide a durable effect journal"
            )
        view: HostStorage = InMemoryStorage().bind_principal(principal)
        return view, _release_nothing, None, None

    database_path = _database_path_for(data_directory, database_name)
    _validate_capacity(writer_capacity, "writer_capacity")
    _validate_capacity(reader_pool_size, "reader_pool_size")
    durable = await SQLiteStorage.open(
        database_path,
        principal=principal,
        writer_capacity=writer_capacity,
        reader_pool_size=reader_pool_size,
        allow_rollback_journal=allow_rollback_journal,
        emergency_reserve=effects.reserve if effects is not None else None,
        effect_authority=effects.authority if effects is not None else None,
    )
    journal = durable.effect_journal if effects is not None else None
    return durable, durable.close, database_path, journal


def _database_path_for(data_directory: str | os.PathLike[str] | None, database_name: str) -> Path:
    """Validate the explicit data location and return the database file path."""
    if data_directory is None:
        raise LocalHostConfigurationError("sqlite mode requires an explicit data directory")
    if _DATABASE_NAME_PATTERN.fullmatch(database_name) is None:
        raise LocalHostConfigurationError(
            "database_name must be a plain file name using letters, digits, '.', '_' or '-'"
        )
    directory = Path(data_directory)
    if not directory.exists():
        raise LocalHostConfigurationError("data directory does not exist")
    if not directory.is_dir():
        raise LocalHostConfigurationError("data directory is not a directory")
    return directory / database_name


def _validate_capacity(value: int, name: str) -> None:
    """Reject a non-positive bounded capacity before opening the adapter."""
    if value < 1:
        raise LocalHostConfigurationError(f"{name} must be at least 1")


def _require_compatible_capabilities(
    mode: LocalPersistenceMode, capabilities: PersistenceCapabilities
) -> None:
    """Fail closed when the backend contradicts the requested mode."""
    capabilities.require_transition_support()
    if mode is LocalPersistenceMode.SQLITE and not capabilities.durable:
        raise PersistenceCapabilityError("sqlite mode requires a durable backend")
    if mode is LocalPersistenceMode.MEMORY and capabilities.durable:
        raise PersistenceCapabilityError("memory mode must not report a durable backend")


def _require_effect_support(capabilities: PersistenceCapabilities) -> None:
    """Fail closed unless the backend proves durable effect support now."""
    if not capabilities.durable:
        raise PersistenceCapabilityError("durable effect support requires a durable backend")
    if not capabilities.durable_effect_journal:
        raise PersistenceCapabilityError(
            "durable effect support requires a verified emergency reserve and trusted authority"
        )


def _require_journal(journal: SQLiteEffectJournal | None) -> SQLiteEffectJournal:
    """Return the composed journal or fail closed if selection missed it."""
    if journal is None:
        raise PersistenceCapabilityError("durable effect journal was not composed")
    return journal


async def _release_nothing() -> None:
    """Memory mode owns no external resource to release."""


async def _release_after_failed_startup(release: _StorageRelease) -> None:
    """Release an acquisition without masking the startup failure."""
    shutdown = asyncio.create_task(release())
    while not shutdown.done():
        try:
            await asyncio.shield(shutdown)
        except asyncio.CancelledError:
            # The caller is already unwinding, but ownership still requires a
            # completed release before the failure is allowed to propagate.
            continue
        except BaseException:
            break
    if shutdown.done() and not shutdown.cancelled():
        shutdown.exception()


async def _close_owned(release: _StorageRelease) -> None:
    """Complete the release, then re-raise close failure or cancellation."""
    shutdown = asyncio.create_task(release())
    cancellation: asyncio.CancelledError | None = None
    while not shutdown.done():
        try:
            await asyncio.shield(shutdown)
        except asyncio.CancelledError as exc:
            cancellation = exc
        except Exception:
            break
    if cancellation is not None:
        raise cancellation
    if shutdown.cancelled():
        raise LocalHostClosedError("storage close was cancelled before it completed")
    error = shutdown.exception()
    if error is not None:
        raise error


__all__ = [
    "DEFAULT_DATABASE_NAME",
    "HostStorage",
    "LocalHost",
    "LocalHostClosedError",
    "LocalHostConfigurationError",
    "LocalHostEffectConfig",
    "LocalHostEffectSupport",
    "LocalHostEffectUnavailableError",
    "LocalPersistenceMode",
]
