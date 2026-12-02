"""Focused tests for the host-only safe-checkpoint boundary (§3.2, 12.4, 13.1).

Each durable case drives the real host, commits one bound transition and reads
it back through the principal-bound checkpoint lookup. Memory and SQLite run
through the same assertions; evidence failures use small injected readers so
the refusal point is exact.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from yantra.core.errors import RecordNotFoundError, StorageConflictError
from yantra.core.events import RunStartedEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.core.serialization import canonical_json_dumps
from yantra.core.states import RunState
from yantra.runtime.checkpoint_boundary import (
    CheckpointBoundaryMismatchError,
    CheckpointEvidenceError,
    CheckpointScopeDeniedError,
    CheckpointStoragePort,
    CheckpointUnsafeBoundaryError,
    SafeBoundaryExpectation,
    SafeBoundaryFacts,
    SafeCheckpointBoundary,
)
from yantra.runtime.host import LocalHost, LocalPersistenceMode
from yantra.runtime.recovery import SAFE_CHECKPOINT_SCHEMA_VERSION, RetainedCheckpoint
from yantra.storage.base import SessionRecord
from yantra.storage.transitions import TransitionCheckpoint, TransitionRequest

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
OWNER_ID = UUID("11111111-1111-4111-8111-111111111111")
TENANT_ID = UUID("22222222-2222-4222-8222-222222222222")
SESSION_ID = UUID("33333333-3333-4333-8333-333333333333")
RUN_ID = UUID("44444444-4444-4444-8444-444444444444")
TASK_ID = UUID("55555555-5555-4555-8555-555555555555")
CHECKPOINT_ID = UUID("66666666-6666-4666-8666-666666666666")
OTHER_CHECKPOINT_ID = UUID("77777777-7777-4777-8777-777777777777")
STATE_REF = "artifact:sha256:" + "f" * 64
OTHER_STATE_REF = "artifact:sha256:" + "e" * 64

BACKENDS = pytest.mark.parametrize(
    "mode",
    [LocalPersistenceMode.MEMORY, LocalPersistenceMode.SQLITE],
    ids=["memory", "sqlite"],
)


def _principal(*, owner_id: UUID = OWNER_ID, tenant_id: UUID = TENANT_ID) -> Principal:
    return Principal(
        owner_id=owner_id,
        tenant_id=tenant_id,
        instance_id=uuid4(),
        channel="test",
        policy_ref="test:none",
        trust_level=TrustLevel.STANDARD,
    )


def _retained(**updates: Any) -> RetainedCheckpoint:
    document: dict[str, Any] = {
        "checkpoint_id": CHECKPOINT_ID,
        "owner_id": OWNER_ID,
        "tenant_id": TENANT_ID,
        "session_id": SESSION_ID,
        "run_id": RUN_ID,
        "task_id": TASK_ID,
        "state": RunState.READY.value,
        "state_version": 1,
        "event_cursor": 1,
        "definition_id": "agent:demo",
        "definition_digest": "b" * 64,
        "policy_ref": "policy:default",
        "policy_digest": "c" * 64,
        "authority_epoch": 1,
        "state_ref": STATE_REF,
        "committed_at": NOW.isoformat(),
    }
    document.update(updates)
    return RetainedCheckpoint.model_validate(document)


def _payload(retained: RetainedCheckpoint) -> str:
    return canonical_json_dumps(
        retained.canonical_document(), schema_version=SAFE_CHECKPOINT_SCHEMA_VERSION
    )


def _expectation(retained: RetainedCheckpoint) -> SafeBoundaryExpectation:
    return SafeBoundaryExpectation.from_retained(retained)


def _facts(retained: RetainedCheckpoint, **updates: Any) -> SafeBoundaryFacts:
    base = SafeBoundaryFacts(
        expectation=_expectation(retained),
        protected_state_committed=True,
        pending_external_attempts=0,
        model_stream_open=False,
    )
    return base.model_copy(update=updates) if updates else base


def _request(
    principal: Principal,
    *,
    sequence: int = 1,
    idempotency_key: str = "transition:run:1",
    checkpoint: TransitionCheckpoint | None = None,
) -> TransitionRequest:
    return TransitionRequest.for_principal(
        principal,
        session_id=SESSION_ID,
        run_id=RUN_ID,
        current_state=RunState.CREATED,
        next_state=RunState.READY,
        expected_version=0,
        next_version=1,
        expected_event_sequence=sequence,
        event=RunStartedEvent(
            session_id=SESSION_ID,
            run_id=RUN_ID,
            sequence=sequence,
            occurred_at=NOW,
        ),
        idempotency_key=idempotency_key,
        checkpoint=checkpoint,
    )


class _Reader:
    """Trusted reader stand-in returning one fixed canonical document."""

    def __init__(self, payload: str | bytes) -> None:
        self._payload = payload
        self.calls: list[tuple[UUID, str]] = []

    async def read_retained_metadata(self, *, checkpoint_id: UUID, state_ref: str) -> str | bytes:
        self.calls.append((checkpoint_id, state_ref))
        return self._payload


class _MissingReader:
    async def read_retained_metadata(self, *, checkpoint_id: UUID, state_ref: str) -> str | bytes:
        raise KeyError("retained metadata is gone")


class _WrongTypeReader:
    async def read_retained_metadata(self, *, checkpoint_id: UUID, state_ref: str) -> str | bytes:
        return cast("str | bytes", {"not": "a canonical document"})


def _checkpoints(host: LocalHost) -> CheckpointStoragePort:
    """Expose the host's principal-bound checkpoint lookup for assertions."""
    return cast(CheckpointStoragePort, host.storage)


