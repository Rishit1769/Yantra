"""Full-screen Textual application for the Yantra coding-agent harness."""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final, Literal, Protocol, cast
from uuid import UUID

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import Static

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
from yantra.app.providers import provider_status
from yantra.app.session import HarnessSession
from yantra.app.settings import Mode, Settings
from yantra.app.transcript import list_sessions
from yantra.app.tui.approval import (
    ApprovalPanel,
    ApprovalQueue,
    answer_for_key,
)
from yantra.app.tui.dialogs import ConfirmPanel, HelpScreen, SetupView
from yantra.app.tui.theme import all_themes, selected_theme_name
from yantra.app.tui.widgets import (
    SPINNER_FRAMES,
    AssistantMessage,
    ConversationView,
    HeaderBar,
    NoticeLine,
    PickerPopup,
    PromptInput,
    QueuedLine,
    ReasoningLine,
    StatusBar,
    StreamingWriter,
    ToolLine,
    UserMessage,
    WelcomeView,
    clean_text,
    clip,
    iter_tool_names,
    theme_color,
)

SessionFactory = Callable[..., Awaitable["SessionLike"]]

_SLASH_COMMANDS: Final = (
    ("/help", "show keys and commands"),
    ("/model", "show or change the model"),
    ("/mode", "show or change the mode"),
    ("/sessions", "list saved sessions"),
    ("/new", "start a fresh session"),
    ("/compact", "compact conversation history"),
    ("/mcp", "show configured MCP servers"),
    ("/tools", "list available tools"),
    ("/cost", "show cost and context usage"),
    ("/quit", "close the session and quit"),
)
_SKIP_DIRS: Final = frozenset({".git", "node_modules", ".venv"})
_MAX_FILES: Final = 5000
_SPINNER: Final = SPINNER_FRAMES
_AT_PATTERN: Final = re.compile(r"(?:^|\s)@([^\s]*)$")
_AT_TOKEN: Final = re.compile(r"(^|\s)@[^\s]*$")
_MODE_CYCLE: Final = (Mode.ASK, Mode.AUTO_EDIT, Mode.PLAN)
_BASE_TOOLS: Final = ("read", "glob", "grep", "write", "edit", "shell")
_CTRL_C_WINDOW: Final = 2.0


class SessionLike(Protocol):
    """Public harness session surface used by the terminal UI."""

    @property
    def id(self) -> UUID: ...

    @property
    def model(self) -> str: ...

    @property
    def mode(self) -> Mode: ...

    @property
    def busy(self) -> bool: ...

    @property
    def context_used(self) -> int: ...

    def set_mode(self, mode: Mode | str) -> None: ...

    def set_model(self, ref: str) -> None: ...

    def answer(self, request_id: UUID | str, answer: ApprovalAnswer) -> bool: ...

    def cancel(self) -> None: ...

    async def send(self, text: str) -> object: ...

    async def compact(self) -> bool: ...

    async def aclose(self) -> None: ...


def _error_text(exc: BaseException) -> str:
    message = getattr(exc, "message", None)
    text = message if isinstance(message, str) and message else str(exc)
    return clean_text(text or type(exc).__name__, multiline=False)[:400]


def _short_workspace(workspace: Path) -> str:
    text = str(workspace)
    home = str(Path.home())
    if text == home:
        return "~"
    if text.startswith(home + os.sep):
        return "~" + text[len(home) :]
    return text


def _relative_time(stamp: datetime, now: datetime) -> str:
    try:
        seconds = max(0, int((now - stamp).total_seconds()))
    except (TypeError, ValueError):
        return "just now"
    if seconds < 60:
        return "just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def _message_role(message: object) -> str:
    role = getattr(message, "role", "")
    value = getattr(role, "value", role)
    return value if isinstance(value, str) else ""


def _message_text(message: object) -> str:
    content = getattr(message, "content", ())
    if not isinstance(content, Sequence):
        return ""
    chunks: list[str] = []
    for block in cast(Sequence[object], content):
        text = getattr(block, "text", None)
        if isinstance(text, str):
            chunks.append(text)
    return "\n".join(chunks)


def scan_workspace_files(workspace: Path) -> list[str]:
    """List up to 5000 workspace files, skipping VCS and dependency directories."""
    results: list[str] = []
    try:
        for root, dirs, files in os.walk(workspace):
            dirs[:] = sorted(name for name in dirs if name not in _SKIP_DIRS)
            for filename in sorted(files):
                path = Path(root) / filename
                try:
                    relative = path.relative_to(workspace).as_posix()
                except ValueError:
                    continue
                results.append(relative)
                if len(results) >= _MAX_FILES:
                    results.sort()
                    return results
    except OSError:
        pass
    results.sort()
    return results


