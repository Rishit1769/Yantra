"""Bounded, indexed, owner-scoped history windows over the SQLite message log.

Implements only the storage read that bounded context assembly needs for
dream_build §§7.1-7.4: one already-authorized chronological window of messages,
selected through the existing ``messages_session_order`` index with an explicit
message-count and payload-byte bound. It is a private module: nothing here is
wired into the runtime, the storage protocol or a tool surface, and the
established whole-session :meth:`SQLiteStorage.list_messages` API is unchanged.

Guarantees:

* the session is re-checked against the supplied ``Principal`` owner and tenant
  inside one short read transaction, so a foreign or absent session raises
  ``RecordNotFoundError`` exactly like a missing one;
* rows are ordered by the stored ``ordinal`` (append order), never by a
  reconstructed timestamp, and pagination uses a stable ``ordinal > cursor``
  predicate that the session/ordinal index can serve;
* each SQL page is bounded by a ``LIMIT`` and iterated lazily, never fetched as
  a whole page of payloads; the SQL projection replaces a payload larger than
  the window byte bound with ``NULL`` so an unreturnable value never crosses the
  driver boundary. Payload sizes are computed in SQL and checked against the
  byte bound **before** any payload is decoded;
* a stored payload that fails validation raises the existing
  :class:`~yantra.storage.sqlite.SQLiteIntegrityError` instead of yielding a
  partial window;
* a payload larger than the window byte bound is projected as ``NULL`` by SQL.
  When it is a standalone row it ends the current page: an already-completed
  prefix is returned with the row's ordinal as ``next_ordinal`` and a later
  fetch starting on that row raises :class:`HistoryWindowLimitError` with
  ``MESSAGE_EXCEEDS_BYTE_BOUND``. When a tool group is open the row's role
  cannot be determined safely, so the read fails closed instead of cutting the
  group;
* a tool-call group (one assistant message plus the tool results that answer its
  ``call_id`` values) is never split across a window edge. A window either
  contains the whole group or stops before it, and a group that cannot fit a
  fresh bounded window raises the typed
  :class:`HistoryWindowLimitError` rather than being truncated;
* a cursor that would begin inside a group (the first row after it is a tool
  result) is refused with :class:`HistoryCursorError` before any standalone tool
  observation is produced, and a stored tool result that answers no open group
  in the read raises :class:`HistoryWindowIntegrityError` instead of being
  rendered alone;
* the response contains only immutable :class:`~yantra.core.messages.Message`
  values and the ordinal to continue from; it never returns SQL text, raw
  payloads or an access decision.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from yantra.core.errors import StorageError
from yantra.core.identity import Principal
from yantra.core.messages import Message, MessageRole
from yantra.storage.sqlite import (
    _decode_message,  # pyright: ignore[reportPrivateUsage]
    _read_transaction,  # pyright: ignore[reportPrivateUsage]
    _require_scope,  # pyright: ignore[reportPrivateUsage]
)

#: Hard ceiling on messages returned by one window.
MAX_HISTORY_WINDOW_MESSAGES = 4096
#: Hard ceiling on stored payload bytes returned by one window.
MAX_HISTORY_WINDOW_BYTES = 8 * 1024 * 1024
#: Default message bound for one window.
DEFAULT_HISTORY_WINDOW_MESSAGES = 256
#: Default stored-payload byte bound for one window.
DEFAULT_HISTORY_WINDOW_BYTES = 1 * 1024 * 1024
# SQL rows fetched per page; the caller-facing count bound is applied separately
# so a tool group spanning pages can still be assembled inside its hard bound.
_READ_CHUNK = 64

#: The exact indexed read used for one page. Kept public so tests can assert the
#: real query plan against the same SQL text the reader executes. The payload is
#: projected as ``NULL`` when its stored size exceeds the byte bound, so a value
#: that can never be returned is never materialised in Python. Parameters are,
#: in order: byte bound, session id, ordinal cursor, page limit.
HISTORY_WINDOW_QUERY = """
SELECT ordinal,
       CASE
           WHEN length(CAST(payload_json AS BLOB)) <= ? THEN payload_json
           ELSE NULL
       END AS payload_json,
       length(CAST(payload_json AS BLOB)) AS payload_bytes
