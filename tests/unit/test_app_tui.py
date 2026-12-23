# pyright: reportPrivateUsage=false
"""Headless tests for the Textual terminal UI with scripted app events."""

from __future__ import annotations

import asyncio
import html
import re
import threading
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue
from textual.content import Content
from textual.pilot import Pilot
from textual.style import Style
from textual.widgets import Markdown, Static, TextArea

from yantra.app.events import (
    AppEvent,
    ApprovalAnswer,
    ApprovalClosed,
    ApprovalNeeded,
    Notice,
    ReasoningDelta,
    TextDelta,
    ToolFinished,
    ToolStarted,
    TurnFinished,
)
from yantra.app.session import EmitCallback
from yantra.app.settings import Mode, Settings
from yantra.app.transcript import create_transcript
from yantra.app.tui.app import SessionFactory, YantraApp, scan_workspace_files
from yantra.app.tui.approval import ApprovalPanel
from yantra.app.tui.dialogs import ConfirmPanel, HelpScreen
from yantra.app.tui.widgets import (
    SPINNER_FRAMES,
    ConversationView,
    PickerPopup,
    PromptInput,
    ReasoningLine,
    StreamingWriter,
    ToolLine,
    UserMessage,
    WelcomeView,
    clean_text,
)
from yantra.core.messages import (
    Message,
    MessageRole,
    TextContent,
    ToolCall,
    ToolResult,
)
from yantra.providers.identifiers import ModelIdentifier


def _finish(
    *,
    ok: bool = True,
    reason: str = "final_response",
    output: str = "",
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cost_usd: Decimal | None = None,
    error: str | None = None,
) -> TurnFinished:
    return TurnFinished(
        ok=ok,
        reason=reason,
        output=output,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost_usd,
        error=error,
    )


class FakeClock:
    """Controllable monotonic clock for guard-window tests."""

    def __init__(self) -> None:
        self.value = 100.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class FakeSession:
    """Scripted session matching the public HarnessSession surface."""

    def __init__(self, emit: EmitCallback) -> None:
        self._emit: EmitCallback = emit
        self.id: UUID = uuid4()
        self.model = "fake/model"
        self.mode = Mode.ASK
        self.busy = False
        self.context_used = 0
        self.history: tuple[Message, ...] = ()
        self.sent: list[str] = []
        self.answers: list[tuple[UUID | str, ApprovalAnswer]] = []
        self.cancelled = 0
        self.closed = False
        self.modes: list[Mode] = []
        self.models: list[str] = []
        self.compact_result = True
        self.compact_calls = 0
        self.tools: list[str] = ["custom_tool"]
        self.script: list[AppEvent] = []
        self.hold: asyncio.Event | None = None
        self.wait_cancel = False
        self.default_finish: TurnFinished | None = _finish()
        self._pending: dict[UUID, asyncio.Future[ApprovalAnswer]] = {}
        self._cancel_event: asyncio.Event | None = None

    async def emit(self, event: AppEvent) -> None:
        await self._emit(event)

    def set_mode(self, mode: Mode | str) -> None:
        self.mode = mode if isinstance(mode, Mode) else Mode(mode)
        self.modes.append(self.mode)

    def set_model(self, ref: str) -> None:
        parsed = ModelIdentifier.parse(ref)
        self.model = parsed.reference
        self.models.append(self.model)

    def answer(self, request_id: UUID | str, answer: ApprovalAnswer) -> bool:
        self.answers.append((request_id, answer))
        identifier = request_id if isinstance(request_id, UUID) else UUID(str(request_id))
        future = self._pending.pop(identifier, None)
        if future is None or future.done():
            return True
        future.set_result(answer)
        return True

    def cancel(self) -> None:
        self.cancelled += 1
        for future in self._pending.values():
            if not future.done():
                future.set_result("deny")
        self._pending.clear()
        if self._cancel_event is not None:
            self._cancel_event.set()

    async def send(self, text: str) -> TurnFinished:
        self.sent.append(text)
        self.busy = True
        cancel_event = asyncio.Event()
        self._cancel_event = cancel_event
        try:
            if self.wait_cancel:
                await cancel_event.wait()
                finish = _finish(ok=False, reason="cancelled", error="cancelled")
                await self._call_emit(finish)
                return finish
            events = self.script
            self.script = []
            ended = False
            for event in events:
                if isinstance(event, ApprovalNeeded):
                    future: asyncio.Future[ApprovalAnswer] = (
                        asyncio.get_running_loop().create_future()
                    )
                    self._pending[event.request_id] = future
                    await self._call_emit(event)
                    answer = await future
                    self._pending.pop(event.request_id, None)
                    outcome = "approved" if answer in ("once", "session") else "denied"
                    await self._call_emit(ApprovalClosed(event.request_id, outcome))
                else:
                    if isinstance(event, TurnFinished):
                        ended = True
                    await self._call_emit(event)
            if self.hold is not None:
                event = self.hold
                self.hold = None
                await event.wait()
            if not ended and self.default_finish is not None:
                await self._call_emit(self.default_finish)
            return _finish()
        finally:
            self.busy = False
            self._cancel_event = None

    async def _call_emit(self, event: AppEvent) -> None:
        await self.emit(event)

    async def compact(self) -> bool:
        self.compact_calls += 1
        return self.compact_result

    async def aclose(self) -> None:
        self.closed = True


class FakeFactory:
    """Session factory recording created sessions and resume ids."""

    def __init__(
        self,
        *,
        fail: Exception | None = None,
        history: tuple[Message, ...] = (),
    ) -> None:
        self.sessions: list[FakeSession] = []
        self.resumes: list[UUID | None] = []
        self.fail = fail
        self.history = history

    async def __call__(
        self,
        settings: Settings,
        workspace: Path,
        *,
        emit: EmitCallback,
        resume: UUID | None = None,
    ) -> FakeSession:
        del settings, workspace
        if self.fail is not None:
            raise self.fail
        session = FakeSession(emit)
        session.history = self.history
        self.sessions.append(session)
        self.resumes.append(resume)
        return session