class YantraApp(App[int]):
    """Quiet, dense terminal UI over one harness session."""

    TITLE = "yantra"
    CSS_PATH = "styles.tcss"
    BINDINGS = [
        Binding("escape", "escape", "Cancel", priority=True, show=False),
        Binding("shift+tab", "cycle_mode", "Cycle mode", priority=True, show=False),
        Binding("ctrl+c", "ctrl_c", "Clear or quit", priority=True, show=False),
        Binding("ctrl+d", "ctrl_d", "Quit when empty", priority=True, show=False),
        Binding("pageup", "scroll_up_page", "Scroll up", priority=True, show=False),
        Binding("pagedown", "scroll_down_page", "Scroll down", priority=True, show=False),
        Binding("f1", "show_help", "Help", priority=True, show=False),
    ]

    def __init__(
        self,
        settings: Settings,
        workspace: str | Path,
        *,
        resume: UUID | None = None,
        session_factory: SessionFactory = HarnessSession.open,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__()
        self.settings = settings
        self.workspace = Path(workspace).expanduser().resolve()
        self.resume = resume
        self.session_factory = session_factory
        self._clock = clock
        try:
            statuses: tuple[tuple[str, bool, str], ...] = provider_status(settings)
        except Exception as exc:
            statuses = (("config", False, f"could not check providers: {_error_text(exc)}"),)
        self._statuses = statuses
        self._setup = settings.model is None
        if settings.model is not None:
            provider = settings.model.split("/", 1)[0]
            for name, ready, _hint in statuses:
                if name == provider and not ready:
                    self._setup = True
                    break
        if resume is not None and settings.model is None:
            self._setup = False
        try:
            for theme in all_themes():
                self.register_theme(theme)
            self.theme = selected_theme_name()
        except Exception:
            pass

        self.session: SessionLike | None = None
        self._session_closed = False
        self._shutting_down = False
        self._shutdown_done = False
        self._shutdown_task: asyncio.Task[None] | None = None
        self._mode: Mode = settings.mode
        self._context_used = 0
        self._last_input_tokens: int | None = None
        self._last_output_tokens: int | None = None
        self._total_cost = Decimal(0)
        self._cost_known = False
        self._title = "new session"
        self._title_set = False
        self._busy = False
        self._turn_started = 0.0
        self._turn_task: asyncio.Task[None] | None = None
        self._spinner_index = 0
        self._timer: Timer | None = None
        self._queued: list[str] = []
        self._turn_text_seen = False
        self._last_error_notice = ""
        self._stream_writer: StreamingWriter | None = None
        self._assistant_widget: AssistantMessage | None = None
        self._reasoning_widget: ReasoningLine | None = None
        self._tools: dict[str, ToolLine] = {}
        self._approvals = ApprovalQueue(clock)
        self._confirm_visible = False
        self._prompt_history: list[str] = []
        self._history_pos = 0
        self._history_draft = ""
        self._files: list[str] | None = None
        self._file_scan_task: asyncio.Task[None] | None = None
        self._picker_kind: Literal["slash", "file", "session", "mode"] | None = None
        self._picker_items: list[tuple[str, str]] = []
        self._picker_sessions: list[UUID] = []
        self._picker_selected = 0
        self._picker_header = ""
        self._ctrl_c_armed = False
        self._ctrl_c_at = 0.0

    # ------------------------------------------------------------------ layout

    def compose(self) -> ComposeResult:
        header = HeaderBar()
        conversation = ConversationView()
        below = Static("↓ new messages below", id="new-below", markup=False)
        picker = PickerPopup()
        queued = QueuedLine()
        prompt = PromptInput()
        approval = ApprovalPanel()
        confirm = ConfirmPanel()
        status = StatusBar()
        if self._setup:
            for widget in (header, conversation, below, prompt, status):
                widget.display = False
        yield header
        yield conversation
        yield below
        yield picker
        yield queued
        yield prompt
        yield approval
        yield confirm
        yield status
        if self._setup:
            yield SetupView(
                self._statuses,
                settings=self.settings,
                workspace=self.workspace,
            )

    async def on_mount(self) -> None:
        if self._setup:
            try:
                self.query_one("#setup", SetupView).focus()
            except Exception:
                pass
            return
        for selector in ("#header", "#conversation", "#prompt", "#status"):
            try:
                self.query_one(selector).display = True
            except Exception:
                pass
        below = self.query_one("#new-below", Static)
        below.display = False
        try:
            await self._open_session(resume=self.resume)
        except Exception as exc:
            await self._append_notice("error", f"Could not open session: {_error_text(exc)}")
        self._refresh_header()
        self._refresh_status()
        try:
            self.prompt.focus()
        except Exception:
            pass
        self._timer = self.set_interval(0.1, self._tick)

    async def on_unmount(self) -> None:
        await self.shutdown()

    async def _open_session(self, *, resume: UUID | None) -> None:
        session = await self.session_factory(
            self.settings,
            self.workspace,
            emit=self.emit_event,
            resume=resume,
        )
        self.session = session
        self._session_closed = False
        self._mode = self.session.mode
        used = getattr(self.session, "context_used", 0)
        self._context_used = used if isinstance(used, int) else 0
        self._refresh_header()
        self._refresh_status()
        await self._install_welcome()
        if resume is not None:
            await self._render_history(getattr(session, "history", ()))
            await self._append_notice("info", f"Resumed session {resume}.")
            try:
                self.conversation.scroll_to_bottom()
            except Exception:
                pass

    def _welcome_recent(self) -> list[tuple[str, str]]:
        try:
            summaries = list_sessions(self.workspace)
        except Exception:
            return []
        now = datetime.now(UTC)
        recent: list[tuple[str, str]] = []
        current = self.session.id if self.session is not None else None
        started = [item for item in summaries if item.id != current and item.title != "(untitled)"]
        for summary in started[:3]:
            title = clean_text(getattr(summary, "title", "") or "untitled", multiline=False)
            stamp = getattr(summary, "updated", None)
            relative = _relative_time(stamp, now) if isinstance(stamp, datetime) else "just now"
            recent.append((title, relative))
        return recent

    def _welcome_fields(self) -> dict[str, object]:
        session = self.session
        model = session.model if session is not None else self.settings.model
        return {
            "model": clean_text(model, multiline=False),
            "mode": self._mode.value,
            "sandbox": self.settings.sandbox.enabled,
            "workspace": _short_workspace(self.workspace),
            "recent": self._welcome_recent(),
        }

    def _make_welcome(self) -> WelcomeView:
        fields = self._welcome_fields()
        return WelcomeView(
            model=cast(str, fields["model"]),
            mode=cast(str, fields["mode"]),
            sandbox=bool(fields["sandbox"]),
            workspace=cast(str, fields["workspace"]),
            recent=cast(list[tuple[str, str]], fields["recent"]),
        )

    async def _remove_welcome(self) -> None:
        try:
            welcome_widgets = list(self.conversation.query(WelcomeView))
        except Exception:
            return
        for widget in welcome_widgets:
            try:
                await widget.remove()
            except Exception:
                pass

    async def _install_welcome(self) -> None:
        try:
            await self._remove_welcome()
            await self.conversation.mount(self._make_welcome())
        except Exception:
            pass

    def _refresh_welcome(self) -> None:
        try:
            welcome = self.query_one(WelcomeView)
        except Exception:
            return
        fields = self._welcome_fields()
        welcome.update_view(
            model=cast(str, fields["model"]),
            mode=cast(str, fields["mode"]),
            sandbox=bool(fields["sandbox"]),
            workspace=cast(str, fields["workspace"]),
            recent=cast(list[tuple[str, str]], fields["recent"]),
        )

    async def _render_history(self, history: object) -> None:
        if not isinstance(history, Sequence) or isinstance(history, (str, bytes)):
            return
        items = list(cast(Sequence[object], history))
        if len(items) > 200:
            await self._append_notice("info", f"Showing the last 200 of {len(items)} messages.")
            items = items[-200:]
        results: dict[str, object] = {}
        for message in items:
            if _message_role(message) != "tool":
                continue
            result = getattr(message, "tool_result", None)
            call_id = getattr(result, "call_id", None)
            if result is not None and isinstance(call_id, str) and call_id:
                results[call_id] = result
        accent = ""
        try:
            accent = theme_color(self.prompt, "primary")
        except Exception:
            pass
        first_user = ""
        user_texts: list[str] = []
        for message in items:
            role = _message_role(message)
            if role == "user":
                text = _message_text(message)
                if not text.strip():
                    continue
                if not first_user:
                    first_user = text
                user_texts.append(text.strip())
                await self._mount_widget(UserMessage(text, accent))
            elif role == "assistant":
                text = _message_text(message)
                if text.strip():
                    assistant = AssistantMessage()
                    await self._mount_widget(assistant)
                    writer = StreamingWriter(assistant.markdown, self._content_added)
                    writer.write(clean_text(text, multiline=True))
                    writer.start()
                    await writer.finish()
                calls = getattr(message, "tool_calls", ())
                if not isinstance(calls, Sequence) or isinstance(calls, (str, bytes)):
                    continue
                for call in cast(Sequence[object], calls):
                    call_id = getattr(call, "call_id", "")
                    name = getattr(call, "name", "")
                    arguments = getattr(call, "arguments", {})
                    if not isinstance(call_id, str) or not isinstance(name, str):
                        continue
                    args: dict[str, object] = (
                        dict(cast(dict[str, object], arguments))
                        if isinstance(arguments, dict)
                        else {}
                    )
                    widget = ToolLine(
                        call_id,
                        name,
                        cast(dict[str, Any], args),
                    )
                    await self._mount_widget(widget)
                    result = results.get(call_id)
                    if result is not None:
                        widget.finish(
                            getattr(result, "result", None),
                            is_error=bool(getattr(result, "is_error", False)),
                            seconds=None,
                        )
                    else:
                        widget.finish("no result recorded", is_error=True, seconds=None)
        if first_user:
            self._title = clip(clean_text(first_user, multiline=False), 60) or "new session"
            self._title_set = True
            self._refresh_header()
        self._prompt_history = [text for text in user_texts if text]
        self._history_pos = len(self._prompt_history)
        self._history_draft = ""

    async def _switch_session(self, resume: UUID | None = None) -> bool:
        if self._busy or self._turn_task is not None:
            await self._append_notice(
                "warning", "Cancel the running turn before starting a new session."
            )
            return False
        old = self.session
        try:
            new_session = await self.session_factory(
                self.settings,
                self.workspace,
                emit=self.emit_event,
                resume=resume,
            )
        except Exception as exc:
            if resume is None:
                await self._append_notice(
                    "error",
                    f"Could not start a new session: {_error_text(exc)}. Check config.toml.",
                )
            else:
                await self._append_notice(
                    "error",
                    f"Could not open session: {_error_text(exc)}. Check config.toml.",
                )
            return False
        self.session = new_session
        self._session_closed = False
        if old is not None:
            try:
                await old.aclose()
            except Exception:
                pass
        self._mode = self.session.mode
        self._title = "new session"
        self._title_set = False
        self._context_used = self.session.context_used
        self._last_input_tokens = None
        self._last_output_tokens = None
        self._total_cost = Decimal(0)
        self._cost_known = False
        self._queued.clear()
        self._refresh_queue_widget()
        self._tools.clear()
        self._stream_writer = None
        self._assistant_widget = None
        self._reasoning_widget = None
        self._approvals.clear()
        self._sync_approval_ui()
        self._prompt_history = []
        self._history_pos = 0
        self._history_draft = ""
        try:
            await self.conversation.remove_children()
        except Exception:
            pass
        self._refresh_header()
        self._refresh_status()
        await self._install_welcome()
        if resume is not None:
            await self._render_history(getattr(self.session, "history", ()))
            await self._append_notice("info", f"Resumed session {resume}.")
            try:
                self.conversation.scroll_to_bottom()
            except Exception:
                pass
        else:
            await self._append_notice(
                "info", f"Started new session {clean_text(self.session.id, multiline=False)}."
            )
        return True

    # --------------------------------------------------------------- properties

    @property
    def prompt(self) -> PromptInput:
        return self.query_one("#prompt", PromptInput)

    @property
    def conversation(self) -> ConversationView:
        return self.query_one("#conversation", ConversationView)

    @property
    def picker(self) -> PickerPopup:
        return self.query_one("#picker", PickerPopup)

    @property
    def picker_visible(self) -> bool:
        return self._picker_kind is not None

    # ------------------------------------------------------------------ header

    def _refresh_header(self) -> None:
        try:
            header = self.query_one("#header", HeaderBar)
        except Exception:
            return
        header.update_bar(_short_workspace(self.workspace), self._title)

    def _refresh_status(self) -> None:
        try:
            bar = self.query_one("#status", StatusBar)
        except Exception:
            return
        if self.session is None:
            bar.update_status(f"{self._mode.value}  ·  no session")
            return
        window = max(1, self.settings.context_window)
        percent = min(100, round(self._context_used * 100 / window))
        cost = f"${self._total_cost:.4f}" if self._cost_known else None
        busy_text: str | None = None
        if self._busy:
            elapsed = int(max(0.0, self._clock() - self._turn_started))
            frame = _SPINNER[self._spinner_index % len(_SPINNER)]
            busy_text = f"{frame} {elapsed}s  Esc to stop"
        width = getattr(self.size, "width", 80)
        bar.update_bar(
            mode=self._mode.value,
            model=clean_text(self.session.model, multiline=False),
            context=f"{percent}% ctx",
            cost=cost,
            sandbox_on=self.settings.sandbox.enabled,
            busy=busy_text,
            width=width,
        )

    def _tick(self) -> None:
        if self._busy:
            self._spinner_index += 1
            try:
                for tool in self.query(ToolLine):
                    if tool.state == "running":
                        tool.advance_spinner()
            except Exception:
                pass
            self._refresh_status()
        if self._approvals.current is not None:
            try:
                self.query_one("#approval", ApprovalPanel).refresh_time()
            except Exception:
                pass

    def on_resize(self) -> None:
        self.call_after_refresh(self._refresh_status)

    def update_pin_indicator(self) -> None:
        """Show or hide the new-messages indicator based on scroll position."""
        try:
            below = self.query_one("#new-below", Static)
            conv = self.conversation
        except Exception:
            return
        below.display = not conv.pinned and bool(conv.children)

    def _content_added(self) -> None:
        try:
            self.conversation.content_added()
        except Exception:
            pass

    async def _mount_widget(self, widget: Widget) -> None:
        if not isinstance(widget, (NoticeLine, WelcomeView)):
            await self._remove_welcome()
        if isinstance(widget, ToolLine):
            try:
                children = list(self.conversation.children)
                if not children or not isinstance(children[-1], ToolLine):
                    widget.add_class("tool-start")
            except Exception:
                pass
        try:
            await self.conversation.mount(widget)
        except Exception:
            return
        self._content_added()

    # ------------------------------------------------------------------ events

    async def emit_event(self, event: AppEvent) -> None:
        """Receive one harness event and update the UI."""
        await self._handle_event(event)

    async def _handle_event(self, event: AppEvent) -> None:
        if isinstance(event, TextDelta):
            await self._on_text_delta(event)
        elif isinstance(event, ReasoningDelta):
            await self._on_reasoning_delta(event)
        elif isinstance(event, ToolStarted):
            await self._on_tool_started(event)
        elif isinstance(event, ToolFinished):
            await self._on_tool_finished(event)
        elif isinstance(event, ApprovalNeeded):
            self._on_approval_needed(event)
        elif isinstance(event, ApprovalClosed):
            await self._on_approval_closed(event)
        elif isinstance(event, Notice):
            await self._append_notice(event.level, event.text)
        else:
            await self._on_turn_finished(event)

    async def _on_text_delta(self, event: TextDelta) -> None:
        await self._finalize_reasoning()
        chunk = clean_text(event.text, multiline=True)
        if not chunk:
            return
        if self._stream_writer is None:
            message = AssistantMessage()
            await self._mount_widget(message)
            self._assistant_widget = message
            self._stream_writer = StreamingWriter(message.markdown, self._content_added)
            self._stream_writer.start()
        self._turn_text_seen = True
        self._stream_writer.write(chunk)

    async def _on_reasoning_delta(self, event: ReasoningDelta) -> None:
        if self._stream_writer is not None:
            await self._finalize_assistant()
        if self._reasoning_widget is None:
            widget = ReasoningLine()
            await self._mount_widget(widget)
            self._reasoning_widget = widget
        self._reasoning_widget.add_delta(clean_text(event.text, multiline=True))

    async def _on_tool_started(self, event: ToolStarted) -> None:
        await self._finalize_reasoning()
        await self._finalize_assistant()
        if event.call_id not in self._tools:
            widget = ToolLine(event.call_id, event.name, event.arguments)
            self._tools[event.call_id] = widget
            await self._mount_widget(widget)

    async def _on_tool_finished(self, event: ToolFinished) -> None:
        await self._finalize_reasoning()
        widget = self._tools.get(event.call_id)
        if widget is None:
            widget = ToolLine(event.call_id, event.name, event.arguments)
            self._tools[event.call_id] = widget
            await self._mount_widget(widget)
        widget.finish(event.result, is_error=event.is_error, seconds=event.seconds)
        self._content_added()

    def _on_approval_needed(self, event: ApprovalNeeded) -> None:
        self._approvals.push(event)
        if self._approvals.current is event:
            self._sync_approval_ui()
        else:
            try:
                self.query_one("#approval", ApprovalPanel).set_queued(
                    max(0, len(self._approvals) - 1)
                )
            except Exception:
                pass

    async def _on_approval_closed(self, event: ApprovalClosed) -> None:
        removed, was_current = self._approvals.remove(event.request_id)
        if removed is not None and was_current:
            self._sync_approval_ui()
        if removed is not None and event.outcome in ("expired", "cancelled"):
            await self._append_notice(
                "info",
                f"Approval {event.outcome} for {clean_text(removed.tool_name, multiline=False)}.",
            )

    async def _on_turn_finished(self, event: TurnFinished) -> None:
        await self._finalize_reasoning()
        await self._finalize_assistant()
        if event.input_tokens is not None:
            self._context_used = event.input_tokens
            self._last_input_tokens = event.input_tokens
        elif self.session is not None:
            used = getattr(self.session, "context_used", 0)
            if isinstance(used, int):
                self._context_used = used
        if event.output_tokens is not None:
            self._last_output_tokens = event.output_tokens
        if event.cost_usd is not None:
            self._total_cost += event.cost_usd
            self._cost_known = True
        if event.ok:
            if event.output and not self._turn_text_seen:
                message = AssistantMessage()
                await self._mount_widget(message)
                writer = StreamingWriter(message.markdown, self._content_added)
                writer.write(clean_text(event.output, multiline=True))
                writer.start()
                await writer.finish()
        elif event.reason == "cancelled":
            await self._append_notice("info", "Turn cancelled.")
        elif event.error:
            cleaned = clean_text(event.error, multiline=False)
            if cleaned != self._last_error_notice:
                await self._append_notice("error", f"Turn failed: {cleaned}")
        self._refresh_status()
        self._content_added()

    async def _finalize_reasoning(self) -> None:
        widget = self._reasoning_widget
        if widget is not None:
            self._reasoning_widget = None
            widget.finish()

    async def _finalize_assistant(self) -> None:
        writer = self._stream_writer
        if writer is not None:
            self._stream_writer = None
            self._assistant_widget = None
            await writer.finish()

    async def _append_notice(self, level: Literal["info", "warning", "error"], text: str) -> None:
        cleaned = clean_text(text, multiline=True).strip()
        if level == "error":
            self._last_error_notice = cleaned
        await self._mount_widget(NoticeLine(level, text))

    # ---------------------------------------------------------------- approval

    def _sync_approval_ui(self) -> None:
        try:
            panel = self.query_one("#approval", ApprovalPanel)
            confirm = self.query_one("#confirm", ConfirmPanel)
            prompt = self.prompt
        except Exception:
            return
        item = self._approvals.current
        if item is not None:
            if prompt.display:
                prompt.display = False
            if confirm.display:
                confirm.display = False
            panel.display = True
            panel.show_item(item, max(0, len(self._approvals) - 1))
            try:
                panel.focus()
            except Exception:
                pass
            return
        panel.display = False
        if self._confirm_visible:
            confirm.display = True
            try:
                confirm.focus()
            except Exception:
                pass
        else:
            prompt.display = True
            try:
                prompt.focus()
            except Exception:
                pass

    def _handle_approval_key(self, key: str) -> None:
        if self._approvals.current is None:
            return
        if not self._approvals.ready():
            return
        answer = answer_for_key(key)
        if answer is None:
            return
        item = self._approvals.pop_current()
        if item is None:
            return
        session = self.session
        if session is not None:
            try:
                session.answer(item.request_id, answer)
            except Exception as exc:
                asyncio.create_task(
                    self._append_notice("error", f"Could not answer approval: {_error_text(exc)}")
                )
        self._sync_approval_ui()

    # ----------------------------------------------------------- confirmations

    def _start_full_confirmation(self) -> None:
        if self._busy:
            asyncio.create_task(
                self._append_notice(
                    "warning",
                    "Wait for the current turn or cancel it before switching to full mode.",
                )
            )
            return
        self._confirm_visible = True
        try:
            prompt = self.prompt
            confirm = self.query_one("#confirm", ConfirmPanel)
        except Exception:
            return
        prompt.display = False
        confirm.show_message(
            "Enable full mode? Tools run without interactive approval and shell commands "
            "may change your workspace."
        )
        try:
            confirm.focus()
        except Exception:
            pass

    def _answer_confirmation(self, approve: bool) -> None:
        if not self._confirm_visible:
            return
        self._confirm_visible = False
        try:
            self.query_one("#confirm", ConfirmPanel).display = False
        except Exception:
            pass
        try:
            prompt = self.prompt
            prompt.display = True
            prompt.focus()
        except Exception:
            pass
        if approve:
            self._set_mode(Mode.FULL)
            if self._mode is Mode.FULL:
                asyncio.create_task(
                    self._append_notice(
                        "info", "Full mode enabled: tools run without interactive approval."
                    )
                )
        else:
            asyncio.create_task(self._append_notice("info", "Full mode not enabled."))

    def _set_mode(self, mode: Mode) -> None:
        session = self.session
        if session is None:
            self._mode = mode
            self._refresh_status()
            self._refresh_welcome()
            return
        try:
            session.set_mode(mode)
            self._mode = session.mode
        except Exception as exc:
            asyncio.create_task(
                self._append_notice("error", f"Could not set mode: {_error_text(exc)}")
            )
        self._refresh_status()
        self._refresh_welcome()

    # ------------------------------------------------------------------- input

    def on_input_changed(self, text: str) -> None:
        if text:
            self._ctrl_c_armed = False
        self._sync_picker(text)

    async def on_prompt_enter(self) -> None:
        if self._approvals.current is not None or self._confirm_visible:
            return
        if self.picker_visible:
            await self.accept_picker()
            return
        await self.submit_prompt()

    async def submit_prompt(self) -> None:
        try:
            text = self.prompt.text
        except Exception:
            return
        stripped = text.strip()
        if not stripped:
            return
        self._prompt_history.append(stripped)
        self._history_pos = len(self._prompt_history)
        self._history_draft = ""
        self._ctrl_c_armed = False
        try:
            self.prompt.text = ""
        except Exception:
            pass
        self._close_picker()
        if stripped.startswith("/"):
            await self.execute_slash(stripped)
            return
        if self.session is None:
            await self._append_notice(
                "error", "No session is open. Check the provider configuration and restart."
            )
            return
        if self._busy or self._turn_task is not None:
            self._queued.append(stripped)
            self._refresh_queue_widget()
            return
        await self._start_turn(stripped)

    def _refresh_queue_widget(self) -> None:
        try:
            self.query_one("#queued", QueuedLine).set_queued(self._queued)
        except Exception:
            pass

    async def _start_turn(self, text: str) -> None:
        session = self.session
        if session is None:
            return
        self._close_picker()
        self._last_error_notice = ""
        self._turn_text_seen = False
        self._stream_writer = None
        self._assistant_widget = None
        self._reasoning_widget = None
        accent = ""
        try:
            accent = theme_color(self.prompt, "primary")
        except Exception:
            pass
        await self._mount_widget(UserMessage(text, accent))
        if not self._title_set:
            self._title = clip(clean_text(text, multiline=False), 60) or "new session"
            self._title_set = True
            self._refresh_header()
        self._busy = True
        self._turn_started = self._clock()
        self._refresh_status()
        self._turn_task = asyncio.create_task(self._run_turn(text))

    async def _run_turn(self, text: str) -> None:
        session = self.session
        try:
            if session is None:
                await self._append_notice(
                    "error", "No session is open. Check the provider configuration and restart."
                )
            else:
                await session.send(text)
        except asyncio.CancelledError:
            if not self._shutting_down:
                await self._append_notice("info", "Turn cancelled.")
        except Exception as exc:
            if not self._shutting_down:
                await self._append_notice("error", f"Turn failed: {_error_text(exc)}")
        finally:
            if not self._shutting_down:
                try:
                    await self._finalize_reasoning()
                    await self._finalize_assistant()
                except Exception:
                    pass
            self._busy = False
            self._turn_task = None
            if not self._shutting_down:
                self._refresh_status()
                self._content_added()
                if self._queued and self.session is not None:
                    next_text = self._queued.pop(0)
                    self._refresh_queue_widget()
                    await self._start_turn(next_text)

    def history_previous(self) -> str | None:
        if self._history_pos == len(self._prompt_history):
            try:
                self._history_draft = self.prompt.text
            except Exception:
                self._history_draft = ""
        if self._history_pos <= 0:
            return None
        self._history_pos -= 1
        return self._prompt_history[self._history_pos]

    def history_next(self) -> str | None:
        if self._history_pos >= len(self._prompt_history):
            return None
        self._history_pos += 1
        if self._history_pos == len(self._prompt_history):
            return self._history_draft
        return self._prompt_history[self._history_pos]

    # ------------------------------------------------------------------ picker

    def _close_picker(self) -> None:
        self._picker_kind = None
        self._picker_items = []
        self._picker_sessions = []
        self._picker_selected = 0
        self._picker_header = ""
        try:
            self.picker.hide()
        except Exception:
            pass

    def move_picker(self, delta: int) -> None:
        if not self._picker_items:
            return
        self._picker_selected = (self._picker_selected + delta) % len(self._picker_items)
        try:
            self.picker.show_rows(
                self._picker_items,
                selected=self._picker_selected,
                header=self._picker_header,
            )
        except Exception:
            pass

    async def accept_picker(self) -> None:
        if not self._picker_items:
            return
        label = self._picker_items[self._picker_selected][0]
        kind = self._picker_kind
        if kind == "session":
            target = (
                self._picker_sessions[self._picker_selected]
                if self._picker_selected < len(self._picker_sessions)
                else None
            )
            current_id = getattr(self.session, "id", None)
            self._close_picker()
            if target is None or target == current_id:
                return
            await self._switch_session(resume=target)
            return
        if kind == "mode":
            self._close_picker()
            self._command_mode(label)
            return
        if kind == "slash":
            self._close_picker()
            if label == "/model":
                try:
                    self.prompt.set_input_text("/model ")
                except Exception:
                    pass
                return
            try:
                self.prompt.text = ""
            except Exception:
                pass
            await self.execute_slash(label)
            return
        if kind == "file":
            try:
                text = self.prompt.text
            except Exception:
                return
            match = _AT_TOKEN.search(text)
            if match is not None:
                prefix = text[: match.start()] + match.group(1)
                new_text = prefix + label + " "
            else:
                new_text = text + label + " "
            self._close_picker()
            try:
                self.prompt.set_input_text(new_text)
            except Exception:
                pass

    def _sync_picker(self, text: str) -> None:
        if self._approvals.current is not None or self._confirm_visible:
            return
        if self._picker_kind in ("session", "mode"):
            if text:
                self._close_picker()
            return
        try:
            picker = self.picker
        except Exception:
            return
        if text.startswith("/") and " " not in text and "\n" not in text:
            query = text[1:].lower()
            items = [
                (command, description)
                for command, description in _SLASH_COMMANDS
                if command[1:].startswith(query)
            ]
            if items:
                typed = text[1:].lower()
                selected = next(
                    (
                        index
                        for index, (command, _description) in enumerate(items)
                        if command[1:] == typed
                    ),
                    0,
                )
                self._picker_kind = "slash"
                self._picker_items = items
                self._picker_selected = selected
                self._picker_header = ""
                picker.show_rows(items, selected=selected)
            else:
                self._close_picker()
            return
        match = _AT_PATTERN.search(text)
        if match is not None:
            query = match.group(1).lower()
            if self._files is None:
                self._ensure_file_scan()
                self._picker_kind = "file"
                self._picker_items = []
                self._picker_selected = 0
                self._picker_header = ""
                picker.show_rows([], header="Scanning workspace files…")
                return
            matches = [path for path in self._files if query in path.lower()]
            matches.sort(key=lambda path: (not path.lower().startswith(query), path))
            items = [(path, "") for path in matches[:10]]
            self._picker_kind = "file"
            self._picker_items = items
            self._picker_selected = 0
            if items:
                self._picker_header = f"{len(matches)} matching files"
                picker.show_rows(items, selected=0, header=self._picker_header)
            else:
                self._picker_header = f"No files match @{query}" if query else "No files found"
                picker.show_rows([], header=self._picker_header)
            return
        self._close_picker()

    def _ensure_file_scan(self) -> None:
        if self._file_scan_task is not None:
            return
        self._file_scan_task = asyncio.create_task(self._scan_files())

    async def _scan_files(self) -> None:
        files = await asyncio.to_thread(scan_workspace_files, self.workspace)
        self._files = files
        self._file_scan_task = None
        if self._picker_kind == "file":
            try:
                self._sync_picker(self.prompt.text)
            except Exception:
                pass

    # ---------------------------------------------------------- slash commands

    async def execute_slash(self, raw: str) -> None:
        parts = raw.strip().split(maxsplit=1)
        if not parts:
            return
        command = parts[0].lower()
        argument = parts[1].strip() if len(parts) > 1 else ""
        if command == "/help":
            self._open_help()
        elif command == "/model":
            self._command_model(argument)
        elif command == "/mode":
            self._command_mode(argument)
        elif command == "/sessions":
            self._command_sessions()
        elif command == "/new":
            await self._command_new()
        elif command == "/compact":
            await self._command_compact()
        elif command == "/mcp":
            self._command_mcp()
        elif command == "/tools":
            self._command_tools()
        elif command == "/cost":
            self._command_cost()
        elif command == "/quit":
            await self._quit_now()
        else:
            await self._append_notice(
                "error", f"Unknown command {command}. Type /help to see available commands."
            )

    def _command_model(self, argument: str) -> None:
        session = self.session
        if session is None:
            asyncio.create_task(
                self._append_notice("error", "No session is open. Check the configuration.")
            )
            return
        if not argument:
            asyncio.create_task(
                self._append_notice(
                    "info",
                    (
                        f"Model: {clean_text(session.model, multiline=False)}. "
                        "Use /model provider/model to change it."
                    ),
                )
            )
            return
        try:
            session.set_model(argument)
        except Exception as exc:
            asyncio.create_task(
                self._append_notice(
                    "error", f"Could not set model: {_error_text(exc)}. Use provider/model."
                )
            )
            return
        self._refresh_status()
        self._refresh_welcome()
        asyncio.create_task(
            self._append_notice(
                "info", f"Model set to {clean_text(session.model, multiline=False)}."
            )
        )

    def _command_mode(self, argument: str) -> None:
        session = self.session
        if not argument:
            rows = [
                ("ask", "approve every change and command"),
                ("auto-edit", "edits run, commands ask"),
                ("plan", "read only"),
                ("full", "no approvals"),
            ]
            current = self._mode.value
            selected = next(
                (index for index, (label, _detail) in enumerate(rows) if label == current),
                0,
            )
            self._picker_kind = "mode"
            self._picker_items = rows
            self._picker_sessions = []
            self._picker_selected = selected
            self._picker_header = "Mode · Enter to choose"
            try:
                self.picker.show_rows(rows, selected=selected, header=self._picker_header)
            except Exception:
                pass
            return
        wanted = argument.strip().lower()
        try:
            mode = Mode(wanted)
        except ValueError:
            asyncio.create_task(
                self._append_notice(
                    "error", f"Unknown mode {wanted!r}. Use ask, auto-edit, plan or full."
                )
            )
            return
        if mode is Mode.FULL:
            self._start_full_confirmation()
            return
        if session is None:
            asyncio.create_task(
                self._append_notice("error", "No session is open. Check the configuration.")
            )
            return
        self._set_mode(mode)

    def _command_sessions(self) -> None:
        try:
            sessions = list_sessions(self.workspace)
        except Exception as exc:
            asyncio.create_task(
                self._append_notice(
                    "error",
                    f"Could not list sessions: {_error_text(exc)}. Check transcript permissions.",
                )
            )
            return
        current_id = getattr(self.session, "id", None)
        sessions = [
            item for item in sessions if item.id == current_id or item.title != "(untitled)"
        ]
        if not sessions:
            asyncio.create_task(
                self._append_notice("info", "No saved sessions for this workspace yet.")
            )
            return
        rows: list[tuple[str, str]] = []
        ids: list[UUID] = []
        for summary in sessions[:10]:
            title = clean_text(summary.title, multiline=False)
            stamp = summary.updated.astimezone().strftime("%Y-%m-%d %H:%M")
            detail = stamp
            if summary.id == current_id:
                detail += " · current"
            rows.append((title, detail))
            ids.append(summary.id)
        header = "Sessions in this folder · Enter to open"
        self._picker_kind = "session"
        self._picker_items = rows
        self._picker_sessions = ids
        self._picker_selected = 0
        self._picker_header = header
        try:
            self.picker.show_rows(rows, selected=0, header=header)
        except Exception:
            pass

    async def _command_new(self) -> None:
        await self._switch_session(resume=None)

    async def _command_compact(self) -> None:
        session = self.session
        if session is None:
            await self._append_notice("error", "No session is open. Check the configuration.")
            return
        if self._busy or self._turn_task is not None:
            await self._append_notice(
                "warning", "Wait for the current turn or cancel it before compacting."
            )
            return
        try:
            changed = await session.compact()
        except Exception as exc:
            await self._append_notice(
                "error",
                f"Could not compact conversation: {_error_text(exc)}. Try /new to start fresh.",
            )
            return
        if changed:
            await self._append_notice("info", "Conversation compacted.")
        else:
            await self._append_notice("info", "Nothing to compact yet.")
        self._refresh_status()

    def _command_mcp(self) -> None:
        if not self.settings.mcp:
            asyncio.create_task(
                self._append_notice(
                    "info", "No MCP servers configured. Add [mcp.<name>] to config.toml."
                )
            )
            return
        lines = ["MCP servers:"]
        for name, config in self.settings.mcp.items():
            enabled = config.get("enabled", True) is not False
            state = "enabled" if enabled else "disabled"
            lines.append(f"  {clean_text(name, multiline=False)}: {state}")
        lines.append("Connection failures are reported in the conversation.")
        asyncio.create_task(self._append_notice("info", "\n".join(lines)))

    def _tool_names(self) -> list[str]:
        session = self.session
        names: list[str] = []
        if session is not None:
            for attribute in ("tools", "tool_names"):
                if hasattr(session, attribute):
                    try:
                        names.extend(iter_tool_names(getattr(session, attribute)))
                    except Exception:
                        pass
            history: object = getattr(session, "history", ())
            if isinstance(history, Sequence):
                for message in cast(Sequence[object], history):
                    calls: object = getattr(message, "tool_calls", ())
                    if not isinstance(calls, Sequence):
                        continue
                    for call in cast(Sequence[object], calls):
                        name = getattr(call, "name", None)
                        if isinstance(name, str) and name not in names:
                            names.append(name)
        for name in _BASE_TOOLS:
            if name not in names:
                names.append(name)
        return names

    def _command_tools(self) -> None:
        names = self._tool_names()
        asyncio.create_task(
            self._append_notice(
                "info",
                "Tools: " + ", ".join(clean_text(name, multiline=False) for name in names),
            )
        )

    def _command_cost(self) -> None:
        window = max(1, self.settings.context_window)
        percent = min(100, round(self._context_used * 100 / window))
        cost = f"${self._total_cost:.4f} USD" if self._cost_known else "unknown"
        details = f"Cost: {cost}\nContext: {self._context_used} / {window} tokens ({percent}%)"
        if self._last_input_tokens is not None:
            details += (
                f"\nLast turn: {self._last_input_tokens} in / {self._last_output_tokens or 0} out"
            )
        asyncio.create_task(self._append_notice("info", details))

    def _open_help(self) -> None:
        if self._setup:
            return
        if self._approvals.current is not None or self._confirm_visible:
            return
        if isinstance(self.screen, ModalScreen):
            return
        self.push_screen(HelpScreen())

    # ------------------------------------------------------------- key actions

    async def on_key(self, event: events.Key) -> None:
        key = event.key
        if self._setup:
            try:
                setup = self.query_one("#setup", SetupView)
            except Exception:
                return
            if await setup.handle_setup_key(key):
                event.stop()
                event.prevent_default()
            return
        if self._approvals.current is not None:
            event.stop()
            event.prevent_default()
            if key == "enter":
                return
            if key in ("y", "a", "n", "escape"):
                self._handle_approval_key(key)
            return
        if self._confirm_visible:
            event.stop()
            event.prevent_default()
            if key == "y":
                self._answer_confirmation(True)
            elif key in ("n", "escape"):
                self._answer_confirmation(False)
            return

    async def action_escape(self) -> None:
        if self._setup:
            try:
                setup = self.query_one("#setup", SetupView)
            except Exception:
                await self._quit_now()
                return
            if not setup.go_back():
                await self._quit_now()
            return
        if isinstance(self.screen, ModalScreen):
            self.pop_screen()
            return
        if self._approvals.current is not None:
            if self._approvals.ready():
                self._handle_approval_key("escape")
            return
        if self._confirm_visible:
            self._answer_confirmation(False)
            return
        if self.picker_visible:
            self._close_picker()
            return
        if self._busy and self.session is not None:
            self.session.cancel()

    async def action_cycle_mode(self) -> None:
        if self._setup or self.session is None:
            return
        if self._approvals.current is not None or self._confirm_visible:
            return
        current = self._mode
        if current in _MODE_CYCLE:
            following = _MODE_CYCLE[(_MODE_CYCLE.index(current) + 1) % len(_MODE_CYCLE)]
        else:
            following = Mode.ASK
        self._set_mode(following)

    async def action_ctrl_c(self) -> None:
        if self._setup:
            await self._quit_now()
            return
        now = self._clock()
        if self._ctrl_c_armed and now - self._ctrl_c_at <= _CTRL_C_WINDOW:
            await self._quit_now()
            return
        text = ""
        try:
            if self.prompt.display:
                text = self.prompt.text
        except Exception:
            text = ""
        if text:
            try:
                self.prompt.text = ""
                self.prompt.focus()
            except Exception:
                pass
        self._ctrl_c_armed = True
        self._ctrl_c_at = now

    async def action_ctrl_d(self) -> None:
        if self._setup:
            await self._quit_now()
            return
        text = ""
        try:
            if self.prompt.display:
                text = self.prompt.text
        except Exception:
            text = ""
        if text:
            try:
                self.prompt.action_delete_right()
            except Exception:
                pass
            return
        await self._quit_now()

    async def action_scroll_up_page(self) -> None:
        if self._setup:
            return
        if isinstance(self.screen, ModalScreen):
            try:
                self.query_one("#help-scroll", VerticalScroll).scroll_page_up(animate=False)
            except Exception:
                pass
            return
        if self._approvals.current is not None:
            try:
                self.query_one("#approval-body", VerticalScroll).scroll_page_up(animate=False)
            except Exception:
                pass
            return
        try:
            self.conversation.scroll_page_up(animate=False)
        except Exception:
            pass

    async def action_scroll_down_page(self) -> None:
        if self._setup:
            return
        if isinstance(self.screen, ModalScreen):
            try:
                self.query_one("#help-scroll", VerticalScroll).scroll_page_down(animate=False)
            except Exception:
                pass
            return
        if self._approvals.current is not None:
            try:
                self.query_one("#approval-body", VerticalScroll).scroll_page_down(animate=False)
            except Exception:
                pass
            return
        try:
            self.conversation.scroll_page_down(animate=False)
        except Exception:
            pass

    async def action_show_help(self) -> None:
        self._open_help()

    # -------------------------------------------------------------------- quit

    async def _quit_now(self, code: int = 0) -> None:
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(self._shutdown_and_exit(code))
            return
        await self.shutdown()
        self.exit(code)

    async def _shutdown_and_exit(self, code: int) -> None:
        await self.shutdown()
        self.exit(code)

    async def shutdown(self) -> None:
        """Cancel any running turn and always close the session."""
        if self._shutdown_done:
            return
        self._shutting_down = True
        session = self.session
        if session is not None and not self._session_closed:
            try:
                if self._busy or bool(getattr(session, "busy", False)):
                    session.cancel()
            except Exception:
                pass
            task = self._turn_task
            if task is not None and not task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
                except (TimeoutError, asyncio.CancelledError, Exception):
                    if not task.done():
                        task.cancel()
            try:
                await self._finalize_reasoning()
                await self._finalize_assistant()
            except Exception:
                pass
            try:
                await session.aclose()
            except Exception:
                pass
            self._session_closed = True
            self._busy = False
        self._shutdown_done = True


__all__ = ["SessionLike", "YantraApp", "scan_workspace_files"]
