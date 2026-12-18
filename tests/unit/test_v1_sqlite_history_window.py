"""Focused tests for the bounded indexed SQLite history window (7.1-7.4).

Every fixture is a disposable database under ``tmp_path``. The tests cover only
the private read seam: owner/tenant isolation, an actual indexed plan and
bounded ordinal pagination, byte/count limits enforced before decoding, SQL-side
omission of oversized payloads and lazy page iteration, cursor/orphan tool-pair
refusal, fail-closed malformed payloads, chronological reconstruction and
indivisible tool-call groups. The whole-session ``list_messages`` behavior is
asserted to stay unchanged.
"""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from yantra.core.errors import RecordNotFoundError
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import (
    Message,
    MessageRole,
    TextContent,
    ToolCall,
    ToolResult,
)
from yantra.storage import sqlite_history
from yantra.storage.base import SessionRecord
from yantra.storage.sqlite import (
    BoundSQLiteStorage,
    SQLiteClosedError,
    SQLiteIntegrityError,
    SQLiteStorage,
)
from yantra.storage.sqlite_history import (
    HISTORY_WINDOW_QUERY,
    HistoryCursorError,
    HistoryWindow,
    HistoryWindowIntegrityError,
    HistoryWindowLimitError,
    HistoryWindowLimitReason,
)

BASE = datetime(2026, 2, 1, 9, 0, 0, tzinfo=UTC)


def _principal() -> Principal:
    owner_id = uuid4()
    return Principal(
        owner_id=owner_id,
        tenant_id=owner_id,
        instance_id=uuid4(),
        channel="test",
        trust_level=TrustLevel.STANDARD,
        policy_ref="test:none",
    )


@asynccontextmanager
async def _opened(
    path: Path,
    *,
    principal: Principal | None = None,
) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(path, principal=principal or _principal())
    try:
        yield storage
    finally:
        await storage.close()


async def _window(
    storage: SQLiteStorage | BoundSQLiteStorage,
    session_id: UUID,
    **bounds: int,
) -> HistoryWindow:
    return await storage.read_session_history_window(session_id, **bounds)


async def _seed(
    storage: SQLiteStorage, session: SessionRecord, messages: tuple[Message, ...]
) -> None:
    await storage.create_session(session)
    for message in messages:
        await storage.append_message(session.session_id, message)


def _user(text: str, *, created_at: datetime | None = None) -> Message:
    return Message(
        role=MessageRole.USER,
        content=(TextContent(text=text),),
        created_at=created_at or BASE,
    )


def _assistant_call(call_id: str = "call-1") -> Message:
    return Message(
        role=MessageRole.ASSISTANT,
        tool_calls=(ToolCall(call_id=call_id, name="demo.echo", arguments={"n": 1}),),
    )


def _tool_result(call_id: str = "call-1") -> Message:
    return Message(
        role=MessageRole.TOOL,
        tool_result=ToolResult(call_id=call_id, name="demo.echo", result={"ok": True}),
    )


def _texts(window: HistoryWindow) -> list[str]:
    texts: list[str] = []
    for message in window.messages:
        if message.content:
            block = message.content[0]
            assert isinstance(block, TextContent)
            texts.append(block.text)
    return texts


def _payload_size(message: Message) -> int:
    return len(message.to_json().encode("utf-8"))


def _insert_at(
    connection: sqlite3.Connection,
    session_id: UUID,
    ordinal: int,
    message: Message,
) -> None:
    connection.execute(
        "INSERT INTO messages (session_id, ordinal, message_id, payload_json) VALUES (?, ?, ?, ?)",
        (str(session_id), ordinal, str(message.message_id), message.to_json()),
    )