@asynccontextmanager
async def _open_host(mode: LocalPersistenceMode, tmp_path: Path) -> AsyncGenerator[LocalHost, None]:
    if mode is LocalPersistenceMode.MEMORY:
        host = await LocalHost.open(principal=_principal(), mode=mode)
    else:
        host = await LocalHost.open(principal=_principal(), data_directory=tmp_path)
    await host.storage.create_session(SessionRecord(session_id=SESSION_ID))
    try:
        yield host
    finally:
        await host.close()


@BACKENDS
async def test_bound_commit_and_reload_share_one_scope(
    mode: LocalPersistenceMode, tmp_path: Path
) -> None:
    async with _open_host(mode, tmp_path) as host:
        retained = _retained()
        reader = _Reader(_payload(retained))
        boundary = SafeCheckpointBoundary.from_host(host, reader=reader)
        request = _request(host.principal)

        bound = boundary.bind_transition(request, retained=retained, facts=_facts(retained))
        assert bound.checkpoint == TransitionCheckpoint(
            checkpoint_id=CHECKPOINT_ID,
            run_id=RUN_ID,
            state_version=1,
            event_cursor=1,
            digest=retained.metadata_digest,
            state_ref=STATE_REF,
        )
        assert bound.request_digest != request.request_digest

        result = await boundary.commit(request, retained=retained, facts=_facts(retained))
        assert result.checkpoint_id == CHECKPOINT_ID
        assert result.request_digest == bound.request_digest

        persisted = await _checkpoints(host).get_checkpoint(SESSION_ID, CHECKPOINT_ID)
        assert persisted == bound.checkpoint
        events = await host.storage.list_events(SESSION_ID, run_id=RUN_ID)
        assert [event.sequence for event in events] == [1]

        reloaded = await boundary.reload(_expectation(retained))
        assert reloaded == retained
        assert reader.calls == [(CHECKPOINT_ID, STATE_REF)]

        # An attached checkpoint never weakens the run-version compare-and-set.
        orphan = _retained(checkpoint_id=OTHER_CHECKPOINT_ID, event_cursor=2)
        with pytest.raises(StorageConflictError):
            await boundary.commit(
                _request(host.principal, sequence=2, idempotency_key="transition:run:2"),
                retained=orphan,
                facts=_facts(orphan),
            )
        with pytest.raises(RecordNotFoundError):
            await _checkpoints(host).get_checkpoint(SESSION_ID, OTHER_CHECKPOINT_ID)
        assert [event.sequence for event in await host.storage.list_events(SESSION_ID)] == [1]