def screen_text(app: YantraApp) -> str:
    """Visible screen text extracted from an SVG screenshot."""
    svg = app.export_screenshot()
    chunks = [html.unescape(match) for match in re.findall(r"<text[^>]*>(.*?)</text>", svg)]
    return " ".join(" ".join(chunks).replace("\xa0", " ").split())


def span_colors(rendered: Content) -> list[str]:
    """Foreground hex colours used by a rendered Content object."""
    colors: list[str] = []
    for span in rendered.spans:
        if isinstance(span.style, Style) and span.style.foreground is not None:
            colors.append(span.style.foreground.hex.lower())
    return colors


@asynccontextmanager
async def running_app(
    *,
    settings: Settings | None = None,
    workspace: Path | None = None,
    factory: FakeFactory | None = None,
    size: tuple[int, int] = (80, 24),
    resume: UUID | None = None,
    clock: FakeClock | None = None,
) -> AsyncGenerator[tuple[YantraApp, Pilot[int], FakeFactory]]:
    real_factory = factory or FakeFactory()
    app = YantraApp(
        settings or Settings(model="fake/model", context_window=128000),
        workspace or Path.cwd(),
        resume=resume,
        session_factory=cast(SessionFactory, real_factory),
        clock=clock or FakeClock(),
    )
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        yield app, pilot, real_factory


async def submit(pilot: Pilot[int], app: YantraApp, text: str, *, wait: float = 0.1) -> None:
    prompt = app.query_one("#prompt", PromptInput)
    prompt.focus()
    prompt.text = text
    await pilot.pause(0.02)
    await pilot.press("enter")
    await pilot.pause(wait)


def _approval(
    tool_name: str = "shell",
    arguments: dict[str, JsonValue] | None = None,
    *,
    diff: str | None = None,
    summary: str = "approval needed",
    expires_in: float = 300.0,
) -> ApprovalNeeded:
    return ApprovalNeeded(
        request_id=uuid4(),
        tool_name=tool_name,
        arguments={"command": "npm test"} if arguments is None else arguments,
        summary=summary,
        diff=diff,
        expires_at=datetime.now(UTC) + timedelta(seconds=expires_in),
    )


def test_welcome_layout_80x24_and_wide() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, factory):
            session = factory.sessions[0]
            assert app.theme == "yantra-dark"
            text = screen_text(app)
            assert "yantra" in text
            assert "new session" in text
            assert "ask" in text and "fake/model" in text
            assert "0% ctx" in text and "sandbox on" in text
            prompt = app.query_one("#prompt", PromptInput)
            assert prompt.region.height >= 1
            assert prompt.region.y + prompt.region.height <= 24
            status = app.query_one("#status", Static)
            assert status.region.y + status.region.height == 24
            text_area = cast(TextArea, prompt)
            assert text_area.placeholder
            assert session.sent == []
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]
            assert session.closed

        async with running_app(size=(200, 30)) as (app, _pilot, _factory):
            text = screen_text(app)
            assert "yantra" in text
            prompt = app.query_one("#prompt", PromptInput)
            assert prompt.region.height >= 1

    asyncio.run(scenario())


def test_streaming_text_appears_and_links_disabled() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, factory):
            session = factory.sessions[0]
            hold = asyncio.Event()
            session.hold = hold
            session.script = [
                TextDelta("Hello **wor"),
                TextDelta("ld** [link](https://example.com)"),
            ]
            session.default_finish = None
            await submit(pilot, app, "stream please", wait=0.15)
            markdowns = list(app.query(Markdown))
            assert len(markdowns) == 1
            markdown = markdowns[0]
            assert getattr(markdown, "_open_links", True) is False
            assert "Hello **world**" in getattr(markdown, "source", "")
            text = screen_text(app)
            assert "Hello" in text and "world" in text
            assert "stream please" in text
            assert app._busy is True
            status = app.query_one("#status", Static).render()
            assert any(frame in str(status) for frame in "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")
            await app.emit_event(TextDelta(" more"))
            await pilot.pause(0.15)  # type: ignore[attr-defined]
            assert "more" in getattr(markdown, "source", "")
            hold.set()
            await pilot.pause(0.15)  # type: ignore[attr-defined]
            await app.emit_event(_finish(output="ignored duplicate"))
            session.script = []
            await pilot.pause(0.1)  # type: ignore[attr-defined]
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_streaming_writer_batches_repaints() -> None:
    async def scenario() -> None:
        class DummyMarkdown:
            def __init__(self) -> None:
                self.chunks: list[str] = []
                self.times: list[float] = []

            async def append(self, chunk: str) -> None:
                self.chunks.append(chunk)
                self.times.append(time.monotonic())

        dummy = DummyMarkdown()
        writer = StreamingWriter(
            cast(Markdown, dummy),
            lambda: None,
            interval=0.05,
        )
        writer.start()
        started = time.monotonic()
        for index in range(100):
            writer.write(f"{index},")
            await asyncio.sleep(0.005)
        await writer.finish()
        elapsed = time.monotonic() - started
        assert "".join(dummy.chunks) == "".join(f"{i}," for i in range(100))
        assert len(dummy.chunks) < 100
        assert len(dummy.chunks) <= int(elapsed * 20) + 3

    asyncio.run(scenario())