# ---------------------------------------------------------------------------
# Scope isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_foreign_owner_and_tenant_sessions_are_not_found(tmp_path: Path) -> None:
    owner = _principal()
    session = SessionRecord()
    async with _opened(tmp_path / "scope.db", principal=owner) as storage:
        await _seed(storage, session, (_user("alpha"),))

        other_owner = Principal(
            owner_id=uuid4(),
            tenant_id=uuid4(),
            instance_id=uuid4(),
            channel="test",
            trust_level=TrustLevel.STANDARD,
            policy_ref="test:none",
        )
        same_owner_other_tenant = Principal(
            owner_id=owner.owner_id,
            tenant_id=uuid4(),
            instance_id=uuid4(),
            channel="test",
            trust_level=TrustLevel.STANDARD,
            policy_ref="test:none",
        )

        for foreign in (other_owner, same_owner_other_tenant):
            foreign_view = storage.bind_principal(foreign)
            assert isinstance(foreign_view, BoundSQLiteStorage)
            with pytest.raises(RecordNotFoundError):
                await foreign_view.read_session_history_window(session.session_id)

        # The owner's own bound view can read, and the whole-session API is unchanged.
        owner_view = storage.bind_principal(owner)
        assert _texts(await owner_view.read_session_history_window(session.session_id)) == ["alpha"]
        listed = await storage.list_messages(session.session_id)
        assert [_texts_message(message) for message in listed] == ["alpha"]