async def test_reload_after_sqlite_reopen_returns_identical_metadata(tmp_path: Path) -> None:
    principal = _principal()
    retained = _retained()
    host = await LocalHost.open(principal=principal, data_directory=tmp_path)
    await host.storage.create_session(SessionRecord(session_id=SESSION_ID))
    try:
        boundary = SafeCheckpointBoundary.from_host(host, reader=_Reader(_payload(retained)))
        await boundary.commit(_request(principal), retained=retained, facts=_facts(retained))
    finally:
        await host.close()

    reopened = await LocalHost.open(principal=principal, data_directory=tmp_path)
    try:
        boundary = SafeCheckpointBoundary.from_host(reopened, reader=_Reader(_payload(retained)))
        assert await boundary.reload(_expectation(retained)) == retained
    finally:
        await reopened.close()


async def test_bind_refuses_foreign_and_mismatched_boundaries(tmp_path: Path) -> None:
    async with _open_host(LocalPersistenceMode.MEMORY, tmp_path) as host:
        retained = _retained()
        boundary = SafeCheckpointBoundary.from_host(host, reader=_Reader(_payload(retained)))
        request = _request(host.principal)

        foreign = _retained(owner_id=uuid4())
        with pytest.raises(CheckpointScopeDeniedError):
            boundary.bind_transition(request, retained=foreign, facts=_facts(foreign))

        other_session = _retained(session_id=uuid4())
        with pytest.raises(CheckpointScopeDeniedError):
            boundary.bind_transition(request, retained=other_session, facts=_facts(other_session))

        other_run = _retained(run_id=uuid4())
        with pytest.raises(CheckpointScopeDeniedError):
            boundary.bind_transition(request, retained=other_run, facts=_facts(other_run))

        wrong_state = _retained(state=RunState.WAITING_FOR_TOOL.value)
        with pytest.raises(CheckpointBoundaryMismatchError):
            boundary.bind_transition(request, retained=wrong_state, facts=_facts(wrong_state))

        wrong_version = _retained(state_version=2)
        with pytest.raises(CheckpointBoundaryMismatchError):
            boundary.bind_transition(request, retained=wrong_version, facts=_facts(wrong_version))

        wrong_cursor = _retained(event_cursor=2)
        with pytest.raises(CheckpointBoundaryMismatchError):
            boundary.bind_transition(request, retained=wrong_cursor, facts=_facts(wrong_cursor))

        for expectation_change in (
            {"metadata_digest": "d" * 64},
            {"state_ref": OTHER_STATE_REF},
            {"state_version": 2},
            {"event_cursor": 2},
            {"state": RunState.WAITING_FOR_TOOL},
        ):
            mismatched_facts = _facts(
                retained,
                expectation=_expectation(retained).model_copy(update=expectation_change),
            )
            with pytest.raises(CheckpointBoundaryMismatchError):
                boundary.bind_transition(request, retained=retained, facts=mismatched_facts)

        missing_locator = _retained(state_ref=None)
        with pytest.raises(CheckpointUnsafeBoundaryError):
            _expectation(missing_locator)

        for unsafe in (
            {"protected_state_committed": False},
            {"pending_external_attempts": 1},
            {"model_stream_open": True},
        ):
            with pytest.raises(CheckpointUnsafeBoundaryError):
                boundary.bind_transition(
                    request, retained=retained, facts=_facts(retained, **unsafe)
                )

        attached = _request(
            host.principal,
            checkpoint=TransitionCheckpoint(
                checkpoint_id=OTHER_CHECKPOINT_ID,
                run_id=RUN_ID,
                state_version=1,
                event_cursor=1,
                digest="a" * 64,
                state_ref=STATE_REF,
            ),
        )
        with pytest.raises(CheckpointBoundaryMismatchError):
            boundary.bind_transition(attached, retained=retained, facts=_facts(retained))

        # A terminal state can never be retained as a resume boundary.
        with pytest.raises(ValidationError):
            _retained(state=RunState.COMPLETED.value)