FROM messages
WHERE session_id = ? AND ordinal > ?
ORDER BY ordinal
LIMIT ?
"""

_HAS_MORE_QUERY = "SELECT 1 FROM messages WHERE session_id = ? AND ordinal > ? LIMIT 1"


class HistoryWindowLimitReason(StrEnum):
    """Why a complete bounded window could not be formed."""

    MESSAGE_EXCEEDS_BYTE_BOUND = "message_exceeds_byte_bound"
    GROUP_EXCEEDS_MESSAGE_BOUND = "group_exceeds_message_bound"
    GROUP_EXCEEDS_BYTE_BOUND = "group_exceeds_byte_bound"


class HistoryWindowLimitError(StorageError):
    """A complete window cannot be formed inside the requested bounds.

    Raised before any partial window is returned. ``reason`` is a stable typed
    token; the message never contains message text, payload bytes or a record id.
    """

    code = "history_window_limit"

    def __init__(self, message: str, *, reason: HistoryWindowLimitReason) -> None:
        super().__init__(message)
        self.reason = reason


class HistoryCursorError(ValueError):
    """``after_ordinal`` does not sit on an indivisible group boundary.

    Raised before a window is formed when the first stored row after the cursor
    is a tool result, i.e. the cursor points into an assistant/tool group whose
    assistant was already emitted. Continuing would render a tool observation
    without its call, so the cursor is refused. The message carries no payload
    text or record ids.
    """

    code = "history_cursor_invalid"


class HistoryWindowIntegrityError(StorageError):
    """The stored log holds a tool result that answers no open assistant call.

    A tool message can only be read directly after the assistant group that
    issued its ``call_id``. Encountering one without an open group means the log
    cannot be represented as a protocol-valid chronological window, so the read
    fails closed instead of exposing a standalone tool observation.
    """

    code = "history_window_integrity"


class HistoryWindow(BaseModel):
    """One complete, chronologically ordered, bounded history window."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: UUID
    messages: tuple[Message, ...]
    #: Pass as ``after_ordinal`` to continue; ``None`` means the log is exhausted.
    next_ordinal: int | None
    #: Sum of the stored payload bytes of the returned messages.
    window_bytes: int = Field(ge=0)


@dataclass(frozen=True, slots=True)
class _Part:
    ordinal: int
    message: Message
    size_bytes: int


class _Group:
    """A standalone message or one assistant tool-call group."""

    __slots__ = ("parts",)

    def __init__(self) -> None:
        self.parts: list[_Part] = []

    @property
    def count(self) -> int:
        return len(self.parts)

    @property
    def size_bytes(self) -> int:
        return sum(part.size_bytes for part in self.parts)

    @property
    def last_ordinal(self) -> int:
        return self.parts[-1].ordinal


class _OversizedRowBoundary(Exception):
    """Internal signal: an oversized standalone row ends the current page.

    The row is left unconsumed. A caller with an already-completed prefix stops
    its window before this ordinal and continues from it later; a caller with an
    empty window turns the signal into a typed
    :class:`HistoryWindowLimitError`. It is never exposed to callers.
    """


