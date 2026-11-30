"""v1 run/task state contract tests (dream_build.md 4.2-4.3)."""

from uuid import uuid4

import pytest

from yantra.core.errors import InvalidStateTransitionError, StorageConflictError
from yantra.core.states import (
    TERMINAL_STATES,
    RunState,
    RunStateRecord,
    is_terminal_state,
    transition_state,
)


def state_record(state: RunState = RunState.CREATED, *, version: int = 0) -> RunStateRecord:
    return RunStateRecord(
        run_id=uuid4(),
        session_id=uuid4(),
        agent_id="test.agent",
        state=state,
        version=version,
    )


V1_TERMINALS = (
    RunState.COMPLETED,
    RunState.FAILED,
    RunState.CANCELLED,
    RunState.BUDGET_EXHAUSTED,
    RunState.DEADLINE_EXCEEDED,
    RunState.OUTCOME_UNKNOWN,
)


@pytest.mark.parametrize("terminal", V1_TERMINALS)
def test_v1_terminal_states_reject_every_outgoing_transition(terminal: RunState) -> None:
    record = state_record(terminal)
    assert is_terminal_state(terminal)
    for target in RunState:
        with pytest.raises(InvalidStateTransitionError):
            transition_state(record, target)


def test_all_nonterminal_states_are_settleable_by_cancel_or_expiry() -> None:
    nonterminals = [state for state in RunState if state not in TERMINAL_STATES]
    assert nonterminals, "expected nonterminal states"
    for start in nonterminals:
        for target in (
            RunState.CANCELLED,
            RunState.DEADLINE_EXCEEDED,
            RunState.OUTCOME_UNKNOWN,
        ):
            transition_state(state_record(start), target)


def test_admission_wait_and_resource_blocked_cycle() -> None:
    record = state_record()
    for target in (
        RunState.READY,
        RunState.RESOURCE_BLOCKED,
        RunState.READY,
        RunState.RUNNING,
    ):
        record = transition_state(record, target)
    assert record.state == RunState.RUNNING
    assert record.version == 4


@pytest.mark.parametrize(
    ("start", "target"),
    [
        (RunState.WAITING_FOR_MODEL, RunState.READY),
        (RunState.WAITING_FOR_TOOL, RunState.READY),
        (RunState.WAITING_FOR_APPROVAL, RunState.READY),
        (RunState.WAITING_FOR_CHILDREN, RunState.READY),
        (RunState.WAITING_FOR_RETRY, RunState.READY),
        (RunState.WAITING_FOR_MODEL, RunState.WAITING_FOR_RETRY),
        (RunState.WAITING_FOR_TOOL, RunState.WAITING_FOR_RETRY),
        (RunState.WAITING_FOR_RETRY, RunState.FAILED),
        (RunState.RUNNING, RunState.WAITING_FOR_CHILDREN),
        (RunState.RUNNING, RunState.WAITING_FOR_RETRY),
        (RunState.RUNNING, RunState.BUDGET_EXHAUSTED),
        (RunState.RUNNING, RunState.OUTCOME_UNKNOWN),
        (RunState.WAITING_FOR_MODEL, RunState.OUTCOME_UNKNOWN),
        (RunState.WAITING_FOR_TOOL, RunState.OUTCOME_UNKNOWN),
        (RunState.RESOURCE_BLOCKED, RunState.DEADLINE_EXCEEDED),
    ],
)
def test_v1_wait_join_retry_and_settlement_transitions(start: RunState, target: RunState) -> None:
    record = transition_state(state_record(start), target)
    assert record.state == target


@pytest.mark.parametrize(
    ("start", "target"),
    [
        (RunState.READY, RunState.WAITING_FOR_MODEL),
        (RunState.RESOURCE_BLOCKED, RunState.RUNNING),
        (RunState.WAITING_FOR_CHILDREN, RunState.RUNNING),
        (RunState.WAITING_FOR_RETRY, RunState.RUNNING),
        (RunState.CREATED, RunState.RUNNING),
        (RunState.COMPLETED, RunState.READY),
        (RunState.BUDGET_EXHAUSTED, RunState.READY),
        (RunState.OUTCOME_UNKNOWN, RunState.RUNNING),
    ],
)
def test_v1_invalid_transitions_are_rejected(start: RunState, target: RunState) -> None:
    with pytest.raises(InvalidStateTransitionError):
        transition_state(state_record(start), target)


def test_expected_version_must_match_record_version() -> None:
    record = state_record(RunState.READY, version=3)
    with pytest.raises(StorageConflictError):
        transition_state(record, RunState.RUNNING, expected_version=2)

    advanced = transition_state(record, RunState.RUNNING, expected_version=3)
    assert advanced.version == 4


def test_transition_version_increments_without_expected_version() -> None:
    record = transition_state(state_record(RunState.READY), RunState.RUNNING)
    assert record.version == 1


def test_legacy_serialized_states_still_parse() -> None:
    assert RunState("queued") is RunState.QUEUED
    assert RunState("suspended") is RunState.SUSPENDED
    record = RunStateRecord(
        run_id=uuid4(),
        session_id=uuid4(),
        agent_id="test.agent",
        state="queued",  # type: ignore[arg-type] - legacy serialized payload
    )
    assert record.state == RunState.QUEUED


def test_legacy_transitions_remain_valid() -> None:
    record = state_record()
    for target in (
        RunState.QUEUED,
        RunState.RUNNING,
        RunState.WAITING_FOR_MODEL,
        RunState.RUNNING,
        RunState.SUSPENDED,
        RunState.QUEUED,
        RunState.RUNNING,
        RunState.COMPLETED,
    ):
        record = transition_state(record, target)
    assert record.state == RunState.COMPLETED
    assert record.version == 8


def test_legacy_waiting_states_still_accept_legacy_resume() -> None:
    for start, target in (
        (RunState.WAITING_FOR_MODEL, RunState.RUNNING),
        (RunState.WAITING_FOR_TOOL, RunState.RUNNING),
        (RunState.WAITING_FOR_APPROVAL, RunState.QUEUED),
        (RunState.SUSPENDED, RunState.QUEUED),
    ):
        assert transition_state(state_record(start), target).state == target