def test_tool_line_states_expand_diff_and_limits() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, factory):
            session = factory.sessions[0]

            async def press(key: str) -> None:
                await pilot.press(key)  # type: ignore[attr-defined]
                await pilot.pause(0.05)  # type: ignore[attr-defined]

            await app.emit_event(ToolStarted("call-1", "read", {"path": "src/a.py"}))
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            tool = app.query_one(ToolLine)
            rendered_running = str(tool.render())
            assert any(frame in rendered_running for frame in SPINNER_FRAMES)
            assert "read src/a.py" in rendered_running
            assert tool.state == "running"

            await app.emit_event(
                ToolFinished(
                    call_id="call-1",
                    name="read",
                    arguments={"path": "src/a.py"},
                    result={"output": "hello"},
                    is_error=False,
                    seconds=0.2,
                )
            )
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert "✓ read src/a.py  0.2s" in str(tool.render())
            assert tool.state == "done"

            await app.emit_event(ToolStarted("call-2", "shell", {"command": "npm test"}))
            await app.emit_event(
                ToolFinished(
                    call_id="call-2",
                    name="shell",
                    arguments={"command": "npm test"},
                    result={"error": "command not found", "exit_code": 127},
                    is_error=True,
                    seconds=3.2,
                )
            )
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            failed = [item for item in app.query(ToolLine) if item.call_id == "call-2"][0]
            rendered = str(failed.render())
            assert "✗ shell npm test  exit 127  3.2s" in rendered
            assert "command not found" in rendered
            assert failed.expanded is False

            # Click expands a tool line.
            await pilot.click(failed)  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert failed.expanded is True
            assert "command not found" in str(failed.render())

            # Large output is capped at 200 lines.
            await app.emit_event(ToolStarted("call-3", "shell", {"command": "seq 250"}))
            await app.emit_event(
                ToolFinished(
                    call_id="call-3",
                    name="shell",
                    arguments={"command": "seq 250"},
                    result={"output": "\n".join(f"L{i}" for i in range(250)), "exit_code": 0},
                    is_error=False,
                    seconds=0.1,
                )
            )
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            big = [item for item in app.query(ToolLine) if item.call_id == "call-3"][0]
            big.focus()
            await press("enter")
            assert big.expanded is True
            plain = str(big.render())
            assert "L0" in plain and "L199" in plain
            assert "L200\n" not in plain
            assert "50 more lines" in plain

            # write/edit diffs are coloured.
            await app.emit_event(
                ToolStarted(
                    "call-4",
                    "write",
                    {"path": "src/a.py", "content": "new line"},
                )
            )
            await app.emit_event(
                ToolFinished(
                    call_id="call-4",
                    name="write",
                    arguments={"path": "src/a.py", "content": "new line"},
                    result={"ok": True},
                    is_error=False,
                    seconds=0.1,
                )
            )
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            write_tool = [item for item in app.query(ToolLine) if item.call_id == "call-4"][0]
            write_tool.focus()
            await press("enter")
            rendered_write = cast(Content, write_tool.render())
            assert "+new line" in str(rendered_write)
            success = app.current_theme.success
            assert success is not None
            assert success.lower() in span_colors(rendered_write)

            await app.emit_event(
                ToolStarted(
                    "call-5",
                    "edit",
                    {"path": "src/a.py", "old_text": "old", "new_text": "new"},
                )
            )
            await app.emit_event(
                ToolFinished(
                    call_id="call-5",
                    name="edit",
                    arguments={"path": "src/a.py", "old_text": "old", "new_text": "new"},
                    result={"ok": True},
                    is_error=False,
                    seconds=0.1,
                )
            )
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            edit_tool = [item for item in app.query(ToolLine) if item.call_id == "call-5"][0]
            edit_tool.focus()
            await press("enter")
            rendered_edit = cast(Content, edit_tool.render())
            assert "-old" in str(rendered_edit) and "+new" in str(rendered_edit)
            colors = span_colors(rendered_edit)
            error_color = app.current_theme.error
            success_color = app.current_theme.success
            assert error_color is not None and success_color is not None
            assert error_color.lower() in colors
            assert success_color.lower() in colors
            assert session.sent == []
            await press("ctrl+d")

    asyncio.run(scenario())


