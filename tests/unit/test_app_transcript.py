"""Append-only transcript storage, locking, listing and crash repair."""

from __future__ import annotations

import time
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import JsonValue

from yantra.app.transcript import (
    NOT_RUN_TEXT,
    OUTCOME_UNKNOWN_TEXT,
    SessionLockedError,
    TranscriptError,
    create_transcript,
    list_sessions,
    load_transcript,
    open_transcript,
    sessions_directory,
    transcript_path,
)
from yantra.core.messages import (
    Message,
    MessageRole,
    TextContent,
    ToolCall,
    ToolResult,
)


@pytest.fixture(autouse=True)
def isolated_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_home = tmp_path / "data-home"
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    return data_home


def _assistant_call(call_id: str, name: str, arguments: dict[str, JsonValue]) -> Message:
    return Message(
        role=MessageRole.ASSISTANT,
        content=(TextContent(text="calling tool"),),
        tool_calls=(ToolCall(call_id=call_id, name=name, arguments=arguments),),
    )


def _tool_result(call_id: str, name: str, output: str) -> Message:
    return Message(
        role=MessageRole.TOOL,
        content=(),
        tool_result=ToolResult(
            call_id=call_id, name=name, result={"output": output}, is_error=False
        ),
    )


def test_transcript_permissions_records_and_torn_last_line(
    tmp_path: Path, isolated_data: Path
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    writer = create_transcript(workspace, "mock/model")
    session_id = writer.id
    directory = sessions_directory()
    path = transcript_path(session_id)
    assert (directory.stat().st_mode & 0o777) == 0o700
    assert (path.stat().st_mode & 0o777) == 0o600
    writer.write_user("first question")
    writer.write_message(
        Message(role=MessageRole.ASSISTANT, content=(TextContent(text="first answer"),))
    )
    writer.close()

    state = load_transcript(session_id)
    assert state.id == session_id
    assert [message.role for message in state.history] == [
        MessageRole.USER,
        MessageRole.ASSISTANT,
    ]
    assert state.history[0].content == (TextContent(text="first question"),)

    with path.open("ab") as handle:
        handle.write(b'{"type":"user","text":"torn')
    state = load_transcript(session_id)
    assert len(state.history) == 2


def test_corrupt_middle_line_is_an_error(tmp_path: Path, isolated_data: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    writer = create_transcript(workspace, "mock/model")
    session_id = writer.id
    writer.write_user("one")
    writer.close()
    path = transcript_path(session_id)
    with path.open("ab") as handle:
        handle.write(b"not json\n")
        handle.write(b'{"type":"user","text":"two","at":"2026-01-01T00:00:00+00:00"}\n')
    with pytest.raises(TranscriptError):
        load_transcript(session_id)


def test_second_process_cannot_open_locked_session(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    writer = create_transcript(workspace, "mock/model")
    try:
        with pytest.raises(SessionLockedError):
            open_transcript(writer.id)
        writer.close()
        reopened = open_transcript(writer.id)
        reopened.close()
    finally:
        writer.close()


def test_crash_after_tool_started_gives_unknown_result(tmp_path: Path, isolated_data: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    writer = create_transcript(workspace, "mock/model")
    session_id = writer.id
    call = ToolCall(call_id="c1", name="write", arguments={"path": "a.txt"})
    writer.write_user("write a file")
    writer.write_message(Message(role=MessageRole.ASSISTANT, content=(), tool_calls=(call,)))
    writer.write_tool_started(call)
    writer.close()

    state = load_transcript(session_id)
    assert len(state.history) == 3
    repaired = state.history[-1]
    assert repaired.role is MessageRole.TOOL
    assert repaired.tool_result is not None
    assert repaired.tool_result.is_error is True
    assert repaired.tool_result.call_id == "c1"
    assert isinstance(repaired.tool_result.result, dict)
    assert repaired.tool_result.result["message"] == OUTCOME_UNKNOWN_TEXT
    assert len(state.pending_synthetic) == 1


def test_unstarted_tool_call_gets_did_not_run_result(tmp_path: Path, isolated_data: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    writer = create_transcript(workspace, "mock/model")
    session_id = writer.id
    writer.write_user("write a file")
    writer.write_message(_assistant_call("c1", "write", {"path": "a.txt"}))
    writer.close()

    state = load_transcript(session_id)
    repaired = state.history[-1]
    assert repaired.tool_result is not None
    assert isinstance(repaired.tool_result.result, dict)
    assert repaired.tool_result.result["message"] == NOT_RUN_TEXT


def test_completed_tool_call_is_not_synthesized(tmp_path: Path, isolated_data: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    writer = create_transcript(workspace, "mock/model")
    writer.write_user("write a file")
    writer.write_message(_assistant_call("c1", "write", {"path": "a.txt"}))
    writer.write_message(_tool_result("c1", "write", "ok"))
    writer.close()

    state = load_transcript(writer.id)
    assert len(state.history) == 3
    assert state.pending_synthetic == ()
    assert state.history[-1].tool_result is not None
    assert state.history[-1].tool_result.result == {"output": "ok"}


def test_list_sessions_newest_first_with_title_and_workspace_filter(
    tmp_path: Path, isolated_data: Path
) -> None:
    workspace = tmp_path / "repo"
    other = tmp_path / "other"
    workspace.mkdir()
    other.mkdir()
    first = create_transcript(workspace, "mock/one")
    first.write_user("A" * 120)
    first.close()
    time.sleep(0.01)
    second = create_transcript(workspace, "mock/two")
    second.write_user("  second   journey\nwith spaces  ")
    second.close()
    third = create_transcript(other, "mock/three")
    third.write_user("other workspace")
    third.close()

    sessions = list_sessions(workspace)
    assert [item.id for item in sessions] == [second.id, first.id]
    assert len(sessions[0].title) <= 80
    assert sessions[0].title == "second journey with spaces"
    assert sessions[1].title == "A" * 80
    assert sessions[0].model == "mock/two"


def test_compaction_record_replaces_prefix_and_preserves_pairs(
    tmp_path: Path, isolated_data: Path
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    writer = create_transcript(workspace, "mock/model")
    keep_assistant = _assistant_call("c2", "write", {"path": "b.txt"})
    keep_tool = _tool_result("c2", "write", "ok")
    writer.write_user("old")
    writer.write_message(
        Message(role=MessageRole.ASSISTANT, content=(TextContent(text="old answer"),))
    )
    writer.write_compaction("OLD SUMMARY", [keep_assistant, keep_tool], 42)
    writer.close()

    state = load_transcript(writer.id)
    assert state.history[0].role is MessageRole.USER
    assert state.history[0].content == (
        TextContent(text="Summary of earlier conversation:\nOLD SUMMARY"),
    )
    assert [message.role for message in state.history[1:]] == [
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
    ]
    assert state.history[-1].tool_result is not None
    assert state.last_input_tokens == 42


def test_missing_transcript_is_reported(tmp_path: Path) -> None:
    with pytest.raises(TranscriptError):
        load_transcript(uuid4())