class _GroupBuilder:
    """Collapse ordered rows into indivisible tool-call groups.

    A group starts at an assistant message carrying ``tool_calls`` and extends
    through the directly following tool messages that answer those call ids. Any
    other message closes the current group. A call whose results are not stored
    yet closes as an unresolved group; there is no stored partner to split.

    A tool message is only valid inside an open group while its ``call_id`` is
    still pending. One that answers nothing is a disconnected observation and is
    refused rather than becoming a standalone group.
    """

    def __init__(self, *, max_messages: int, max_bytes: int) -> None:
        self._max_messages = max_messages
        self._max_bytes = max_bytes
        self._open: _Group | None = None
        self._pending: set[str] = set()

    def consume(self, part: _Part) -> list[_Group]:
        completed: list[_Group] = []
        if self._open is not None:
            if _is_answering_result(part.message, self._pending):
                self._append(part)
                if not self._pending:
                    completed.append(self._close())
                return completed
            completed.append(self._close())
        if part.message.role is MessageRole.TOOL:
            raise HistoryWindowIntegrityError(
                "stored history contains a tool result without an open assistant call"
            )
        if part.message.tool_calls:
            self._open = _Group()
            self._pending = {call.call_id for call in part.message.tool_calls}
            self._append(part)
        else:
            group = _Group()
            group.parts.append(part)
            completed.append(group)
        return completed

    @property
    def has_open_group(self) -> bool:
        return self._open is not None

    def flush(self) -> list[_Group]:
        if self._open is None:
            return []
        return [self._close()]

    def _append(self, part: _Part) -> None:
        assert self._open is not None
        self._open.parts.append(part)
        if self._open.count > self._max_messages:
            raise HistoryWindowLimitError(
                "one tool-call group exceeds the window message bound",
                reason=HistoryWindowLimitReason.GROUP_EXCEEDS_MESSAGE_BOUND,
            )
        if self._open.size_bytes > self._max_bytes:
            raise HistoryWindowLimitError(
                "one tool-call group exceeds the window byte bound",
                reason=HistoryWindowLimitReason.GROUP_EXCEEDS_BYTE_BOUND,
            )
        result = part.message.tool_result
        if result is not None:
            self._pending.discard(result.call_id)

    def _close(self) -> _Group:
        assert self._open is not None
        group = self._open
        self._open = None
        self._pending = set()
        return group


def _is_answering_result(message: Message, pending: set[str]) -> bool:
    if message.role is not MessageRole.TOOL:
        return False
    result = message.tool_result
    return result is not None and result.call_id in pending


def _iter_groups(
    connection: sqlite3.Connection,
    session_id: UUID,
    *,
    after_ordinal: int,
    max_messages: int,
    max_bytes: int,
) -> Iterator[_Group]:
    """Yield indivisible groups in ordinal order, reading bounded SQL pages.

    Rows are paged with ``LIMIT`` and consumed from the live cursor, so one page's
    payloads are never prefetched into a list. The projection already replaced
    any payload larger than ``max_bytes`` with ``NULL``; a standalone such row
    stops the page at the last completed group via :class:`_OversizedRowBoundary`
    and is never decoded. If a tool group is open, the row's role cannot be
    determined safely, so the read fails closed instead of cutting the group.

    If a non-zero cursor is followed immediately by a tool result, the cursor sits
    inside an assistant/tool group and :class:`HistoryCursorError` is raised
    before the result can be yielded alone.
    """
    builder = _GroupBuilder(max_messages=max_messages, max_bytes=max_bytes)
    cursor = after_ordinal
    chunk = min(_READ_CHUNK, max_messages)
    first_part = True
    while True:
        page = connection.execute(
            HISTORY_WINDOW_QUERY,
            (max_bytes, str(session_id), cursor, chunk),
        )
        saw_row = False
        try:
            for ordinal, payload, payload_bytes in page:
                saw_row = True
                cursor = int(ordinal)
                size = int(payload_bytes)
                if payload is None:
                    # Omitted by SQL: this stored row alone exceeds the window
                    # byte bound and can never be part of any window. While a
                    # tool group is open its role cannot be determined safely,
                    # so fail closed instead of cutting the group.
                    if builder.has_open_group:
                        raise HistoryWindowLimitError(
                            "one stored message payload exceeds the window byte bound",
                            reason=HistoryWindowLimitReason.MESSAGE_EXCEEDS_BYTE_BOUND,
                        )
                    raise _OversizedRowBoundary from None
                message = _decode_message(str(payload))
                if first_part and after_ordinal > 0 and message.role is MessageRole.TOOL:
                    raise HistoryCursorError("after_ordinal begins inside an assistant/tool group")
                first_part = False
                yield from builder.consume(_Part(ordinal=cursor, message=message, size_bytes=size))
        finally:
            page.close()
        if not saw_row:
            break
    yield from builder.flush()


def _has_rows_after(connection: sqlite3.Connection, session_id: UUID, ordinal: int) -> bool:
    row = connection.execute(_HAS_MORE_QUERY, (str(session_id), ordinal)).fetchone()
    return row is not None