def test_reasoning_line_and_expand() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, _factory):
            await app.emit_event(ReasoningDelta("secret chain of thought"))
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            widget = app.query_one(ReasoningLine)
            assert "Thinking" in str(widget.render())
            await app.emit_event(TextDelta("answer"))
            await pilot.pause(0.1)  # type: ignore[attr-defined]
            rendered = str(widget.render())
            assert "Thought for" in rendered
            assert "secret" not in rendered
            widget.focus()
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert "secret chain of thought" in str(widget.render())
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_approval_guard_enter_ignored_and_keys() -> None:
    async def scenario() -> None:
        clock = FakeClock()
        async with running_app(clock=clock) as (app, pilot, factory):
            session = factory.sessions[0]

            def panel_visible() -> bool:
                return app.query_one("#approval", ApprovalPanel).display

            event = _approval("shell", {"command": "npm test"})
            await app.emit_event(event)
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            assert panel_visible()
            assert app.query_one("#prompt", PromptInput).display is False
            text = screen_text(app)
            assert "npm test" in text
            assert "this exact shell command (npm test)" in text
            assert "expires in" in text

            # Within 300ms everything is ignored, including Enter and y.
            await pilot.press("y")  # type: ignore[attr-defined]
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            assert session.answers == []
            assert panel_visible()

            clock.advance(0.31)
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            assert session.answers == []
            assert panel_visible()

            await pilot.press("y")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert session.answers == [(event.request_id, "once")]
            assert not panel_visible()
            assert app.query_one("#prompt", PromptInput).display is True

            # 'a' covers exactly this shell command for the session.
            write_ev = _approval("write", {"path": "a.py", "content": "x"})
            await app.emit_event(write_ev)
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            text = screen_text(app)
            assert "all write calls for this session" in text
            clock.advance(0.31)
            await pilot.press("a")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert session.answers[-1] == (write_ev.request_id, "session")

            deny_ev = _approval("shell", {"command": "rm -rf build"})
            await app.emit_event(deny_ev)
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            clock.advance(0.31)
            await pilot.press("n")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert session.answers[-1] == (deny_ev.request_id, "deny")

            esc_ev = _approval("shell", {"command": "make"})
            await app.emit_event(esc_ev)
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            clock.advance(0.31)
            await pilot.press("escape")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert session.answers[-1] == (esc_ev.request_id, "deny")
            assert not panel_visible()
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_approval_queue_and_diff_body() -> None:
    async def scenario() -> None:
        clock = FakeClock()
        async with running_app(clock=clock) as (app, pilot, factory):
            session = factory.sessions[0]
            first = _approval("shell", {"command": "npm test"})
            second = _approval(
                "edit",
                {"path": "a.py", "old_text": "old", "new_text": "new"},
                diff="--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new",
            )
            await app.emit_event(first)
            await app.emit_event(second)
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            panel = app.query_one("#approval", ApprovalPanel)
            assert panel.display
            assert "1 more queued" in screen_text(app)
            first_body = str(app.query_one("#approval-body-text", Static).render())
            assert "npm test" in first_body
            # body is inside a scrollable container
            from textual.containers import VerticalScroll

            scroll = app.query_one("#approval-body", VerticalScroll)
            assert scroll is not None

            clock.advance(0.31)
            await pilot.press("a")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert session.answers == [(first.request_id, "session")]
            assert panel.display
            body_text = str(app.query_one("#approval-body-text", Static).render())
            assert "-old" in body_text and "+new" in body_text
            # Next approval appears with its own guard window.
            await pilot.press("y")  # type: ignore[attr-defined]
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            assert len(session.answers) == 1
            clock.advance(0.31)
            await pilot.press("y")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert session.answers[-1] == (second.request_id, "once")
            assert not panel.display
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_escape_cancels_running_turn() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, factory):
            session = factory.sessions[0]
            session.wait_cancel = True
            await submit(pilot, app, "cancel me", wait=0.05)
            assert app._busy is True
            await pilot.press("escape")  # type: ignore[attr-defined]
            await pilot.pause(0.15)  # type: ignore[attr-defined]
            assert session.cancelled == 1
            assert app._busy is False
            assert "Turn cancelled" in screen_text(app)
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_queued_message_sent_after_turn_finishes() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, factory):
            session = factory.sessions[0]
            release = asyncio.Event()
            session.hold = release
            await submit(pilot, app, "first", wait=0.05)
            assert app._busy is True
            await submit(pilot, app, "second", wait=0.05)
            assert session.sent == ["first"]
            text = screen_text(app)
            assert "queued: second" in text
            assert app.query_one("#queued").display is True
            release.set()
            await pilot.pause(0.25)  # type: ignore[attr-defined]
            assert session.sent == ["first", "second"]
            assert app.query_one("#queued").display is False
            assert app._busy is False
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_mode_cycling_and_full_mode_confirmation() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, factory):
            session = factory.sessions[0]
            prompt = app.query_one("#prompt", PromptInput)
            prompt.focus()
            for expected in (Mode.AUTO_EDIT, Mode.PLAN, Mode.ASK):
                await pilot.press("shift+tab")  # type: ignore[attr-defined]
                await pilot.pause(0.05)  # type: ignore[attr-defined]
                assert session.mode is expected
                assert expected.value in screen_text(app)
            await submit(pilot, app, "/mode full", wait=0.05)
            confirm = app.query_one("#confirm", ConfirmPanel)
            assert app._confirm_visible is True
            assert confirm.display is True
            assert session.mode is Mode.ASK
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.03)  # type: ignore[attr-defined]
            assert session.mode is Mode.ASK
            await pilot.press("n")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert app._confirm_visible is False
            assert session.mode is Mode.ASK
            assert prompt.display is True

            await submit(pilot, app, "/mode full", wait=0.05)
            await pilot.press("y")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]
            assert session.mode is Mode.FULL
            assert "full" in screen_text(app)
            # Shift+Tab from full cycles to ask and never enters full directly.
            await pilot.press("shift+tab")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert session.mode is Mode.ASK
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_slash_popup_filtering_help_and_escape() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, _factory):
            prompt = app.query_one("#prompt", PromptInput)
            prompt.focus()
            await pilot.press("/")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert app.picker_visible
            labels = [label for label, _detail in app.query_one("#picker", PickerPopup).rows]
            assert "/help" in labels and "/quit" in labels
            await pilot.press("m")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            labels = [label for label, _detail in app.query_one("#picker", PickerPopup).rows]
            assert labels == ["/model", "/mode", "/mcp"]
            await pilot.press("down")  # type: ignore[attr-defined]
            await pilot.pause(0.03)  # type: ignore[attr-defined]
            assert app.query_one("#picker", PickerPopup).selected == 1
            await pilot.press("up")  # type: ignore[attr-defined]
            await pilot.pause(0.03)  # type: ignore[attr-defined]
            assert app.query_one("#picker", PickerPopup).selected == 0
            await pilot.press("escape")  # type: ignore[attr-defined]
            await pilot.pause(0.03)  # type: ignore[attr-defined]
            assert not app.picker_visible
            prompt.text = ""
            await pilot.press("f1")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert isinstance(app.screen, HelpScreen)
            text = screen_text(app)
            assert "Shift+Enter" in text and "/compact" in text
            await pilot.press("escape")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert not isinstance(app.screen, HelpScreen)
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_slash_commands_model_mode_compact_tools_cost_mcp() -> None:
    async def scenario() -> None:
        settings = Settings(
            model="fake/model",
            mcp={
                "srv": {"command": ["server"]},
                "off": {"url": "http://127.0.0.1:9999", "enabled": False},
            },
        )
        async with running_app(settings=settings) as (app, pilot, factory):
            session = factory.sessions[0]
            await submit(pilot, app, "/model")
            assert "fake/model" in screen_text(app)
            await submit(pilot, app, "/model other/model")
            assert session.model == "other/model"
            await submit(pilot, app, "/mode")
            assert "ask" in screen_text(app)
            await submit(pilot, app, "/mode plan")
            assert session.mode is Mode.PLAN
            await submit(pilot, app, "/mode bogus")
            assert "Unknown mode" in screen_text(app)
            session.compact_result = True
            await submit(pilot, app, "/compact")
            assert session.compact_calls == 1
            assert "compacted" in screen_text(app)
            session.compact_result = False
            await submit(pilot, app, "/compact")
            assert session.compact_calls == 2
            assert "Nothing to compact" in screen_text(app)
            await submit(pilot, app, "/tools")
            text = screen_text(app)
            assert "custom_tool" in text and "read" in text
            await submit(pilot, app, "/mcp")
            text = screen_text(app)
            assert "srv: enabled" in text and "off: disabled" in text
            await app.emit_event(
                _finish(
                    input_tokens=1280,
                    output_tokens=20,
                    cost_usd=Decimal("0.0123"),
                )
            )
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            await submit(pilot, app, "/cost")
            text = screen_text(app)
            assert "$0.0123" in text
            assert "1280 / 128000 tokens (1%)" in text
            await submit(pilot, app, "/notacommand")
            assert "Unknown command" in screen_text(app)
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_sessions_and_new_and_quit_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
        writer = create_transcript(workspace, "fake/model")
        writer.write_user("saved session title")
        writer.close()
        async with running_app(workspace=workspace) as (app, pilot, factory):
            old = factory.sessions[0]
            await submit(pilot, app, "/sessions")
            text = screen_text(app)
            assert "saved session title" in text
            await submit(pilot, app, "/new", wait=0.15)
            assert len(factory.sessions) == 2
            assert old.closed is True
            assert app.session is factory.sessions[1]
            assert factory.resumes == [None, None]
            assert str(factory.sessions[1].id) in screen_text(app)
            await submit(pilot, app, "/quit", wait=0.2)
            assert factory.sessions[1].closed is True

    asyncio.run(scenario())