async def test_reload_refuses_any_mismatched_expectation(tmp_path: Path) -> None:
    async with _open_host(LocalPersistenceMode.MEMORY, tmp_path) as host:
        retained = _retained()
        boundary = SafeCheckpointBoundary.from_host(host, reader=_Reader(_payload(retained)))
        await boundary.commit(_request(host.principal), retained=retained, facts=_facts(retained))
        expectation = _expectation(retained)

        for change in (
            {"state_version": 2},
            {"event_cursor": 2},
            {"state": RunState.WAITING_FOR_TOOL},
            {"state_ref": OTHER_STATE_REF},
            {"metadata_digest": "d" * 64},
        ):
            with pytest.raises(CheckpointBoundaryMismatchError):
                await boundary.reload(expectation.model_copy(update=change))

        with pytest.raises(RecordNotFoundError):
            await boundary.reload(
                expectation.model_copy(update={"checkpoint_id": OTHER_CHECKPOINT_ID})
            )
        with pytest.raises(RecordNotFoundError):
            await boundary.reload(expectation.model_copy(update={"session_id": uuid4()}))

        other_principal = _principal(owner_id=uuid4(), tenant_id=uuid4())
        foreign_boundary = SafeCheckpointBoundary(
            principal=other_principal,
            storage=_checkpoints(host),
            reader=_Reader(_payload(retained)),
        )
        with pytest.raises(CheckpointScopeDeniedError):
            await foreign_boundary.reload(expectation)


async def test_reload_fails_closed_on_missing_or_corrupt_evidence(tmp_path: Path) -> None:
    async with _open_host(LocalPersistenceMode.MEMORY, tmp_path) as host:
        retained = _retained()
        await SafeCheckpointBoundary.from_host(host, reader=_Reader(_payload(retained))).commit(
            _request(host.principal), retained=retained, facts=_facts(retained)
        )
        expectation = _expectation(retained)

        def boundary_with(reader: Any) -> SafeCheckpointBoundary:
            return SafeCheckpointBoundary.from_host(host, reader=reader)

        with pytest.raises(CheckpointEvidenceError):
            await boundary_with(_MissingReader()).reload(expectation)
        with pytest.raises(CheckpointEvidenceError):
            await boundary_with(_Reader(b"")).reload(expectation)
        with pytest.raises(CheckpointEvidenceError):
            await boundary_with(_Reader(b"{not canonical json")).reload(expectation)
        with pytest.raises(CheckpointEvidenceError):
            await boundary_with(_Reader(b"[]")).reload(expectation)
        with pytest.raises(CheckpointEvidenceError):
            await boundary_with(_WrongTypeReader()).reload(expectation)

        tampered = _retained(task_id=uuid4())
        with pytest.raises(CheckpointEvidenceError):
            await boundary_with(_Reader(_payload(tampered))).reload(expectation)

        foreign = _retained(owner_id=uuid4())
        with pytest.raises(CheckpointEvidenceError):
            await boundary_with(_Reader(_payload(foreign))).reload(expectation)


async def test_reload_writes_nothing_and_never_reopens_a_run(tmp_path: Path) -> None:
    async with _open_host(LocalPersistenceMode.MEMORY, tmp_path) as host:
        retained = _retained()
        boundary = SafeCheckpointBoundary.from_host(host, reader=_Reader(_payload(retained)))
        await boundary.commit(_request(host.principal), retained=retained, facts=_facts(retained))
        events_before = await host.storage.list_events(SESSION_ID, run_id=RUN_ID)

        assert await boundary.reload(_expectation(retained)) == retained
        assert await host.storage.list_events(SESSION_ID, run_id=RUN_ID) == events_before

        # Reload grants no execution authority: the committed version still wins
        # every compare-and-set and the original run is not restarted.
        with pytest.raises(StorageConflictError):
            await host.storage.transition(
                _request(host.principal, idempotency_key="transition:run:replay")
            )

        # No boundary reference can describe an uncommitted version.
        with pytest.raises(ValidationError):
            _expectation(_retained(state_version=0))
