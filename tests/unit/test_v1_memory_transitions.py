"""Atomic transition tests for the in-memory persistence adapter.

These are ephemeral fixture proofs only. They pin dream_build.md 12.1, 12.4 and
13.1 for memory mode: one in-process lock makes the owner check, the
compare-and-set on the run state version, the state update, the ordered event
append, the optional safe checkpoint and the idempotency receipt commit
together. Memory mode is explicitly non-durable, so these tests say nothing
about restart recovery, SQLite, or the optional Prisma/PostgreSQL service.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from yantra.core.errors import (
    InvalidStateTransitionError,
    RecordNotFoundError,
    StorageConflictError,
)
from yantra.core.events import RunStartedEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.core.states import RunState
from yantra.storage.base import SessionRecord
from yantra.storage.memory import BoundInMemoryStorage, InMemoryStorage
from yantra.storage.transitions import (
    SUPPORTED_BACKEND_SCHEMA_VERSION,
    IdempotencyConflictError,
    PersistenceTransitionError,
    PersistenceTransitionPort,
    TransitionCheckpoint,
    TransitionRequest,
    TransitionResult,
)

OCCURRED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
CHECKPOINT_DIGEST = "c" * 64


def principal(*, owner_id: UUID | None = None) -> Principal:
    owner = owner_id or uuid4()
    return Principal(
        owner_id=owner,
        tenant_id=owner,
        instance_id=uuid4(),
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


async def new_view() -> tuple[BoundInMemoryStorage, SessionRecord]:
    view = InMemoryStorage().bind_principal(principal())
    session = SessionRecord()
    await view.create_session(session)
    return view, session


def checkpoint_for(
    *, run_id: UUID, state_version: int = 1, event_cursor: int = 1
) -> TransitionCheckpoint:
    return TransitionCheckpoint(
        checkpoint_id=uuid4(),
        run_id=run_id,
        state_version=state_version,
        event_cursor=event_cursor,
        digest=CHECKPOINT_DIGEST,
        state_ref=f"artifact:sha256:{'d' * 64}",
    )


def transition(
    view: BoundInMemoryStorage,
    *,
    session_id: UUID,
    run_id: UUID,
    idempotency_key: str,
    sequence: int = 1,
    current_state: RunState = RunState.CREATED,
    next_state: RunState = RunState.READY,
    expected_version: int = 0,
    checkpoint: TransitionCheckpoint | None = None,
    event_id: UUID | None = None,
) -> TransitionRequest:
    return TransitionRequest.for_principal(
        view.principal,
        session_id=session_id,
        run_id=run_id,
        current_state=current_state,
        next_state=next_state,
        expected_version=expected_version,
        next_version=expected_version + 1,
        expected_event_sequence=sequence,
        event=RunStartedEvent(
            event_id=event_id or uuid4(),
            session_id=session_id,
            run_id=run_id,
            sequence=sequence,
            occurred_at=OCCURRED_AT,
        ),
        idempotency_key=idempotency_key,
        checkpoint=checkpoint,
    )


@pytest.mark.asyncio
async def test_memory_reports_ephemeral_atomic_transition_capabilities() -> None:
    view, _ = await new_view()

    assert isinstance(view, PersistenceTransitionPort)
    capabilities = await view.capabilities()

    assert capabilities.atomic_transitions
    assert capabilities.transitions_supported
    assert capabilities.schema_version == SUPPORTED_BACKEND_SCHEMA_VERSION
    assert not capabilities.durable
    assert not capabilities.durable_effect_journal
    assert not capabilities.distributed_leases


@pytest.mark.asyncio
async def test_transition_commits_state_event_and_checkpoint_together() -> None:
    view, session = await new_view()
    run_id = uuid4()
    safe_point = checkpoint_for(run_id=run_id, state_version=1, event_cursor=1)
    request = transition(
        view,
        session_id=session.session_id,
        run_id=run_id,
        idempotency_key="transition:create:1",
        checkpoint=safe_point,
    )

    result = await view.transition(request)

    assert not result.replayed
    assert result.state is RunState.READY
    assert result.version == 1
    assert result.event_sequence == 1
    assert result.request_digest == request.request_digest
    assert result.checkpoint_id == safe_point.checkpoint_id
    assert (await view.list_events(session.session_id, run_id=run_id)) == (request.event,)
    assert await view.get_checkpoint(session.session_id, safe_point.checkpoint_id) == safe_point


@pytest.mark.asyncio
async def test_concurrent_writers_from_one_expected_version_have_one_winner() -> None:
    view, session = await new_view()
    run_id = uuid4()
    first = transition(
        view,
        session_id=session.session_id,
        run_id=run_id,
        idempotency_key="transition:create:a",
    )
    second = transition(
        view,
        session_id=session.session_id,
        run_id=run_id,
        idempotency_key="transition:create:b",
    )

    outcomes = await asyncio.gather(
        view.transition(first), view.transition(second), return_exceptions=True
    )

    winners = [outcome for outcome in outcomes if isinstance(outcome, TransitionResult)]
    conflicts = [outcome for outcome in outcomes if isinstance(outcome, StorageConflictError)]
    assert len(winners) == 1
    assert len(conflicts) == 1
    assert len(await view.list_events(session.session_id, run_id=run_id)) == 1

    advanced = await view.transition(
        transition(
            view,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:start:1",
            sequence=2,
            current_state=RunState.READY,
            next_state=RunState.RUNNING,
            expected_version=1,
        )
    )
    assert advanced.version == 2
    assert len(await view.list_events(session.session_id, run_id=run_id)) == 2


@pytest.mark.asyncio
async def test_concurrent_duplicate_requests_commit_once_and_replay() -> None:
    view, session = await new_view()
    run_id = uuid4()
    request = transition(
        view,
        session_id=session.session_id,
        run_id=run_id,
        idempotency_key="transition:create:1",
    )

    outcomes = await asyncio.gather(
        view.transition(request), view.transition(request), return_exceptions=True
    )

    assert all(isinstance(outcome, TransitionResult) for outcome in outcomes)
    results = [outcome for outcome in outcomes if isinstance(outcome, TransitionResult)]
    assert sorted(result.replayed for result in results) == [False, True]
    assert len(await view.list_events(session.session_id, run_id=run_id)) == 1


@pytest.mark.asyncio
async def test_replay_with_same_key_and_digest_returns_one_committed_result() -> None:
    view, session = await new_view()
    run_id = uuid4()
    request = transition(
        view,
        session_id=session.session_id,
        run_id=run_id,
        idempotency_key="transition:create:1",
    )

    committed = await view.transition(request)
    replayed = await view.transition(request)

    assert replayed.replayed
    assert replayed.version == committed.version
    assert replayed.state == committed.state
    assert replayed.request_digest == committed.request_digest
    assert replayed.committed_at == committed.committed_at
    assert len(await view.list_events(session.session_id, run_id=run_id)) == 1


@pytest.mark.asyncio
async def test_reused_key_with_changed_digest_conflicts_without_a_second_event() -> None:
    view, session = await new_view()
    run_id = uuid4()
    original = transition(
        view,
        session_id=session.session_id,
        run_id=run_id,
        idempotency_key="transition:create:1",
    )
    committed = await view.transition(original)
    changed = transition(
        view,
        session_id=session.session_id,
        run_id=run_id,
        idempotency_key="transition:create:1",
        event_id=uuid4(),
    )
    assert changed.request_digest != committed.request_digest

    with pytest.raises(IdempotencyConflictError):
        await view.transition(changed)

    assert len(await view.list_events(session.session_id, run_id=run_id)) == 1
    assert (await view.transition(original)).replayed


@pytest.mark.asyncio
async def test_stale_version_conflict_leaves_state_untouched() -> None:
    view, session = await new_view()
    run_id = uuid4()
    await view.transition(
        transition(
            view,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:create:1",
        )
    )
    stale = transition(
        view,
        session_id=session.session_id,
        run_id=run_id,
        idempotency_key="transition:create:2",
    )

    with pytest.raises(StorageConflictError, match="run state conflict"):
        await view.transition(stale)

    advanced = await view.transition(
        transition(
            view,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:start:1",
            sequence=2,
            current_state=RunState.READY,
            next_state=RunState.RUNNING,
            expected_version=1,
        )
    )
    assert advanced.version == 2
    assert len(await view.list_events(session.session_id, run_id=run_id)) == 2


@pytest.mark.asyncio
async def test_claimed_state_mismatch_conflicts_before_any_commit() -> None:
    view, session = await new_view()
    run_id = uuid4()
    mismatched = transition(
        view,
        session_id=session.session_id,
        run_id=run_id,
        idempotency_key="transition:start:1",
        current_state=RunState.READY,
        next_state=RunState.RUNNING,
        expected_version=1,
    )

    with pytest.raises(StorageConflictError, match="run state conflict"):
        await view.transition(mismatched)

    genuine = await view.transition(
        transition(
            view,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:create:1",
        )
    )
    assert genuine.version == 1
    assert len(await view.list_events(session.session_id, run_id=run_id)) == 1


@pytest.mark.asyncio
async def test_undocumented_edge_is_rejected_before_reaching_the_adapter() -> None:
    view, session = await new_view()

    with pytest.raises(InvalidStateTransitionError):
        transition(
            view,
            session_id=session.session_id,
            run_id=uuid4(),
            idempotency_key="transition:invalid:1",
            sequence=2,
            current_state=RunState.READY,
            next_state=RunState.WAITING_FOR_TOOL,
            expected_version=1,
        )


@pytest.mark.asyncio
async def test_cross_owner_transition_is_not_found_and_does_not_mutate() -> None:
    owner = principal()
    storage = InMemoryStorage()
    owner_view = storage.bind_principal(owner)
    foreign_view = storage.bind_principal(principal())
    session = SessionRecord()
    await owner_view.create_session(session)
    run_id = uuid4()

    foreign_request = transition(
        foreign_view,
        session_id=session.session_id,
        run_id=run_id,
        idempotency_key="transition:create:1",
    )
    with pytest.raises(RecordNotFoundError):
        await foreign_view.transition(foreign_request)

    borrowed_request = transition(
        owner_view,
        session_id=session.session_id,
        run_id=run_id,
        idempotency_key="transition:create:1",
    )
    with pytest.raises(PersistenceTransitionError):
        await foreign_view.transition(borrowed_request)

    committed = await owner_view.transition(borrowed_request)
    assert committed.version == 1
    assert len(await owner_view.list_events(session.session_id, run_id=run_id)) == 1


@pytest.mark.asyncio
async def test_checkpoint_is_not_stored_when_the_event_sequence_conflicts() -> None:
    view, session = await new_view()
    run_id = uuid4()
    await view.transition(
        transition(
            view,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:create:1",
        )
    )
    rejected_checkpoint = checkpoint_for(run_id=run_id, state_version=2, event_cursor=3)
    out_of_order = transition(
        view,
        session_id=session.session_id,
        run_id=run_id,
        idempotency_key="transition:start:1",
        sequence=3,
        current_state=RunState.READY,
        next_state=RunState.RUNNING,
        expected_version=1,
        checkpoint=rejected_checkpoint,
    )

    with pytest.raises(StorageConflictError, match="expected event sequence 2"):
        await view.transition(out_of_order)

    with pytest.raises(RecordNotFoundError):
        await view.get_checkpoint(session.session_id, rejected_checkpoint.checkpoint_id)

    accepted = await view.transition(
        transition(
            view,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:start:2",
            sequence=2,
            current_state=RunState.READY,
            next_state=RunState.RUNNING,
            expected_version=1,
        )
    )
    assert accepted.version == 2


@pytest.mark.asyncio
async def test_duplicate_event_identity_conflicts_without_advancing_state() -> None:
    view, session = await new_view()
    run_id = uuid4()
    first_request = transition(
        view,
        session_id=session.session_id,
        run_id=run_id,
        idempotency_key="transition:create:1",
    )
    await view.transition(first_request)
    duplicate = transition(
        view,
        session_id=session.session_id,
        run_id=run_id,
        idempotency_key="transition:start:1",
        sequence=2,
        current_state=RunState.READY,
        next_state=RunState.RUNNING,
        expected_version=1,
        event_id=first_request.event.event_id,
    )

    with pytest.raises(StorageConflictError, match="already exists"):
        await view.transition(duplicate)

    accepted = await view.transition(
        transition(
            view,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:start:2",
            sequence=2,
            current_state=RunState.READY,
            next_state=RunState.RUNNING,
            expected_version=1,
        )
    )
    assert accepted.version == 2


@pytest.mark.asyncio
async def test_run_remains_bound_to_its_original_session() -> None:
    storage = InMemoryStorage()
    view = storage.bind_principal(principal())
    first_session = SessionRecord()
    second_session = SessionRecord()
    await view.create_session(first_session)
    await view.create_session(second_session)
    run_id = uuid4()
    await view.transition(
        transition(
            view,
            session_id=first_session.session_id,
            run_id=run_id,
            idempotency_key="transition:create:1",
        )
    )
    foreign_session_request = transition(
        view,
        session_id=second_session.session_id,
        run_id=run_id,
        idempotency_key="transition:create:2",
    )

    with pytest.raises(StorageConflictError, match="multiple sessions"):
        await view.transition(foreign_session_request)


@pytest.mark.asyncio
async def test_legacy_append_event_keeps_the_shared_ordering() -> None:
    view, session = await new_view()
    run_id = uuid4()
    created = RunStartedEvent(
        session_id=session.session_id,
        run_id=run_id,
        sequence=1,
        occurred_at=OCCURRED_AT,
    )
    await view.append_event(created)

    committed = await view.transition(
        transition(
            view,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:start:1",
            sequence=2,
            current_state=RunState.CREATED,
            next_state=RunState.READY,
            expected_version=0,
        )
    )

    events = await view.list_events(session.session_id, run_id=run_id)
    assert committed.event_sequence == 2
    assert events[0] == created
    assert events[1].sequence == 2
    assert len(events) == 2