def test_file_picker_scans_in_thread_and_inserts_relative_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        (workspace / "a.py").write_text("a")
        (workspace / "sub").mkdir()
        (workspace / "sub" / "b.py").write_text("b")
        for skipped in (".git", "node_modules", ".venv"):
            (workspace / skipped).mkdir()
            (workspace / skipped / "hidden.py").write_text("hidden")
        thread_ids: list[int] = []
        original = scan_workspace_files

        def wrapped(path: Path) -> list[str]:
            thread_ids.append(threading.get_ident())
            return original(path)

        monkeypatch.setattr("yantra.app.tui.app.scan_workspace_files", wrapped)
        async with running_app(workspace=workspace) as (app, pilot, _factory):
            prompt = app.query_one("#prompt", PromptInput)
            prompt.focus()
            await pilot.press("@")  # type: ignore[attr-defined]
            for _ in range(60):
                await pilot.pause(0.02)  # type: ignore[attr-defined]
                if app._files is not None:
                    break
            assert app._files is not None
            assert thread_ids and thread_ids[0] != threading.get_ident()
            assert "a.py" in app._files and "sub/b.py" in app._files
            assert all(
                not path.startswith((".git/", "node_modules/", ".venv/")) for path in app._files
            )
            await pilot.press("b")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert [label for label, _detail in app.query_one("#picker", PickerPopup).rows] == [
                "sub/b.py"
            ]
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert prompt.text == "sub/b.py "
            assert not app.picker_visible
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

        # The scan caps at 5000 files.
        def fake_walk(root: object) -> list[tuple[str, list[str], list[str]]]:
            names = [f"f{i}.py" for i in range(6000)]
            return [(str(root), [], names)]

        monkeypatch.setattr("yantra.app.tui.app.os.walk", fake_walk)
        capped = original(workspace)
        assert len(capped) == 5000

    asyncio.run(scenario())


def test_markup_and_escape_safety() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, _factory):
            payload = "[bold]x[/bold] \x1b[31mred\x1b[0m"
            prompt = app.query_one("#prompt", PromptInput)
            prompt.focus()
            prompt.text = payload
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            await app.emit_event(TextDelta(payload))
            await app.emit_event(Notice("error", payload))
            await app.emit_event(ToolStarted("safe", "shell", {"command": payload}))
            await app.emit_event(
                ToolFinished(
                    call_id="safe",
                    name="shell",
                    arguments={"command": payload},
                    result={"output": payload, "exit_code": 0},
                    is_error=False,
                    seconds=0.1,
                )
            )
            await pilot.pause(0.15)  # type: ignore[attr-defined]
            app_text = screen_text(app)
            assert "[bold]x[/bold]" in app_text
            assert "\x1b" not in app_text
            assert "\x1b" not in app.export_screenshot()
            user_widget = list(app.query(UserMessage))[-1]
            assert "[bold]x[/bold]" in str(user_widget.render())
            markdown = list(app.query(Markdown))[-1]
            assert getattr(markdown, "_open_links", True) is False
            assert "[bold]x[/bold]" in getattr(markdown, "source", "")
            tool = app.query_one(ToolLine)
            tool.focus()
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert "[bold]x[/bold]" in str(tool.render())
            assert "\x1b" not in str(tool.render())
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_clean_text_strips_controls() -> None:
    assert clean_text("[bold]x[/bold]") == "[bold]x[/bold]"
    assert clean_text("a\x1b[31mred\x1b[0mb") == "aredb"
    assert clean_text("a\x00b\x07c") == "abc"
    assert clean_text("line1\nline2", multiline=True) == "line1\nline2"
    assert clean_text("line1\nline2", multiline=False) == "line1 line2"


def test_layout_pinned_scroll_and_new_messages_below() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, factory):
            session = factory.sessions[0]
            session.script = [
                TextDelta("\n\n".join(f"line {i}" for i in range(60))),
                _finish(),
            ]
            await submit(pilot, app, "long output", wait=0.25)
            conversation = app.query_one("#conversation", ConversationView)
            assert conversation.max_scroll_y > 0
            assert conversation.pinned is True
            assert app.query_one("#new-below").display is False
            await pilot.press("pageup")  # type: ignore[attr-defined]
            await pilot.pause(0.15)  # type: ignore[attr-defined]
            assert conversation.pinned is False
            session.script = [TextDelta("new message after scroll"), _finish()]
            await submit(pilot, app, "more", wait=0.2)
            below = app.query_one("#new-below")
            assert below.display is True
            assert "new messages below" in screen_text(app)
            for _ in range(4):
                await pilot.press("pagedown")  # type: ignore[attr-defined]
                await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert conversation.pinned is True
            assert below.display is False
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_quitting_cancels_running_turn_and_closes_session() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, factory):
            session = factory.sessions[0]
            session.wait_cancel = True
            await submit(pilot, app, "long work", wait=0.05)
            assert app._busy is True
            prompt = app.query_one("#prompt", PromptInput)
            prompt.text = ""
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.25)  # type: ignore[attr-defined]
            assert session.cancelled >= 1
            assert session.closed is True

    asyncio.run(scenario())