@pytest.mark.asyncio
async def test_bound_history_reader_refuses_closed_storage(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    storage = await SQLiteStorage.open(tmp_path / "closed.db", principal=principal)
    await _seed(storage, session, (_user("alpha"),))
    view = storage.bind_principal(principal)

    await storage.close()
    assert storage.closed is True

    with pytest.raises(SQLiteClosedError):
        await storage.read_session_history_window(session.session_id)
    with pytest.raises(SQLiteClosedError):
        await view.read_session_history_window(session.session_id)


def _texts_message(message: Message) -> str:
    block = message.content[0]
    assert isinstance(block, TextContent)
    return block.text


# ---------------------------------------------------------------------------
# Indexed plan and bounded pagination
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_window_query_uses_the_session_ordinal_index(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    async with _opened(tmp_path / "plan.db", principal=principal) as storage:
        await _seed(storage, session, tuple(_user(f"m{index}") for index in range(3)))

        def plan(connection: sqlite3.Connection) -> list[str]:
            rows = connection.execute(
                "EXPLAIN QUERY PLAN " + HISTORY_WINDOW_QUERY,
                (64, str(session.session_id), 0, 8),
            ).fetchall()
            return [str(row[3]) for row in rows]

        details = " | ".join(
            await storage._engine.submit_read(plan)  # pyright: ignore[reportPrivateUsage]
        )

    assert "messages_session_order" in details
    assert "SEARCH messages" in details
    assert "TEMP B-TREE" not in details.upper()
    assert "SCAN messages" not in details


@pytest.mark.asyncio
async def test_bounded_ordinal_pagination_is_stable_and_complete(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    texts = [f"m{index}" for index in range(10)]
    async with _opened(tmp_path / "page.db", principal=principal) as storage:
        await _seed(storage, session, tuple(_user(text) for text in texts))

        collected: list[str] = []
        cursor = 0
        windows = 0
        # Page through a BoundSQLiteStorage view over the same engine; the
        # principal is supplied only by the bound view, not per call.
        view = storage.bind_principal(principal)
        while True:
            window = await _window(
                view,
                session.session_id,
                after_ordinal=cursor,
                max_messages=3,
            )
            windows += 1
            assert len(window.messages) <= 3
            collected.extend(_texts(window))
            if window.next_ordinal is None:
                break
            assert window.next_ordinal > cursor
            cursor = window.next_ordinal

    assert collected == texts
    assert windows == 4


@pytest.mark.asyncio
async def test_empty_session_returns_an_empty_complete_window(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    async with _opened(tmp_path / "empty.db", principal=principal) as storage:
        await storage.create_session(session)
        window = await _window(storage, session.session_id)
    assert window.messages == ()
    assert window.next_ordinal is None
    assert window.window_bytes == 0


@pytest.mark.asyncio
async def test_chronological_order_is_stored_ordinal_not_timestamp(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    # created_at deliberately runs backwards relative to append order.
    messages = tuple(
        _user(f"m{index}", created_at=BASE + timedelta(minutes=10 - index)) for index in range(4)
    )
    async with _opened(tmp_path / "order.db", principal=principal) as storage:
        await _seed(storage, session, messages)
        window = await _window(storage, session.session_id)
    assert _texts(window) == ["m0", "m1", "m2", "m3"]
    assert window.next_ordinal is None


# ---------------------------------------------------------------------------
# Byte bounds before decode
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_byte_bound_pages_at_message_boundaries(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    first, second = _user("a" * 200), _user("b" * 200)
    first_size = _payload_size(first)
    async with _opened(tmp_path / "bytes.db", principal=principal) as storage:
        await _seed(storage, session, (first, second))
        window = await _window(storage, session.session_id, max_bytes=first_size + 1)
        assert _texts(window) == ["a" * 200]
        assert window.next_ordinal is not None
        continuation = await _window(
            storage,
            session.session_id,
            after_ordinal=window.next_ordinal,
            max_bytes=first_size + 1,
        )
    assert _texts(continuation) == ["b" * 200]
    assert continuation.next_ordinal is None


@pytest.mark.asyncio
async def test_oversized_row_is_refused_before_decoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    principal = _principal()
    session = SessionRecord()
    async with _opened(tmp_path / "before-decode.db", principal=principal) as storage:
        await storage.create_session(session)

        def insert(connection: sqlite3.Connection) -> None:
            connection.execute(
                "INSERT INTO messages (session_id, ordinal, message_id, payload_json) "
                "VALUES (?, ?, ?, ?)",
                (str(session.session_id), 1, str(uuid4()), "x" * 1024),
            )

        await storage._engine.submit_write(insert)  # pyright: ignore[reportPrivateUsage]

        def explode(_payload: str) -> Message:
            raise AssertionError("payload must not be decoded past the byte bound")

        monkeypatch.setattr(sqlite_history, "_decode_message", explode)

        with pytest.raises(HistoryWindowLimitError) as raised:
            await _window(storage, session.session_id, max_bytes=64)
    assert raised.value.reason is HistoryWindowLimitReason.MESSAGE_EXCEEDS_BYTE_BOUND


@pytest.mark.asyncio
async def test_malformed_payload_fails_closed_without_a_partial_window(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    async with _opened(tmp_path / "malformed.db", principal=principal) as storage:
        await storage.create_session(session)
        await storage.append_message(session.session_id, _user("valid"))

        def insert(connection: sqlite3.Connection) -> None:
            connection.execute(
                "INSERT INTO messages (session_id, ordinal, message_id, payload_json) "
                "VALUES (?, ?, ?, ?)",
                (str(session.session_id), 2, str(uuid4()), "{not-json"),
            )

        await storage._engine.submit_write(insert)  # pyright: ignore[reportPrivateUsage]

        with pytest.raises(SQLiteIntegrityError):
            await _window(storage, session.session_id)


# ---------------------------------------------------------------------------
# Tool-call groups are indivisible
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_call_group_is_never_split_at_a_window_edge(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    messages = (_user("before"), _assistant_call("call-1"), _tool_result("call-1"), _user("after"))
    async with _opened(tmp_path / "groups.db", principal=principal) as storage:
        await _seed(storage, session, messages)

        collected: list[Message] = []
        cursor = 0
        while True:
            window = await _window(
                storage,
                session.session_id,
                after_ordinal=cursor,
                max_messages=2,
            )
            if cursor:
                # A non-zero cursor always sits on a group boundary; no window
                # continuation may begin with a standalone tool observation.
                assert window.messages[0].role is not MessageRole.TOOL
            collected.extend(window.messages)
            if window.next_ordinal is None:
                break
            cursor = window.next_ordinal

    assert [message.message_id for message in collected] == [
        message.message_id for message in messages
    ]
    roles = [message.role for message in collected]
    assert roles == [MessageRole.USER, MessageRole.ASSISTANT, MessageRole.TOOL, MessageRole.USER]


@pytest.mark.asyncio
async def test_group_larger_than_window_raises_a_typed_limitation(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    messages = (_user("before"), _assistant_call("call-1"), _tool_result("call-1"))
    async with _opened(tmp_path / "group-limit.db", principal=principal) as storage:
        await _seed(storage, session, messages)

        first = await _window(storage, session.session_id, max_messages=1)
        assert _texts(first) == ["before"]
        assert first.next_ordinal is not None

        with pytest.raises(HistoryWindowLimitError) as raised:
            await _window(
                storage,
                session.session_id,
                after_ordinal=first.next_ordinal,
                max_messages=1,
            )
    assert raised.value.reason is HistoryWindowLimitReason.GROUP_EXCEEDS_MESSAGE_BOUND


@pytest.mark.asyncio
async def test_group_byte_bound_is_typed_and_indivisible(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    call, result = _assistant_call("call-1"), _tool_result("call-1")
    group_bytes = _payload_size(call) + _payload_size(result)
    async with _opened(tmp_path / "group-bytes.db", principal=principal) as storage:
        await _seed(storage, session, (call, result))

        with pytest.raises(HistoryWindowLimitError) as raised:
            await _window(
                storage,
                session.session_id,
                max_bytes=group_bytes - 1,
            )
    assert raised.value.reason is HistoryWindowLimitReason.GROUP_EXCEEDS_BYTE_BOUND


# ---------------------------------------------------------------------------
# Bound validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invalid_bounds_are_refused_before_any_read(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    async with _opened(tmp_path / "bounds.db", principal=principal) as storage:
        await storage.create_session(session)
        for bounds in (
            {"after_ordinal": -1},
            {"max_messages": 0},
            {"max_bytes": 0},
            {"max_messages": 10_000},
            {"max_bytes": 100 * 1024 * 1024},
        ):
            with pytest.raises(ValueError):
                await _window(storage, session.session_id, **bounds)


@pytest.mark.asyncio
async def test_whole_session_listing_is_unchanged(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    messages = tuple(_user(f"m{index}") for index in range(5))
    async with _opened(tmp_path / "parity.db", principal=principal) as storage:
        await _seed(storage, session, messages)
        listed = await storage.list_messages(session.session_id)
    assert [_texts_message(message) for message in listed] == [f"m{index}" for index in range(5)]


# ---------------------------------------------------------------------------
# Cursor boundaries and disconnected tool results
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cursor_inside_a_tool_group_is_refused_before_a_tool_row(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    call, result = _assistant_call("call-1"), _tool_result("call-1")
    async with _opened(tmp_path / "cursor-group.db", principal=principal) as storage:
        await storage.create_session(session)

        def seed(connection: sqlite3.Connection) -> None:
            _insert_at(connection, session.session_id, 1, _user("before"))
            _insert_at(connection, session.session_id, 2, call)
            _insert_at(connection, session.session_id, 3, result)

        await storage._engine.submit_write(seed)  # pyright: ignore[reportPrivateUsage]

        # Ordinal 2 is the assistant call: starting after it would expose the
        # answering tool result alone. It is refused before any window forms.
        with pytest.raises(HistoryCursorError) as raised:
            await _window(
                storage,
                session.session_id,
                after_ordinal=2,
                max_messages=8,
            )
        assert "call-1" not in str(raised.value)
        assert "before" not in str(raised.value)

        # The same pages are linked when the cursor stops on a group boundary
        # (the preceding user message or the final tool result).
        linked = await _window(
            storage,
            session.session_id,
            after_ordinal=1,
            max_messages=8,
        )
        assert [message.role for message in linked.messages] == [
            MessageRole.ASSISTANT,
            MessageRole.TOOL,
        ]

        tail = await _window(
            storage,
            session.session_id,
            after_ordinal=3,
            max_messages=8,
        )
        assert tail.messages == ()
        assert tail.next_ordinal is None


@pytest.mark.asyncio
async def test_disconnected_tool_result_is_refused_not_rendered_alone(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    async with _opened(tmp_path / "orphan.db", principal=principal) as storage:
        await storage.create_session(session)

        def seed(connection: sqlite3.Connection) -> None:
            _insert_at(connection, session.session_id, 1, _user("before"))
            _insert_at(connection, session.session_id, 2, _tool_result("call-1"))

        await storage._engine.submit_write(seed)  # pyright: ignore[reportPrivateUsage]

        with pytest.raises(HistoryWindowIntegrityError) as raised:
            await _window(storage, session.session_id, after_ordinal=0)
    assert "call-1" not in str(raised.value)
    assert "before" not in str(raised.value)


@pytest.mark.asyncio
async def test_incomplete_pending_call_paging_stays_linked(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    call = _assistant_call("call-1")
    messages = (_user("before"), call, _user("after"))
    async with _opened(tmp_path / "pending-call.db", principal=principal) as storage:
        await _seed(storage, session, messages)

        first = await _window(storage, session.session_id, max_messages=1)
        assert _texts(first) == ["before"]
        assert first.next_ordinal is not None

        # No stored partner exists for the incomplete call, so it is returned as
        # its own unresolved group and paging resumes after it, not inside it.
        second = await _window(
            storage,
            session.session_id,
            after_ordinal=first.next_ordinal,
            max_messages=1,
        )
        assert [message.role for message in second.messages] == [MessageRole.ASSISTANT]
        assert second.next_ordinal is not None

        third = await _window(
            storage,
            session.session_id,
            after_ordinal=second.next_ordinal,
            max_messages=1,
        )
        assert _texts(third) == ["after"]
        assert third.next_ordinal is None


# ---------------------------------------------------------------------------
# Working bound: SQL omission, lazy pages and query parameters
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sql_omits_oversized_payload_before_the_connection_boundary(
    tmp_path: Path,
) -> None:
    principal = _principal()
    session = SessionRecord()
    small = _user("small")
    small_bytes = _payload_size(small)
    huge = "x" * 4096
    async with _opened(tmp_path / "sql-omit.db", principal=principal) as storage:
        await storage.create_session(session)

        def seed(connection: sqlite3.Connection) -> None:
            _insert_at(connection, session.session_id, 1, small)
            connection.execute(
                "INSERT INTO messages (session_id, ordinal, message_id, payload_json) "
                "VALUES (?, ?, ?, ?)",
                (str(session.session_id), 2, str(uuid4()), huge),
            )

        await storage._engine.submit_write(seed)  # pyright: ignore[reportPrivateUsage]

        def read(connection: sqlite3.Connection) -> list[tuple[int, str | None, int]]:
            rows = connection.execute(
                HISTORY_WINDOW_QUERY,
                (small_bytes, str(session.session_id), 0, 10),
            ).fetchall()
            return [(int(row[0]), row[1], int(row[2])) for row in rows]

        rows = await storage._engine.submit_read(read)  # pyright: ignore[reportPrivateUsage]

    assert rows[0][1] == small.to_json()
    assert rows[0][2] == small_bytes
    assert rows[1][1] is None
    assert rows[1][2] == len(huge.encode("utf-8"))
    assert rows[1][2] > small_bytes


@pytest.mark.asyncio
async def test_completed_prefix_pages_before_a_standalone_oversized_row(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    small = _user("small")
    small_bytes = _payload_size(small)
    huge = "x" * 4096
    async with _opened(tmp_path / "prefix-oversized.db", principal=principal) as storage:
        await storage.create_session(session)

        def seed(connection: sqlite3.Connection) -> None:
            _insert_at(connection, session.session_id, 1, small)
            connection.execute(
                "INSERT INTO messages (session_id, ordinal, message_id, payload_json) "
                "VALUES (?, ?, ?, ?)",
                (str(session.session_id), 2, str(uuid4()), huge),
            )

        await storage._engine.submit_write(seed)  # pyright: ignore[reportPrivateUsage]

        # The byte bound leaves slack after the small row, so the prefix is not
        # flushed by the ordinary bound; the oversized standalone row must still
        # stop the window at the completed prefix rather than failing the page.
        first = await _window(
            storage,
            session.session_id,
            max_messages=8,
            max_bytes=small_bytes * 2,
        )
        assert _texts(first) == ["small"]
        assert first.window_bytes == small_bytes
        assert first.next_ordinal == 1

        with pytest.raises(HistoryWindowLimitError) as raised:
            await _window(
                storage,
                session.session_id,
                after_ordinal=first.next_ordinal,
                max_messages=8,
                max_bytes=small_bytes * 2,
            )
    assert raised.value.reason is HistoryWindowLimitReason.MESSAGE_EXCEEDS_BYTE_BOUND


@pytest.mark.asyncio
async def test_oversized_row_after_an_open_tool_group_fails_closed(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    call = _assistant_call("call-1")
    call_bytes = _payload_size(call)
    huge = "x" * 4096
    async with _opened(tmp_path / "open-group-oversized.db", principal=principal) as storage:
        await storage.create_session(session)

        def seed(connection: sqlite3.Connection) -> None:
            _insert_at(connection, session.session_id, 1, call)
            connection.execute(
                "INSERT INTO messages (session_id, ordinal, message_id, payload_json) "
                "VALUES (?, ?, ?, ?)",
                (str(session.session_id), 2, str(uuid4()), huge),
            )

        await storage._engine.submit_write(seed)  # pyright: ignore[reportPrivateUsage]

        # The oversized row could be the answering tool result for the open
        # group; its role cannot be determined safely, so the read fails closed
        # instead of returning the assistant call alone.
        with pytest.raises(HistoryWindowLimitError) as raised:
            await _window(
                storage,
                session.session_id,
                max_messages=8,
                max_bytes=call_bytes * 2,
            )
    assert raised.value.reason is HistoryWindowLimitReason.MESSAGE_EXCEEDS_BYTE_BOUND


@pytest.mark.asyncio
async def test_history_query_parameters_are_bound_and_row_count_is_limited(
    tmp_path: Path,
) -> None:
    assert HISTORY_WINDOW_QUERY.count("?") == 4
    assert "LIMIT ?" in HISTORY_WINDOW_QUERY

    principal = _principal()
    session = SessionRecord()
    async with _opened(tmp_path / "sql-limit.db", principal=principal) as storage:
        await _seed(storage, session, tuple(_user(f"m{index}") for index in range(5)))

        def read(connection: sqlite3.Connection) -> list[tuple[int, str | None, int]]:
            rows = connection.execute(
                HISTORY_WINDOW_QUERY,
                (1_000_000, str(session.session_id), 0, 2),
            ).fetchall()
            return [(int(row[0]), row[1], int(row[2])) for row in rows]

        rows = await storage._engine.submit_read(read)  # pyright: ignore[reportPrivateUsage]

    assert [row[0] for row in rows] == [1, 2]


class _LazyPageCursor:
    """Cursor proxy that fails if a page is materialised with ``fetchall``."""

    def __init__(self, cursor: sqlite3.Cursor) -> None:
        self._cursor = cursor

    def __iter__(self) -> Iterator[tuple[object, ...]]:
        return iter(self._cursor)

    def fetchall(self) -> list[tuple[object, ...]]:
        raise AssertionError("history pages must be iterated, not prefetched")

    def fetchone(self) -> tuple[object, ...] | None:
        return self._cursor.fetchone()

    def close(self) -> None:
        self._cursor.close()


class _LazyPageConnection:
    """Connection proxy that marks the history page cursor as lazy-only."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def execute(
        self, sql: str, parameters: tuple[object, ...] = ()
    ) -> sqlite3.Cursor | _LazyPageCursor:
        cursor = self._connection.execute(sql, parameters)
        if sql == HISTORY_WINDOW_QUERY:
            return _LazyPageCursor(cursor)
        return cursor


@pytest.mark.asyncio
async def test_history_page_is_iterated_without_prefetching_payloads(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    async with _opened(tmp_path / "lazy.db", principal=principal) as storage:
        await _seed(storage, session, tuple(_user(f"m{index}") for index in range(3)))

        def read(connection: sqlite3.Connection) -> list[int]:
            wrapped = _LazyPageConnection(connection)
            groups = sqlite_history._iter_groups(  # pyright: ignore[reportPrivateUsage]
                wrapped,  # pyright: ignore[reportArgumentType]
                session.session_id,
                after_ordinal=0,
                max_messages=8,
                max_bytes=1_000_000,
            )
            return [group.count for group in groups]

        counts = await storage._engine.submit_read(read)  # pyright: ignore[reportPrivateUsage]

    assert counts == [1, 1, 1]