def _validate_bounds(after_ordinal: int, max_messages: int, max_bytes: int) -> None:
    if after_ordinal < 0:
        raise ValueError("after_ordinal cannot be negative")
    if not 1 <= max_messages <= MAX_HISTORY_WINDOW_MESSAGES:
        raise ValueError(f"max_messages must be between 1 and {MAX_HISTORY_WINDOW_MESSAGES}")
    if not 1 <= max_bytes <= MAX_HISTORY_WINDOW_BYTES:
        raise ValueError(f"max_bytes must be between 1 and {MAX_HISTORY_WINDOW_BYTES}")


def read_session_history_window(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    session_id: UUID,
    after_ordinal: int = 0,
    max_messages: int = DEFAULT_HISTORY_WINDOW_MESSAGES,
    max_bytes: int = DEFAULT_HISTORY_WINDOW_BYTES,
) -> HistoryWindow:
    """Return one complete bounded window for the principal's own session.

    The read runs inside the adapter's short read transaction and re-checks the
    owner/tenant scope before any row is read. Every emitted message belongs to
    one whole group: a window stops before a group that does not fit the
    remaining budget, and a group that cannot fit a fresh window raises
    :class:`HistoryWindowLimitError` instead of being split. Payloads larger than
    the byte bound are omitted by SQL before they reach Python: a standalone one
    ends the window at the completed prefix (the next fetch fails on it), and
    one encountered while a tool group is open fails the read closed. A non-zero
    cursor that lands inside an assistant/tool group raises
    :class:`HistoryCursorError` before any standalone tool observation is
    returned.
    """
    _validate_bounds(after_ordinal, max_messages, max_bytes)
    with _read_transaction(connection):
        _require_scope(connection, session_id, principal.owner_id, principal.tenant_id)
        window: list[_Part] = []
        window_bytes = 0
        next_ordinal: int | None = None
        try:
            for group in _iter_groups(
                connection,
                session_id,
                after_ordinal=after_ordinal,
                max_messages=max_messages,
                max_bytes=max_bytes,
            ):
                if window and (
                    len(window) + group.count > max_messages
                    or window_bytes + group.size_bytes > max_bytes
                ):
                    # Stop at the group boundary; the next fetch starts at the
                    # same group and can admit it whole in a fresh window.
                    next_ordinal = window[-1].ordinal
                    break
                if not window and (group.count > max_messages or group.size_bytes > max_bytes):
                    raise HistoryWindowLimitError(
                        "a complete tool-call group cannot fit the window bounds",
                        reason=HistoryWindowLimitReason.GROUP_EXCEEDS_MESSAGE_BOUND,
                    )
                window.extend(group.parts)
                window_bytes += group.size_bytes
                if len(window) >= max_messages or window_bytes >= max_bytes:
                    candidate = window[-1].ordinal
                    next_ordinal = (
                        candidate if _has_rows_after(connection, session_id, candidate) else None
                    )
                    break
        except _OversizedRowBoundary:
            if not window:
                raise HistoryWindowLimitError(
                    "one stored message payload exceeds the window byte bound",
                    reason=HistoryWindowLimitReason.MESSAGE_EXCEEDS_BYTE_BOUND,
                ) from None
            # Return the completed prefix; the next fetch starts at the same
            # oversized standalone row and fails there.
            next_ordinal = window[-1].ordinal
        return HistoryWindow(
            session_id=session_id,
            messages=tuple(part.message for part in window),
            next_ordinal=next_ordinal,
            window_bytes=window_bytes,
        )


__all__ = [
    "DEFAULT_HISTORY_WINDOW_BYTES",
    "DEFAULT_HISTORY_WINDOW_MESSAGES",
    "HISTORY_WINDOW_QUERY",
    "MAX_HISTORY_WINDOW_BYTES",
    "MAX_HISTORY_WINDOW_MESSAGES",
    "HistoryWindow",
    "HistoryCursorError",
    "HistoryWindowIntegrityError",
    "HistoryWindowLimitError",
    "HistoryWindowLimitReason",
    "read_session_history_window",
]