def test_ctrl_c_clears_input_then_quits() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, factory):
            session = factory.sessions[0]
            prompt = app.query_one("#prompt", PromptInput)
            prompt.focus()
            prompt.text = "draft text"
            await pilot.press("ctrl+c")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert prompt.text == ""
            assert session.closed is False
            await pilot.press("ctrl+c")  # type: ignore[attr-defined]
            await pilot.pause(0.25)  # type: ignore[attr-defined]
            assert session.closed is True

    asyncio.run(scenario())


def test_history_navigation_and_multiline_keys() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, _factory):
            prompt = app.query_one("#prompt", PromptInput)
            prompt.focus()
            await pilot.press("a")  # type: ignore[attr-defined]
            await pilot.press("shift+enter")  # type: ignore[attr-defined]
            await pilot.press("b")  # type: ignore[attr-defined]
            await pilot.press("ctrl+j")  # type: ignore[attr-defined]
            await pilot.press("c")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert prompt.text == "a\nb\nc"
            prompt.text = ""
            await submit(pilot, app, "first", wait=0.05)
            await submit(pilot, app, "second", wait=0.05)
            prompt.focus()
            await pilot.press("up")  # type: ignore[attr-defined]
            await pilot.pause(0.03)  # type: ignore[attr-defined]
            assert prompt.text == "second"
            await pilot.press("up")  # type: ignore[attr-defined]
            await pilot.pause(0.03)  # type: ignore[attr-defined]
            assert prompt.text == "first"
            await pilot.press("down")  # type: ignore[attr-defined]
            await pilot.pause(0.03)  # type: ignore[attr-defined]
            assert prompt.text == "second"
            await pilot.press("down")  # type: ignore[attr-defined]
            await pilot.pause(0.03)  # type: ignore[attr-defined]
            assert prompt.text == ""
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_session_open_and_send_failures_render_actionable_errors() -> None:
    async def scenario() -> None:
        failing_factory = FakeFactory(fail=RuntimeError("bad config"))
        async with running_app(factory=failing_factory) as (app, pilot, _factory):
            text = screen_text(app)
            assert "Could not open session" in text
            assert "bad config" in text
            assert "Check the configuration" in text
            assert app.query_one("#prompt", PromptInput).display is True
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.15)  # type: ignore[attr-defined]

        async with running_app() as (app, pilot, factory):
            session = factory.sessions[0]

            async def explode(text: str) -> TurnFinished:
                session.sent.append(text)
                raise RuntimeError("transport down")

            session.send = explode  # type: ignore[method-assign]
            await submit(pilot, app, "hello", wait=0.15)
            text = screen_text(app)
            assert "Turn failed" in text and "transport down" in text
            assert app._busy is False
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]
            assert session.closed is True

    asyncio.run(scenario())


def test_resume_is_passed_to_session_factory() -> None:
    async def scenario() -> None:
        resume = uuid4()
        async with running_app(resume=resume) as (app, pilot, factory):
            assert factory.resumes == [resume]
            assert str(resume) in screen_text(app)
            await pilot.press("ctrl+d")
            await pilot.pause(0.1)

    asyncio.run(scenario())


def test_unmount_closes_session_without_explicit_quit() -> None:
    async def scenario() -> None:
        factory = FakeFactory()
        async with running_app(factory=factory):
            session = factory.sessions[0]
            assert session.closed is False
        assert session.closed is True

    asyncio.run(scenario())


