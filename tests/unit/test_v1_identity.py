"""Host-supplied principal contract and bound in-memory storage ownership checks."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from yantra.core.errors import RecordNotFoundError, StorageConflictError
from yantra.core.events import RunCreatedEvent, RunStartedEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.storage.base import SessionRecord
from yantra.storage.memory import InMemoryStorage


def _principal(**overrides: object) -> Principal:
    values: dict[str, object] = {
        "owner_id": uuid4(),
        "tenant_id": uuid4(),
        "instance_id": uuid4(),
        "channel": "cli",
        "policy_ref": "policy:default",
        "trust_level": TrustLevel.STANDARD,
    }
    values.update(overrides)
    return Principal.model_validate(values)


def _user_message(text: str) -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


def _assert_not_found(error: pytest.ExceptionInfo[RecordNotFoundError], session_id: UUID) -> None:
    assert error.value.code == "record_not_found"
    assert str(session_id) in error.value.message


def test_principal_is_immutable_and_rejects_unbounded_identifiers() -> None:
    principal = _principal()

    with pytest.raises(ValidationError):
        principal.owner_id = uuid4()  # type: ignore[misc]
    with pytest.raises(ValidationError):
        _principal(channel="")
    with pytest.raises(ValidationError):
        _principal(channel="x" * 129)
    with pytest.raises(ValidationError):
        _principal(policy_ref="../etc/passwd")
    with pytest.raises(ValidationError):
        _principal(trust_level="root")

    local = Principal.local_instance()
    assert local.owner_id == local.tenant_id


@pytest.mark.asyncio
async def test_bound_storage_rejects_foreign_owner_and_tenant() -> None:
    root = InMemoryStorage()
    host = _principal()
    primary = root.bind_principal(host)

    session = SessionRecord()
    await primary.create_session(session)
    message = _user_message("hello")
    await primary.append_message(session.session_id, message)
    run_id = uuid4()
    created = RunCreatedEvent(
        session_id=session.session_id, run_id=run_id, sequence=1, agent_id="test.agent"
    )
    await primary.append_event(created)

    foreign_owner = root.bind_principal(
        _principal(tenant_id=host.tenant_id, trust_level=TrustLevel.UNTRUSTED)
    )
    foreign_tenant = root.bind_principal(
        _principal(owner_id=host.owner_id, trust_level=TrustLevel.UNTRUSTED)
    )

    absent_id = uuid4()
    for view in (foreign_owner, foreign_tenant):
        with pytest.raises(RecordNotFoundError) as absent:
            await view.get_session(absent_id)
        with pytest.raises(RecordNotFoundError) as foreign:
            await view.get_session(session.session_id)
        _assert_not_found(absent, absent_id)
        _assert_not_found(foreign, session.session_id)

        with pytest.raises(RecordNotFoundError) as error:
            await view.append_message(session.session_id, _user_message("intrusion"))
        _assert_not_found(error, session.session_id)

        with pytest.raises(RecordNotFoundError) as error:
            await view.list_messages(session.session_id)
        _assert_not_found(error, session.session_id)

        with pytest.raises(RecordNotFoundError) as error:
            await view.append_event(
                RunStartedEvent(session_id=session.session_id, run_id=run_id, sequence=2)
            )
        _assert_not_found(error, session.session_id)

        with pytest.raises(RecordNotFoundError) as error:
            await view.list_events(session.session_id)
        _assert_not_found(error, session.session_id)

        with pytest.raises(StorageConflictError):
            await view.create_session(session)

    assert await primary.list_messages(session.session_id) == (message,)


@pytest.mark.asyncio
async def test_authorized_second_view_reads_and_extends_bound_session() -> None:
    root = InMemoryStorage()
    host = _principal()
    primary = root.bind_principal(host)
    session = SessionRecord()
    await primary.create_session(session)
    run_id = uuid4()
    created = RunCreatedEvent(
        session_id=session.session_id, run_id=run_id, sequence=1, agent_id="test.agent"
    )
    await primary.append_event(created)

    same_scope = root.bind_principal(
        host.model_copy(update={"instance_id": uuid4(), "channel": "desktop"})
    )
    assert await same_scope.get_session(session.session_id) == session
    assert await same_scope.list_events(session.session_id) == (created,)

    message = _user_message("from desktop")
    await same_scope.append_message(session.session_id, message)
    started = RunStartedEvent(session_id=session.session_id, run_id=run_id, sequence=2)
    await same_scope.append_event(started)

    assert await primary.list_messages(session.session_id) == (message,)
    assert await primary.list_events(session.session_id) == (created, started)
    assert await primary.list_events(session.session_id, run_id=run_id, after_sequence=1) == (
        started,
    )


@pytest.mark.asyncio
async def test_default_storage_stays_local_and_isolated() -> None:
    storage = InMemoryStorage()
    session = SessionRecord()
    await storage.create_session(session)
    message = _user_message("local")
    await storage.append_message(session.session_id, message)
    assert await storage.get_session(session.session_id) == session
    assert await storage.list_messages(session.session_id) == (message,)

    other = InMemoryStorage()
    with pytest.raises(RecordNotFoundError):
        await other.get_session(session.session_id)

    host_view = storage.bind_principal(_principal())
    with pytest.raises(RecordNotFoundError):
        await host_view.get_session(session.session_id)
