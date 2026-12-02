"""Focused tests for the local host persistence lifecycle.

The host composes exactly one storage adapter per instance and never chooses a
location on the caller's behalf. Every fixture supplies an explicit temporary
directory, so no test touches a real user data directory.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from yantra.core.errors import RecordNotFoundError
from yantra.core.events import RunCreatedEvent, RunStartedEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.core.states import RunState
from yantra.runtime import (
    DEFAULT_DATABASE_NAME,
    HostStorage,
    LocalHost,
    LocalHostClosedError,
    LocalHostConfigurationError,
    LocalPersistenceMode,
)
from yantra.runtime import host as host_module
from yantra.storage.base import SessionRecord
from yantra.storage.sqlite import SQLiteInitializationError
from yantra.storage.transitions import (
    SUPPORTED_BACKEND_SCHEMA_VERSION,
    PersistenceCapabilities,
    PersistenceCapabilityError,
    PersistenceSchemaError,
    TransitionRequest,
)

FIXED_TIME = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def _principal() -> Principal:
    owner_id = uuid4()
    return Principal(
        owner_id=owner_id,
        tenant_id=owner_id,
        instance_id=uuid4(),
        channel="test",
        policy_ref="test:none",
        trust_level=TrustLevel.STANDARD,
    )


def _created_event(session_id: Any, run_id: Any, sequence: int = 1) -> RunCreatedEvent:
    return RunCreatedEvent(
        session_id=session_id,
        run_id=run_id,
        sequence=sequence,
        occurred_at=FIXED_TIME,
        agent_id="host.test",
    )


class _FakeStorage:
    """Minimal stand-in for capability negotiation and cleanup assertions."""

    def __init__(self, capabilities: PersistenceCapabilities) -> None:
        self._capabilities = capabilities
        self.closed = False

    async def capabilities(self) -> PersistenceCapabilities:
        return self._capabilities

    async def transition(self, request: TransitionRequest) -> object:
        raise AssertionError("startup must not commit transitions")

    async def close(self) -> None:
        self.closed = True


class _BlockingFakeStorage(_FakeStorage):
    """Fake adapter whose capability negotiation never completes on its own."""

    def __init__(self, capabilities: PersistenceCapabilities) -> None:
        super().__init__(capabilities)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def capabilities(self) -> PersistenceCapabilities:
        self.started.set()
        await self.release.wait()
        return self._capabilities


class _BlockingCloseStorage(_FakeStorage):
    """Fake adapter whose close waits until the test allows it to finish."""

    def __init__(self, capabilities: PersistenceCapabilities) -> None:
        super().__init__(capabilities)
        self.closing = asyncio.Event()
        self.release_close = asyncio.Event()

    async def close(self) -> None:
        self.closing.set()
        await self.release_close.wait()
        self.closed = True


class _FakeAdapter:
    """Replacement for the SQLite adapter class used by the host module."""

    def __init__(self, storage: _FakeStorage) -> None:
        self._storage = storage
        self.opened_path: Path | None = None

    async def open(self, path: str | Path, *, principal: Principal, **options: object) -> Any:
        self.opened_path = Path(path)
        return self._storage


class _FakeMemoryStore:
    """Replacement for the in-memory store instance used by the host module."""

    storage: _FakeStorage

    def bind_principal(self, principal: Principal) -> Any:
        return self.storage


async def test_default_sqlite_host_reopens_durable_state(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    run_id = uuid4()

    host = await LocalHost.open(principal=principal, data_directory=tmp_path)
    try:
        assert host.mode is LocalPersistenceMode.SQLITE
        assert host.database_path == tmp_path / DEFAULT_DATABASE_NAME
        assert host.capabilities.durable is True
        assert host.capabilities.atomic_transitions is True
        assert host.closed is False

        await host.storage.create_session(session)
        await host.storage.append_event(_created_event(session.session_id, run_id))
    finally:
        await host.close()

    reopened = await LocalHost.open(principal=principal, data_directory=tmp_path)
    try:
        assert await reopened.storage.get_session(session.session_id) == session
        events = await reopened.storage.list_events(session.session_id)
        assert [event.event_type for event in events] == ["run.created"]

        request = TransitionRequest.for_principal(
            principal,
            session_id=session.session_id,
            run_id=run_id,
            current_state=RunState.CREATED,
            next_state=RunState.READY,
            expected_version=0,
            next_version=1,
            expected_event_sequence=2,
            event=RunStartedEvent(
                session_id=session.session_id,
                run_id=run_id,
                sequence=2,
                occurred_at=FIXED_TIME,
            ),
            idempotency_key="host:reopen:1",
        )
        result = await reopened.storage.transition(request)
        assert result.state is RunState.READY
        assert result.version == 1
        assert result.event_sequence == 2
    finally:
        await reopened.close()

    again = await LocalHost.open(principal=principal, data_directory=tmp_path)
    try:
        events = await again.storage.list_events(session.session_id)
        assert [event.event_type for event in events] == ["run.created", "run.started"]
    finally:
        await again.close()


async def test_memory_mode_is_explicitly_ephemeral() -> None:
    principal = _principal()
    session = SessionRecord()

    host = await LocalHost.open(principal=principal, mode=LocalPersistenceMode.MEMORY)
    try:
        assert host.mode is LocalPersistenceMode.MEMORY
        assert host.database_path is None
        assert host.capabilities.durable is False
        assert host.capabilities.atomic_transitions is True
        await host.storage.create_session(session)
    finally:
        await host.close()

    second = await LocalHost.open(principal=principal, mode=LocalPersistenceMode.MEMORY)
    try:
        with pytest.raises(RecordNotFoundError):
            await second.storage.get_session(session.session_id)
    finally:
        await second.close()


async def test_public_host_storage_port_is_exported(tmp_path: Path) -> None:
    host = await LocalHost.open(principal=_principal(), data_directory=tmp_path)
    try:
        storage: HostStorage = host.storage
        assert await storage.capabilities() == host.capabilities
    finally:
        await host.close()


async def test_sqlite_mode_requires_an_explicit_data_directory() -> None:
    with pytest.raises(LocalHostConfigurationError):
        await LocalHost.open(principal=_principal())


async def test_memory_mode_rejects_a_data_directory(tmp_path: Path) -> None:
    with pytest.raises(LocalHostConfigurationError):
        await LocalHost.open(
            principal=_principal(),
            mode=LocalPersistenceMode.MEMORY,
            data_directory=tmp_path,
        )


async def test_missing_data_directory_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(LocalHostConfigurationError):
        await LocalHost.open(principal=_principal(), data_directory=tmp_path / "missing")


async def test_data_directory_must_be_a_directory(tmp_path: Path) -> None:
    file_path = tmp_path / "data"
    file_path.write_text("not a directory", encoding="utf-8")
    with pytest.raises(LocalHostConfigurationError):
        await LocalHost.open(principal=_principal(), data_directory=file_path)


@pytest.mark.parametrize(
    "database_name",
    ["../escape.db", "nested/store.db", "..", "", "C:store.db", "a\\b.db"],
)
async def test_database_name_must_be_a_plain_file_name(tmp_path: Path, database_name: str) -> None:
    with pytest.raises(LocalHostConfigurationError):
        await LocalHost.open(
            principal=_principal(),
            data_directory=tmp_path,
            database_name=database_name,
        )


async def test_non_positive_capacities_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(LocalHostConfigurationError):
        await LocalHost.open(principal=_principal(), data_directory=tmp_path, writer_capacity=0)
    with pytest.raises(LocalHostConfigurationError):
        await LocalHost.open(principal=_principal(), data_directory=tmp_path, reader_pool_size=0)


async def test_broken_database_path_propagates_a_typed_failure(tmp_path: Path) -> None:
    (tmp_path / "yantra.db").mkdir()
    with pytest.raises(SQLiteInitializationError):
        await LocalHost.open(principal=_principal(), data_directory=tmp_path)


async def test_sqlite_mode_rejects_a_non_durable_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _FakeStorage(
        PersistenceCapabilities(durable=False, atomic_transitions=True, schema_version=1)
    )
    monkeypatch.setattr(host_module, "SQLiteStorage", _FakeAdapter(fake))

    with pytest.raises(PersistenceCapabilityError):
        await LocalHost.open(principal=_principal(), data_directory=tmp_path)
    assert fake.closed is True


async def test_host_rejects_a_backend_without_atomic_transitions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _FakeStorage(
        PersistenceCapabilities(durable=True, atomic_transitions=False, schema_version=1)
    )
    monkeypatch.setattr(host_module, "SQLiteStorage", _FakeAdapter(fake))

    with pytest.raises(PersistenceCapabilityError):
        await LocalHost.open(principal=_principal(), data_directory=tmp_path)
    assert fake.closed is True


async def test_host_rejects_an_unknown_backend_schema(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _FakeStorage(
        PersistenceCapabilities(
            durable=True,
            atomic_transitions=True,
            schema_version=SUPPORTED_BACKEND_SCHEMA_VERSION + 1,
        )
    )
    monkeypatch.setattr(host_module, "SQLiteStorage", _FakeAdapter(fake))

    with pytest.raises(PersistenceSchemaError):
        await LocalHost.open(principal=_principal(), data_directory=tmp_path)
    assert fake.closed is True


async def test_memory_mode_rejects_a_durable_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeStorage(
        PersistenceCapabilities(durable=True, atomic_transitions=True, schema_version=1)
    )
    store = _FakeMemoryStore()
    store.storage = fake
    monkeypatch.setattr(host_module, "InMemoryStorage", lambda: store)

    with pytest.raises(PersistenceCapabilityError):
        await LocalHost.open(principal=_principal(), mode=LocalPersistenceMode.MEMORY)


async def test_close_is_idempotent_and_reports_the_closed_state(tmp_path: Path) -> None:
    host = await LocalHost.open(principal=_principal(), data_directory=tmp_path)
    await host.close()
    assert host.closed is True
    await host.close()
    with pytest.raises(LocalHostClosedError):
        _ = host.storage


async def test_concurrent_close_calls_share_one_shutdown(tmp_path: Path) -> None:
    host = await LocalHost.open(principal=_principal(), data_directory=tmp_path)
    await asyncio.gather(host.close(), host.close(), host.close())
    assert host.closed is True


async def test_cancelled_startup_releases_the_acquired_storage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _BlockingFakeStorage(
        PersistenceCapabilities(durable=True, atomic_transitions=True, schema_version=1)
    )
    monkeypatch.setattr(host_module, "SQLiteStorage", _FakeAdapter(fake))

    task = asyncio.create_task(LocalHost.open(principal=_principal(), data_directory=tmp_path))
    await fake.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake.closed is True


async def test_cancelled_close_finishes_the_release_before_propagating(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _BlockingCloseStorage(
        PersistenceCapabilities(durable=True, atomic_transitions=True, schema_version=1)
    )
    monkeypatch.setattr(host_module, "SQLiteStorage", _FakeAdapter(fake))

    host = await LocalHost.open(principal=_principal(), data_directory=tmp_path)
    task = asyncio.create_task(host.close())
    await fake.closing.wait()
    task.cancel()
    fake.release_close.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake.closed is True
    assert host.closed is True
    await host.close()