def test_light_and_no_color_themes(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        monkeypatch.delenv("NO_COLOR", raising=False)
        monkeypatch.setenv("YANTRA_THEME", "light")
        async with running_app() as (app, pilot, _factory):
            assert app.theme == "yantra-light"
            assert app.current_theme.dark is False
            assert app.current_theme.primary == "#2563eb"
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

        monkeypatch.setenv("NO_COLOR", "1")
        monkeypatch.delenv("YANTRA_THEME", raising=False)
        async with running_app() as (app, pilot, _factory):
            assert app.theme == "yantra-mono"
            theme = app.current_theme
            assert theme.primary == theme.foreground
            assert theme.success == theme.foreground
            assert theme.error == theme.foreground
            svg = app.export_screenshot()
            assert "#7aa2f7" not in svg.lower()
            assert "#2563eb" not in svg.lower()
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_5000_deltas_finish_under_five_seconds() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, factory):
            session = factory.sessions[0]
            session.script = [TextDelta("x") for _ in range(5000)]
            prompt = app.query_one("#prompt", PromptInput)
            prompt.focus()
            prompt.text = "perf"
            started = time.perf_counter()
            await pilot.press("enter")  # type: ignore[attr-defined]
            deadline = started + 5.5
            while app._busy and time.perf_counter() < deadline:
                await pilot.pause(0.01)  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            elapsed = time.perf_counter() - started
            assert elapsed < 5.0, f"5000 deltas took {elapsed:.2f}s"
            markdown = list(app.query(Markdown))[-1]
            assert len(getattr(markdown, "source", "")) == 5000
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_notice_levels_and_error_guidance() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, _factory):
            await app.emit_event(Notice("info", "all good"))
            await app.emit_event(Notice("warning", "be careful"))
            await app.emit_event(Notice("error", "it broke"))
            await app.emit_event(Notice("error", "Set OPENAI_API_KEY and retry"))
            await pilot.pause(0.1)  # type: ignore[attr-defined]
            text = screen_text(app)
            assert "all good" in text
            assert "be careful" in text
            assert "it broke" in text
            assert "Check the configuration or command and try again" in text
            assert "Set OPENAI_API_KEY and retry" in text
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_resume_renders_history_title_prompt_history_and_skips_system() -> None:
    async def scenario() -> None:
        resume = uuid4()
        history = (
            Message(role=MessageRole.SYSTEM, content=(TextContent(text="hidden system"),)),
            Message(role=MessageRole.USER, content=(TextContent(text="fix the greeting"),)),
            Message(
                role=MessageRole.ASSISTANT,
                content=(TextContent(text="Checking the file first."),),
                tool_calls=(
                    ToolCall(call_id="c1", name="shell", arguments={"command": "echo hi"}),
                ),
            ),
            Message(
                role=MessageRole.TOOL,
                tool_result=ToolResult(
                    call_id="c1", name="shell", result={"output": "hi\n", "exit_code": 0}
                ),
            ),
            Message(
                role=MessageRole.ASSISTANT,
                content=(TextContent(text="Done."),),
                tool_calls=(ToolCall(call_id="c2", name="read", arguments={"path": "src/a.py"}),),
            ),
        )
        factory = FakeFactory(history=history)
        async with running_app(factory=factory, resume=resume) as (app, pilot, _factory):
            await pilot.pause(0.1)  # type: ignore[attr-defined]
            text = screen_text(app)
            assert "hidden system" not in text
            assert "fix the greeting" in text
            assert "Checking the file first." in text
            assert "Done." in text
            assert "echo hi" in text
            assert "no result recorded" in text
            assert "Resumed session" in text and str(resume) in text
            assert app._prompt_history == ["fix the greeting"]
            assert app._title == "fix the greeting" and app._title_set is True
            assert "fix the greeting" in screen_text(app)
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_resume_history_limit_notice_skips_old_messages() -> None:
    async def scenario() -> None:
        resume = uuid4()
        history = (
            Message(role=MessageRole.USER, content=(TextContent(text="old hidden message"),)),
            *(
                Message(role=MessageRole.SYSTEM, content=(TextContent(text="system hidden"),))
                for _ in range(200)
            ),
        )
        factory = FakeFactory(history=history)
        async with running_app(factory=factory, resume=resume) as (app, pilot, _factory):
            await pilot.pause(0.1)  # type: ignore[attr-defined]
            text = screen_text(app)
            assert "Showing the last 200 of 201 messages." in text
            assert "old hidden message" not in text
            assert "system hidden" not in text
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_session_picker_opens_switches_and_closes_on_typing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
        first = create_transcript(workspace, "fake/model")
        first_id = first.id
        first.write_user("older session")
        first.close()
        second = create_transcript(workspace, "fake/model")
        second_id = second.id
        second.write_user("newer session")
        second.close()
        history = (
            Message(role=MessageRole.USER, content=(TextContent(text="switched history"),)),
            Message(role=MessageRole.ASSISTANT, content=(TextContent(text="switched answer"),)),
        )
        factory = FakeFactory(history=history)
        async with running_app(workspace=workspace, factory=factory) as (app, pilot, _factory):
            old = factory.sessions[0]
            old.id = first_id
            await submit(pilot, app, "/sessions", wait=0.1)
            picker = app.query_one("#picker", PickerPopup)
            assert app._picker_kind == "session"
            assert "Sessions in this folder · Enter to open" in screen_text(app)
            assert len(picker.rows) == 2
            labels = [label for label, _detail in picker.rows]
            assert labels == ["newer session", "older session"]
            details = [detail for _label, detail in picker.rows]
            assert any("· current" in detail for detail in details)
            assert all(re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", detail) for detail in details)
            target = second_id
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.2)  # type: ignore[attr-defined]
            assert not app.picker_visible
            assert factory.resumes[-1] == target
            assert old.closed is True
            assert app.session is factory.sessions[1]
            assert "switched history" in screen_text(app)
            assert "Resumed session" in screen_text(app)

            app.session.id = second_id  # type: ignore[union-attr]
            await submit(pilot, app, "/sessions", wait=0.1)
            current_index = next(
                index
                for index, (_label, detail) in enumerate(picker.rows)
                if app._picker_sessions[index] == second_id and "· current" in detail
            )
            while app._picker_selected != current_index:
                await pilot.press("down")  # type: ignore[attr-defined]
                await pilot.pause(0.03)  # type: ignore[attr-defined]
            session_count = len(factory.sessions)
            await pilot.press("tab")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]
            assert not app.picker_visible
            assert len(factory.sessions) == session_count

            await submit(pilot, app, "/sessions", wait=0.1)
            assert app._picker_kind == "session"
            await pilot.press("x")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert not app.picker_visible
            assert app.query_one("#prompt", PromptInput).text == "x"
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_session_picker_factory_failure_keeps_old_session_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
        writer = create_transcript(workspace, "fake/model")
        writer.write_user("saved elsewhere")
        writer.close()
        async with running_app(workspace=workspace) as (app, pilot, factory):
            old = factory.sessions[0]
            factory.fail = RuntimeError("session locked elsewhere")
            await submit(pilot, app, "/sessions", wait=0.1)
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.15)  # type: ignore[attr-defined]
            assert app.session is old
            assert old.closed is False
            text = screen_text(app)
            assert "Could not open session" in text
            assert "session locked elsewhere" in text
            await submit(pilot, app, "still usable", wait=0.15)
            assert old.sent == ["still usable"]
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_mode_picker_and_model_slash_accept() -> None:
    async def scenario() -> None:
        async with running_app() as (app, pilot, factory):
            session = factory.sessions[0]
            prompt = app.query_one("#prompt", PromptInput)
            prompt.focus()
            await pilot.press("shift+tab")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert session.mode is Mode.AUTO_EDIT
            await submit(pilot, app, "/mode", wait=0.1)
            assert app._picker_kind == "mode"
            picker = app.query_one("#picker", PickerPopup)
            assert picker.rows == [
                ("ask", "approve every change and command"),
                ("auto-edit", "edits run, commands ask"),
                ("plan", "read only"),
                ("full", "no approvals"),
            ]
            assert app._picker_selected == 1
            await pilot.press("down")  # type: ignore[attr-defined]
            await pilot.press("down")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert app._confirm_visible is True
            assert session.mode is Mode.AUTO_EDIT
            await pilot.press("y")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]
            assert session.mode is Mode.FULL
            assert not app.picker_visible

            prompt.text = ""
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            prompt.focus()
            await pilot.press("/")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            await pilot.press("m")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert [label for label, _detail in picker.rows] == ["/model", "/mode", "/mcp"]
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]
            assert prompt.text == "/model "
            assert session.models == []
            assert not app.picker_visible
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_welcome_view_layout_sizes_and_removed_after_message() -> None:
    async def check_layout(size: tuple[int, int]) -> None:
        async with running_app(size=size) as (app, pilot, _factory):
            width, height = size
            assert app.query(WelcomeView)
            text = screen_text(app)
            assert "yantra" in text
            assert "model fake/model" in text
            assert "mode ask (Shift+Tab to change)" in text
            assert "/ commands @ files F1 keys" in text
            assert "Ready. Type" not in text
            header = app.query_one("#header", Static)
            conversation = app.query_one("#conversation", ConversationView)
            prompt = app.query_one("#prompt", PromptInput)
            status = app.query_one("#status", Static)
            for widget in (header, conversation, prompt, status):
                assert widget.region.x >= 0 and widget.region.right <= width
                assert widget.region.y >= 0 and widget.region.bottom <= height
            assert header.region.bottom <= conversation.region.y
            assert conversation.region.bottom <= prompt.region.y
            assert prompt.region.bottom <= status.region.y
            assert status.region.bottom == height
            await submit(pilot, app, "hello welcome", wait=0.15)
            assert not app.query(WelcomeView)
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    async def scenario() -> None:
        await check_layout((60, 18))
        await check_layout((200, 50))

    asyncio.run(scenario())


