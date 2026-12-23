"""Append-only JSONL session transcripts with locking and crash recovery."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Final, cast
from uuid import UUID, uuid4

from pydantic import JsonValue

from yantra.core.errors import ConfigurationError
from yantra.core.messages import (
    Message,
    MessageRole,
    ToolCall,
    ToolResult,
    text_message,
)

SESSION_FILE_SUFFIX: Final = ".jsonl"
OUTCOME_UNKNOWN_TEXT: Final = (
    "Outcome unknown: Yantra stopped while this tool was running. "
    "Check whether it took effect before trying again."
)
NOT_RUN_TEXT: Final = "This tool did not run."
MAX_TITLE_CHARS: Final = 80


class TranscriptError(ConfigurationError):
    """A transcript could not be read or written."""

    code = "transcript_error"


class SessionLockedError(TranscriptError):
    """The session is already open in another process."""

    code = "session_locked"


class TranscriptNotFoundError(TranscriptError):
    """No transcript exists for the requested session id."""

    code = "session_not_found"


@dataclass(frozen=True, slots=True)
class SessionSummary:
    """One saved session for a workspace, newest first."""

    id: UUID
    workspace: str
    model: str | None
    created: datetime
    updated: datetime
    title: str


@dataclass(frozen=True, slots=True)
class TranscriptState:
    """Replayed state loaded from a transcript file."""

    id: UUID
    workspace: str
    model: str | None
    created: datetime
    history: tuple[Message, ...]
    pending_synthetic: tuple[Message, ...]
    last_input_tokens: int | None


def sessions_directory() -> Path:
    """Return the sessions directory, honouring ``XDG_DATA_HOME``."""
    base = os.environ.get("XDG_DATA_HOME")
    root = Path(base) if base else Path.home() / ".local" / "share"
    return root / "yantra" / "sessions"


def transcript_path(session_id: UUID) -> Path:
    """Return the transcript file path for a session id."""
    return sessions_directory() / f"{session_id}{SESSION_FILE_SUFFIX}"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _header_record(
    session_id: UUID, workspace: Path, model: str, created: datetime
) -> dict[str, JsonValue]:
    return {
        "type": "header",
        "id": str(session_id),
        "workspace": str(workspace),
        "model": model,
        "created": created.astimezone(UTC).isoformat(),
    }


def _summary_message(summary: str) -> Message:
    return text_message(MessageRole.USER, f"Summary of earlier conversation:\n{summary}")


def _read_records(path: Path) -> list[dict[str, JsonValue]]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise TranscriptNotFoundError(f"session transcript not found: {path.stem}") from None
    except OSError as exc:
        raise TranscriptError(f"cannot read transcript {path}: {exc}") from exc
    lines = [line for line in raw.splitlines() if line.strip()]
    records: list[dict[str, JsonValue]] = []
    for index, line in enumerate(lines):
        try:
            decoded: object = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            if index == len(lines) - 1:
                break
            raise TranscriptError(
                f"transcript {path.name} has a corrupt line at {index + 1}"
            ) from None
        if not isinstance(decoded, dict):
            if index == len(lines) - 1:
                break
            raise TranscriptError(f"transcript {path.name} has a non-object line at {index + 1}")
        records.append(cast(dict[str, JsonValue], decoded))
    return records


def _message_from_record(record: Mapping[str, JsonValue]) -> Message:
    raw = record.get("message")
    if not isinstance(raw, dict):
        raise TranscriptError("transcript message record is missing its message")
    try:
        return Message.model_validate(raw)
    except Exception as exc:
        raise TranscriptError(f"transcript contains an invalid message: {exc}") from exc


def _parse_dt(value: object) -> datetime:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            pass
        else:
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return datetime.now(UTC)


def _parse_uuid(value: object) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


def _parse_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _header_from_records(
    records: Sequence[Mapping[str, JsonValue]], fallback_id: UUID | None = None
) -> tuple[UUID, str, str | None, datetime]:
    if not records or records[0].get("type") != "header":
        raise TranscriptError("transcript is missing its header record")
    header = records[0]
    session_id = _parse_uuid(header.get("id")) or fallback_id
    workspace = header.get("workspace")
    model = header.get("model")
    if session_id is None or not isinstance(workspace, str):
        raise TranscriptError("transcript header is invalid")
    return (
        session_id,
        workspace,
        model if isinstance(model, str) else None,
        _parse_dt(header.get("created")),
    )


def load_transcript(session_id: UUID) -> TranscriptState:
    """Load a transcript and repair incomplete tool calls in memory."""
    path = transcript_path(session_id)
    records = _read_records(path)
    header_id, workspace, model, created = _header_from_records(records, session_id)
    history: list[Message] = []
    started: set[str] = set()
    pending: dict[str, ToolCall] = {}
    pending_synthetic: list[Message] = []
    last_input_tokens: int | None = None

    def flush(at_end: bool) -> None:
        if not pending:
            return
        for call in list(pending.values()):
            is_started = call.call_id in started
            text = OUTCOME_UNKNOWN_TEXT if is_started else NOT_RUN_TEXT
            code = "tool_outcome_unknown" if is_started else "tool_not_run"
            result = ToolResult(
                call_id=call.call_id,
                name=call.name,
                result={"error_code": code, "message": text},
                is_error=True,
            )
            message = Message(role=MessageRole.TOOL, content=(), tool_result=result)
            history.append(message)
            if at_end:
                pending_synthetic.append(message)
        pending.clear()

    for record in records[1:]:
        kind = record.get("type")
        if kind == "user":
            flush(False)
            text = record.get("text")
            if isinstance(text, str):
                history.append(text_message(MessageRole.USER, text))
        elif kind == "message":
            message = _message_from_record(record)
            if message.role is MessageRole.TOOL and message.tool_result is not None:
                pending.pop(message.tool_result.call_id, None)
                history.append(message)
            elif message.role is MessageRole.ASSISTANT:
                flush(False)
                history.append(message)
                for call in message.tool_calls:
                    pending[call.call_id] = call
            else:
                flush(False)
                history.append(message)
        elif kind == "tool_started":
            call_id = record.get("call_id")
            if isinstance(call_id, str):
                started.add(call_id)
        elif kind == "turn_finished":
            input_tokens = _parse_int(record.get("input_tokens"))
            if input_tokens is not None:
                last_input_tokens = input_tokens
        elif kind == "compaction":
            summary = record.get("summary")
            kept_raw = record.get("kept")
            if isinstance(summary, str) and isinstance(kept_raw, list):
                kept: list[Message] = []
                for item in cast(list[object], kept_raw):
                    if isinstance(item, dict):
                        kept.append(Message.model_validate(item))
                pending.clear()
                history = [_summary_message(summary), *kept]
                estimated = _parse_int(record.get("estimated_input_tokens"))
                if estimated is not None:
                    last_input_tokens = estimated
    flush(True)
    return TranscriptState(
        id=header_id,
        workspace=workspace,
        model=model,
        created=created,
        history=tuple(history),
        pending_synthetic=tuple(pending_synthetic),
        last_input_tokens=last_input_tokens,
    )


def _title_from_records(records: Sequence[Mapping[str, JsonValue]]) -> str:
    for record in records:
        if record.get("type") != "user":
            continue
        text = record.get("text")
        if isinstance(text, str) and text.strip():
            return " ".join(text.split())[:MAX_TITLE_CHARS]
    return "(untitled)"


def list_sessions(workspace: str | Path) -> list[SessionSummary]:
    """List saved sessions for a workspace, newest first."""
    directory = sessions_directory()
    if not directory.is_dir():
        return []
    target = Path(workspace).expanduser().resolve()
    summaries: list[SessionSummary] = []
    for path in directory.glob(f"*{SESSION_FILE_SUFFIX}"):
        try:
            records = _read_records(path)
            if not records:
                continue
            session_id, stored_workspace, model, created = _header_from_records(records)
        except TranscriptError:
            continue
        stored = Path(stored_workspace).expanduser()
        try:
            resolved = stored.resolve()
        except OSError:
            resolved = stored
        if resolved != target:
            continue
        updated = created
        for record in records:
            stamp = record.get("at")
            if isinstance(stamp, str):
                updated = _parse_dt(stamp)
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
        except OSError:
            mtime = updated
        if mtime > updated:
            updated = mtime
        summaries.append(
            SessionSummary(
                id=session_id,
                workspace=stored_workspace,
                model=model,
                created=created,
                updated=updated,
                title=_title_from_records(records),
            )
        )
    summaries.sort(key=lambda item: (item.updated, str(item.id)), reverse=True)
    return summaries


class TranscriptWriter:
    """Exclusive, append-only writer for one session transcript."""

    def __init__(self, session_id: UUID, fd: int) -> None:
        self._id = session_id
        self._fd = fd
        self._closed = False

    @property
    def id(self) -> UUID:
        return self._id

    @property
    def path(self) -> Path:
        return transcript_path(self._id)

    def append(self, record: Mapping[str, JsonValue]) -> None:
        if self._closed:
            raise TranscriptError("transcript is closed")
        payload = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        data = payload.encode("utf-8")
        view = memoryview(data)
        while view:
            written = os.write(self._fd, view)
            if written <= 0:
                raise TranscriptError("transcript write failed")
            view = view[written:]
        os.fsync(self._fd)

    def write_user(self, text: str) -> None:
        self.append({"type": "user", "text": text, "at": _now()})

    def write_message(self, message: Message) -> None:
        self.append(
            {
                "type": "message",
                "message": message.model_dump(mode="json"),
                "at": _now(),
            }
        )

    def write_tool_started(self, call: ToolCall) -> None:
        self.append(
            {
                "type": "tool_started",
                "call_id": call.call_id,
                "name": call.name,
                "arguments": call.arguments,
                "at": _now(),
            }
        )

    def write_turn_finished(
        self,
        *,
        ok: bool,
        reason: str,
        output: str,
        input_tokens: int | None,
        output_tokens: int | None,
        cost_usd: Decimal | None,
        error: str | None,
    ) -> None:
        self.append(
            {
                "type": "turn_finished",
                "ok": ok,
                "reason": reason,
                "output": output,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost_usd": None if cost_usd is None else str(cost_usd),
                "error": error,
                "at": _now(),
            }
        )

    def write_compaction(
        self, summary: str, kept: Sequence[Message], estimated_input_tokens: int
    ) -> None:
        self.append(
            {
                "type": "compaction",
                "summary": summary,
                "kept": [message.model_dump(mode="json") for message in kept],
                "estimated_input_tokens": estimated_input_tokens,
                "at": _now(),
            }
        )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            _unlock(self._fd)
        finally:
            os.close(self._fd)


def _ensure_directory() -> Path:
    directory = sessions_directory()
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    return directory


def _lock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise SessionLockedError("session is already open in another process") from exc
        return
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        raise SessionLockedError("session is already open in another process") from exc


def _unlock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def create_transcript(
    workspace: str | Path,
    model: str | None,
    *,
    session_id: UUID | None = None,
) -> TranscriptWriter:
    """Create a new locked transcript and write its header record."""
    directory = _ensure_directory()
    identifier = session_id or uuid4()
    path = directory / f"{identifier}{SESSION_FILE_SUFFIX}"
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    except FileExistsError:
        raise TranscriptError(f"session transcript already exists: {identifier}") from None
    except OSError as exc:
        raise TranscriptError(f"cannot create transcript {identifier}: {exc}") from exc
    try:
        os.chmod(path, 0o600)
        _lock(fd)
    except BaseException:
        os.close(fd)
        raise
    writer = TranscriptWriter(identifier, fd)
    created = datetime.now(UTC)
    writer.append(
        _header_record(identifier, Path(workspace).expanduser().resolve(), model or "", created)
    )
    return writer


def open_transcript(session_id: UUID) -> TranscriptWriter:
    """Open and exclusively lock an existing transcript for appending."""
    path = transcript_path(session_id)
    if not path.is_file():
        raise TranscriptNotFoundError(f"session transcript not found: {session_id}")
    try:
        fd = os.open(path, os.O_RDWR | os.O_APPEND)
    except OSError as exc:
        raise TranscriptError(f"cannot open transcript {session_id}: {exc}") from exc
    try:
        os.chmod(path, 0o600)
        _lock(fd)
    except BaseException:
        os.close(fd)
        raise
    return TranscriptWriter(session_id, fd)


__all__ = [
    "MAX_TITLE_CHARS",
    "NOT_RUN_TEXT",
    "OUTCOME_UNKNOWN_TEXT",
    "SessionLockedError",
    "SessionSummary",
    "TranscriptError",
    "TranscriptNotFoundError",
    "TranscriptState",
    "TranscriptWriter",
    "create_transcript",
    "list_sessions",
    "load_transcript",
    "open_transcript",
    "sessions_directory",
    "transcript_path",
]
