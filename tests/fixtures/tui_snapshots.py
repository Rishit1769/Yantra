"""Render 100x30 SVG screenshots of the Yantra terminal UI.

Usage:
    python tests/fixtures/tui_snapshots.py <output-folder>
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from textual.pilot import Pilot  # noqa: E402

from yantra.app.events import (  # noqa: E402
    AppEvent,
    ApprovalAnswer,
    ApprovalNeeded,
    Notice,
    TextDelta,
    ToolFinished,
    ToolStarted,
    TurnFinished,
)
from yantra.app.session import EmitCallback  # noqa: E402
from yantra.app.settings import Mode, ProviderSettings, Settings  # noqa: E402
from yantra.app.transcript import create_transcript  # noqa: E402
from yantra.app.tui.app import SessionFactory, YantraApp  # noqa: E402
from yantra.app.tui.widgets import PromptInput, ToolLine  # noqa: E402
from yantra.core.messages import (  # noqa: E402
    Message,
    MessageRole,
    TextContent,
    ToolCall,
    ToolResult,
)

SIZE = (100, 30)
STATES = ("welcome", "streaming", "tools", "approval", "slash", "resumed", "sessions", "setup")
_CURRENT_SESSION_ID = UUID("11111111-1111-1111-1111-111111111111")
_OTHER_SESSION_IDS = (
    UUID("22222222-2222-2222-2222-222222222222"),
    UUID("33333333-3333-3333-3333-333333333333"),
)
_BUILTIN_PROVIDERS = (
    "ollama",
    "openai",
    "anthropic",
    "gemini",
    "openrouter",
    "deepseek",
    "opencode-zen",
    "opencode-go",
)


def _finish() -> TurnFinished:
    return TurnFinished(
        ok=True,
        reason="final_response",
        output="",
        input_tokens=None,
        output_tokens=None,
        cost_usd=None,
        error=None,
    )


class _Session:
    def __init__(self, emit: EmitCallback) -> None:
        self._emit: EmitCallback = emit
        self.id: UUID = uuid4()
        self.model = "fake/snapshot-model"
        self.mode = Mode.ASK
        self.busy = False
        self.context_used = 4096
        self.script: list[AppEvent] = []
        self.hold: asyncio.Event | None = None
        self.history: tuple[Message, ...] = ()

    async def _call_emit(self, event: AppEvent) -> None:
        await self._emit(event)

    def set_mode(self, mode: Mode | str) -> None:
        self.mode = mode if isinstance(mode, Mode) else Mode(mode)

    def set_model(self, ref: str) -> None:
        self.model = ref

    def answer(self, request_id: object, answer: ApprovalAnswer) -> bool:
        del request_id, answer
        return True

    def cancel(self) -> None:
        if self.hold is not None:
            self.hold.set()

    async def send(self, text: str) -> TurnFinished:
        del text
        self.busy = True
        try:
            events = self.script
            self.script = []
            for event in events:
                await self._call_emit(event)
            if self.hold is not None:
                event = self.hold
                self.hold = None
                await event.wait()
            await self._call_emit(_finish())
            return _finish()
        finally:
            self.busy = False

    async def compact(self) -> bool:
        return False

    async def aclose(self) -> None:
        return None


def _factory(
    *,
    history: tuple[Message, ...] = (),
    session_id: UUID | None = None,
) -> tuple[SessionFactory, list[_Session]]:
    sessions: list[_Session] = []

    async def build(
        settings: Settings,
        workspace: Path,
        *,
        emit: EmitCallback,
        resume: UUID | None = None,
    ) -> _Session:
        del settings, workspace, resume
        session = _Session(emit)
        if session_id is not None:
            session.id = session_id
        session.history = history
        sessions.append(session)
        return session

    return build, sessions


def _resumed_history() -> tuple[Message, ...]:
    return (
        Message(
            role=MessageRole.USER, content=(TextContent(text="Review how cancellation works"),)
        ),
        Message(
            role=MessageRole.ASSISTANT,
            content=(TextContent(text="Checking the session cancellation path first."),),
            tool_calls=(
                ToolCall(
                    call_id="r1", name="read", arguments={"path": "src/yantra/app/session.py"}
                ),
            ),
        ),
        Message(
            role=MessageRole.TOOL,
            tool_result=ToolResult(
                call_id="r1",
                name="read",
                result={"output": "def cancel(self): ...\n", "exit_code": 0},
            ),
        ),
        Message(
            role=MessageRole.ASSISTANT,
            content=(
                TextContent(text="Cancellation records the result before emitting `ToolFinished`."),
            ),
        ),
    )


def _seed_transcripts(workspace: Path) -> None:
    for identifier, title in (
        (_CURRENT_SESSION_ID, "Fix greeting and tests"),
        (_OTHER_SESSION_IDS[0], "Review cancellation flow"),
        (_OTHER_SESSION_IDS[1], "Refactor session picker"),
    ):
        writer = create_transcript(workspace, "fake/snapshot-model", session_id=identifier)
        writer.write_user(title)
        writer.close()


async def _shutdown(app: YantraApp, pilot: Pilot[int]) -> None:
    await app.shutdown()
    app.exit(0)
    await pilot.pause(0.05)


async def _capture_state(name: str, folder: Path) -> Path:
    if name == "setup":
        providers = {
            provider: ProviderSettings(kind="openai-compatible") for provider in _BUILTIN_PROVIDERS
        }
        settings = Settings(model="openai/gpt-4.1-mini", providers=providers)
        factory, _sessions = _factory()
        app = YantraApp(settings, ROOT, session_factory=factory)  # type: ignore[arg-type]
        async with app.run_test(size=SIZE) as pilot:
            await pilot.pause(0.1)
            svg = app.export_screenshot(title=name)
            path = folder / f"{name}.svg"
            path.write_text(svg, encoding="utf-8")
            await _shutdown(app, pilot)
            return path

    settings = Settings(model="fake/snapshot-model", context_window=128000)
    resume: UUID | None = None
    if name == "resumed":
        resume = uuid4()
        factory, sessions = _factory(history=_resumed_history(), session_id=resume)
        app = YantraApp(settings, ROOT, resume=resume, session_factory=factory)  # type: ignore[arg-type]
    elif name == "sessions":
        factory, sessions = _factory(session_id=_CURRENT_SESSION_ID)
        app = YantraApp(settings, ROOT, session_factory=factory)  # type: ignore[arg-type]
    else:
        factory, sessions = _factory()
        app = YantraApp(settings, ROOT, session_factory=factory)  # type: ignore[arg-type]
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause(0.1)
        session = sessions[0] if sessions else _Session(app.emit_event)
        prompt = app.query_one("#prompt", PromptInput)
        if name == "welcome":
            await pilot.pause(0.05)
        elif name == "streaming":
            hold = asyncio.Event()
            session.hold = hold
            session.script = [
                TextDelta(
                    "I am reading `src/yantra/app/session.py` and checking how "
                    "turn cancellation is wired.\n\nThe current flow records "
                    "each tool result before emitting `ToolFinished`, so the UI "
                    "can rely on the event stream."
                )
            ]
            prompt.focus()
            prompt.text = "Review how cancellation works"
            await pilot.pause(0.02)
            await pilot.press("enter")
            await pilot.pause(0.2)
        elif name == "tools":
            session.script = [
                TextDelta("Checking the project, then updating `src/a.py`."),
                ToolStarted("r1", "read", {"path": "src/a.py"}),
                ToolFinished(
                    call_id="r1",
                    name="read",
                    arguments={"path": "src/a.py"},
                    result={"output": "print('hello')\n"},
                    is_error=False,
                    seconds=0.2,
                ),
                ToolStarted("s1", "shell", {"command": "npm test"}),
                ToolFinished(
                    call_id="s1",
                    name="shell",
                    arguments={"command": "npm test"},
                    result={
                        "output": "\n".join(f"test line {index}" for index in range(1, 9)),
                        "exit_code": 0,
                    },
                    is_error=False,
                    seconds=3.2,
                ),
                ToolStarted(
                    "w1",
                    "edit",
                    {
                        "path": "src/a.py",
                        "old_text": "print('hello')",
                        "new_text": "print('hello world')",
                    },
                ),
                ToolFinished(
                    call_id="w1",
                    name="edit",
                    arguments={
                        "path": "src/a.py",
                        "old_text": "print('hello')",
                        "new_text": "print('hello world')",
                    },
                    result={"ok": True},
                    is_error=False,
                    seconds=0.1,
                ),
            ]
            prompt.focus()
            prompt.text = "Fix the greeting and run the tests"
            await pilot.pause(0.02)
            await pilot.press("enter")
            await pilot.pause(0.25)
            for tool in app.query(ToolLine):
                if tool.call_id == "w1":
                    tool.action_toggle_expanded()
            await pilot.pause(0.1)
        elif name == "approval":
            approval = ApprovalNeeded(
                request_id=uuid4(),
                tool_name="shell",
                arguments={
                    "command": (
                        "npm test -- --runInBand\n"
                        "npm run lint\n"
                        "npm run typecheck\n"
                        "npm run build\n"
                        "echo done line 5\n"
                        "echo done line 6"
                    )
                },
                summary="Run the checks",
                diff=None,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
            await app.emit_event(Notice("warning", "This command needs your approval."))
            await app.emit_event(approval)
            await pilot.pause(0.1)
        elif name == "slash":
            prompt.focus()
            prompt.text = "/"
            app.on_input_changed(prompt.text)
            await pilot.pause(0.1)
        elif name == "sessions":
            prompt.focus()
            prompt.text = "/sessions"
            await pilot.pause(0.02)
            await pilot.press("enter")
            await pilot.pause(0.15)

        svg = app.export_screenshot(title=name)
        path = folder / f"{name}.svg"
        path.write_text(svg, encoding="utf-8")
        await _shutdown(app, pilot)
        return path


async def capture_snapshots(folder: Path) -> list[Path]:
    """Write the SVG screenshots into ``folder`` and return their paths."""
    folder.mkdir(parents=True, exist_ok=True)
    previous = os.environ.get("XDG_DATA_HOME")
    with tempfile.TemporaryDirectory() as data_home:
        os.environ["XDG_DATA_HOME"] = data_home
        try:
            _seed_transcripts(ROOT)
            paths: list[Path] = []
            for name in STATES:
                paths.append(await _capture_state(name, folder))
            return paths
        finally:
            if previous is None:
                os.environ.pop("XDG_DATA_HOME", None)
            else:
                os.environ["XDG_DATA_HOME"] = previous


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="directory to write SVG snapshots into")
    args = parser.parse_args(argv)
    paths = asyncio.run(capture_snapshots(args.folder))
    for path in paths:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