def test_prompt_border_and_height_tracks_wrapping() -> None:
    async def scenario() -> None:
        async with running_app(size=(80, 24)) as (app, _pilot, _factory):
            prompt = app.query_one("#prompt", PromptInput)
            assert prompt.region.height == 3
            prompt.text = "a\nb\nc"
            await _pilot.pause(0.05)  # type: ignore[attr-defined]
            assert prompt.region.height == 5
            prompt.text = "word " * 80
            await _pilot.pause(0.05)  # type: ignore[attr-defined]
            wrapped = prompt.wrapped_document.height
            assert prompt.region.height == min(6, wrapped) + 2
            assert prompt.region.height <= 8
            prompt.text = ""
            await _pilot.pause(0.05)  # type: ignore[attr-defined]
            assert prompt.region.height == 3
            await _pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await _pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_tool_line_previews_counts_and_expand_class() -> None:
    async def scenario() -> None:
        async with running_app(size=(100, 30)) as (app, pilot, _factory):
            await app.emit_event(ToolStarted("s8", "shell", {"command": "seq 8"}))
            await app.emit_event(
                ToolFinished(
                    call_id="s8",
                    name="shell",
                    arguments={"command": "seq 8"},
                    result={
                        "output": "\n".join(f"line {index}" for index in range(1, 9)),
                        "exit_code": 0,
                    },
                    is_error=False,
                    seconds=0.5,
                )
            )
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            shell = [tool for tool in app.query(ToolLine) if tool.call_id == "s8"][0]
            collapsed = str(shell.render())
            assert "line 8" in collapsed and "line 6" in collapsed
            assert "line 5" not in collapsed
            assert "… 5 more lines, Enter to expand" in collapsed
            assert "exit 0" in collapsed and "0.5s" in collapsed
            shell.focus()
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert "expanded" in shell.classes
            expanded = str(shell.render())
            assert "line 1" in expanded and "line 8" in expanded
            assert "Enter to expand" not in expanded

            write_args = {
                "path": "src/b.py",
                "content": "\n".join(f"line{index}" for index in range(1, 9)),
            }
            await app.emit_event(ToolStarted("w8", "write", write_args))
            await app.emit_event(
                ToolFinished(
                    call_id="w8",
                    name="write",
                    arguments=write_args,
                    result={"ok": True},
                    is_error=False,
                    seconds=0.1,
                )
            )
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            write_tool = [tool for tool in app.query(ToolLine) if tool.call_id == "w8"][0]
            preview = str(write_tool.render())
            assert "+8" in preview and "-0" in preview
            assert "+line1" in preview and "+line6" in preview
            assert "+line7" not in preview
            assert "… 2 more lines, Enter to expand" in preview
            write_tool.focus()
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.05)  # type: ignore[attr-defined]
            assert "expanded" in write_tool.classes
            assert "+line7" in str(write_tool.render())
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_approval_panel_six_line_command_footer_visible_at_20_rows() -> None:
    async def scenario() -> None:
        clock = FakeClock()
        async with running_app(size=(80, 20), clock=clock) as (app, pilot, _factory):
            command = "\n".join(f"echo approval line {index}" for index in range(1, 7))
            await app.emit_event(
                ApprovalNeeded(
                    request_id=uuid4(),
                    tool_name="shell",
                    arguments={"command": command},
                    summary="Run six lines",
                    diff=None,
                    expires_at=datetime.now(UTC) + timedelta(minutes=5),
                )
            )
            await pilot.pause(0.1)  # type: ignore[attr-defined]
            panel = app.query_one("#approval", ApprovalPanel)
            body = app.query_one("#approval-body")
            footer = app.query_one("#approval-footer", Static)
            status = app.query_one("#status", Static)
            assert panel.display
            assert panel.region.bottom <= 20
            assert body.region.height <= 12
            assert "echo approval line 6" in screen_text(app)
            assert footer.region.height >= 1
            assert footer.region.bottom <= status.region.y
            assert status.region.bottom == 20
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.15)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_status_bar_right_alignment_and_cost_dropped_below_70_columns() -> None:
    async def scenario() -> None:
        async with running_app(size=(100, 30)) as (app, pilot, _factory):
            await app.emit_event(_finish(cost_usd=Decimal("0.0123")))
            await pilot.pause(0.1)  # type: ignore[attr-defined]
            rendered = app.query_one("#status", Static).render()
            plain = str(rendered)
            assert "$0.0123" in plain
            assert plain.rstrip().endswith("sandbox on")
            assert plain.startswith("ask")
            assert "fake/model" in plain
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

        async with running_app(size=(60, 18)) as (app, pilot, _factory):
            await app.emit_event(_finish(cost_usd=Decimal("0.0123")))
            await pilot.pause(0.1)  # type: ignore[attr-defined]
            plain = str(app.query_one("#status", Static).render())
            assert "$0.0123" not in plain
            assert "0% ctx" in plain
            assert "sandbox on" in plain
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())
