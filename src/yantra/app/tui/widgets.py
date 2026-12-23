"""Widgets and text safety helpers for the Yantra terminal UI."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable, Iterable, Sequence
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from pydantic import JsonValue
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Markdown, Static, TextArea

if TYPE_CHECKING:
    from yantra.app.tui.app import YantraApp

_ANSI_ESCAPE: Final = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_CONTROL: Final = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_STREAM_INTERVAL: Final = 0.05
_MAX_OUTPUT_LINES: Final = 200
_MAX_INPUT_LINES: Final = 6
SPINNER_FRAMES: Final = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


def clean_text(value: object, *, multiline: bool = True) -> str:
    """Strip terminal escapes and control characters from untrusted text."""
    raw = str(value)
    text = _ANSI_ESCAPE.sub("", raw)
    if not multiline:
        text = text.replace("\r", " ").replace("\n", " ").replace("\t", " ")
        return _CONTROL.sub("", text).strip()
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL.sub("", text)


def clip(text: str, limit: int) -> str:
    """Shorten text with an ellipsis when it exceeds ``limit`` characters."""
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def theme_color(widget: Widget, token: str) -> str:
    """Resolve a theme colour token on a mounted widget."""
    try:
        theme = _app_of(widget).current_theme
    except Exception:
        return ""
    value: object = getattr(theme, token, None)
    if isinstance(value, str) and value:
        return value
    foreground = theme.foreground
    return foreground if isinstance(foreground, str) else ""


def _app_of(widget: Widget) -> YantraApp:
    """Return the owning app with a concrete type for strict checking."""
    return cast("YantraApp", cast(Any, widget).app)


def clean_multiline(value: object) -> str:
    """Clean untrusted multi-line text and normalise trailing whitespace."""
    return clean_text(value, multiline=True).rstrip()


class ConversationView(VerticalScroll):
    """Scrolling conversation that remembers whether the user is pinned to the bottom."""

    def __init__(self) -> None:
        super().__init__(id="conversation")
        self._pinned = True

    @property
    def pinned(self) -> bool:
        """Whether the view is following new content."""
        return self._pinned

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        self._pinned = self.scroll_y >= self.max_scroll_y - 1
        try:
            _app_of(self).update_pin_indicator()
        except Exception:
            pass

    def content_added(self) -> None:
        """Keep the bottom visible when pinned, else notify the app."""
        if self._pinned:
            self.call_after_refresh(self.scroll_end, animate=False)
        try:
            _app_of(self).update_pin_indicator()
        except Exception:
            pass

    def scroll_to_bottom(self) -> None:
        """Pin to the end and scroll after the next layout refresh."""
        self._pinned = True
        self.call_after_refresh(self.scroll_end, animate=False)


class WelcomeView(Vertical):
    """Centred start block shown while the conversation is empty."""

    def __init__(
        self,
        *,
        model: str,
        mode: str,
        sandbox: bool,
        workspace: str,
        recent: Sequence[tuple[str, str]] = (),
    ) -> None:
        super().__init__(classes="welcome")
        self._model = model
        self._mode = mode
        self._sandbox = sandbox
        self._workspace = workspace
        self._recent = list(recent)
        self._body = Static(Text(""), markup=False, classes="welcome-body")

    def compose(self) -> ComposeResult:
        yield self._body

    def on_mount(self) -> None:
        self._refresh_view()

    def update_view(
        self,
        *,
        model: str,
        mode: str,
        sandbox: bool,
        workspace: str,
        recent: Sequence[tuple[str, str]] = (),
    ) -> None:
        self._model = model
        self._mode = mode
        self._sandbox = sandbox
        self._workspace = workspace
        self._recent = list(recent)
        self._refresh_view()

    def _refresh_view(self) -> None:
        accent = theme_color(self, "accent")
        content = Text()
        content.append("yantra", style=f"bold {accent}" if accent else "bold")
        content.append("\n")
        content.append(
            clip(clean_text(self._workspace, multiline=False), 50),
            style="dim",
        )
        content.append("\n\n")
        content.append("model   ")
        content.append(clip(clean_text(self._model, multiline=False), 40))
        content.append("\n")
        content.append("mode    ")
        content.append(clean_text(self._mode, multiline=False))
        content.append("  (Shift+Tab to change)")
        content.append("\n")
        content.append("sandbox on" if self._sandbox else "sandbox off")
        if self._recent:
            content.append("\n\n")
            for index, (title, relative) in enumerate(self._recent[:3]):
                if index:
                    content.append("\n")
                content.append("recent  ")
                content.append(clip(clean_text(title, multiline=False), 28))
                content.append("  ")
                content.append(clean_text(relative, multiline=False), style="dim")
        content.append("\n\n")
        content.append("/ commands   @ files   F1 keys", style="dim")
        self._body.update(content)


class HeaderBar(Static):
    """Thin top line: yantra, short workspace and session title."""

    def __init__(self) -> None:
        super().__init__(Text("yantra"), markup=False, id="header")

    def update_bar(self, workspace: str, title: str) -> None:
        accent = theme_color(self, "primary")
        bar = Text()
        bar.append("yantra", style=f"bold {accent}" if accent else "bold")
        bar.append("  ")
        bar.append(clip(clean_text(workspace, multiline=False), 36), style="dim")
        bar.append("  ")
        bar.append(clip(clean_text(title, multiline=False), 80))
        self.update(bar)


class UserMessage(Static):
    """User prompt with an accent bar on the left."""

    def __init__(self, text: str, accent: str) -> None:
        content = clean_multiline(text)
        lines = content.split("\n") if content else [""]
        bar = Text()
        style = f"bold {accent}" if accent else "bold"
        for index, line in enumerate(lines):
            if index:
                bar.append("\n")
            bar.append("▌ ", style=style)
            bar.append(line)
        super().__init__(bar, markup=False, classes="user-message")


class AssistantMessage(Vertical):
    """Streaming assistant Markdown block."""

    def __init__(self) -> None:
        super().__init__(classes="assistant-message")
        self.markdown = Markdown(open_links=False, classes="assistant-markdown")

    def compose(self) -> ComposeResult:
        yield self.markdown


class StreamingWriter:
    """Batches Markdown fragments to at most 20 repaints per second."""

    def __init__(
        self,
        markdown: Markdown,
        on_update: Callable[[], None],
        *,
        interval: float = _STREAM_INTERVAL,
    ) -> None:
        self._markdown = markdown
        self._on_update = on_update
        self._interval = interval
        self._buffer: list[str] = []
        self._event = asyncio.Event()
        self._closed = False
        self._first = True
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    def write(self, chunk: str) -> None:
        if not chunk:
            return
        self._buffer.append(chunk)
        self._event.set()

    async def _run(self) -> None:
        while True:
            await self._event.wait()
            self._event.clear()
            if not self._first and self._interval > 0:
                await asyncio.sleep(self._interval)
            self._first = False
            chunk = "".join(self._buffer)
            self._buffer.clear()
            if chunk:
                await self._markdown.append(chunk)
                self._on_update()
            if self._closed and not self._buffer:
                return

    async def finish(self) -> None:
        self._closed = True
        self._event.set()
        if self._task is not None:
            task = self._task
            self._task = None
            await task


def _primary_argument(name: str, arguments: dict[str, JsonValue]) -> str:
    keys: tuple[str, ...]
    if name in ("read", "write", "edit"):
        keys = ("path", "file_path")
    elif name == "shell":
        keys = ("command",)
    elif name in ("glob", "grep"):
        keys = ("pattern", "query", "path")
    else:
        keys = ("path", "file_path", "command", "pattern", "query")
    for key in keys:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value
    if arguments:
        try:
            encoded = json.dumps(arguments, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            encoded = str(arguments)
        return clip(encoded, 80)
    return ""


def _result_exit_code(result: JsonValue) -> int | None:
    if isinstance(result, dict):
        value = result.get("exit_code")
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _result_error_line(result: JsonValue) -> str:
    if isinstance(result, str):
        return clip(clean_text(result, multiline=False), 120)
    if isinstance(result, dict):
        for key in ("message", "error", "error_code", "stderr", "output"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                for line in clean_text(value, multiline=True).splitlines():
                    if line.strip():
                        return clip(line.strip(), 120)
    try:
        return clip(clean_text(json.dumps(result, ensure_ascii=False), multiline=False), 120)
    except (TypeError, ValueError):
        return ""


def _result_output(result: JsonValue) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        for key in ("output", "stdout", "content", "result"):
            value = result.get(key)
            if isinstance(value, str) and value:
                return value
    try:
        return json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(result)


def _raw_output(result: JsonValue) -> str | None:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        for key in ("output", "stdout", "content", "result"):
            value = result.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def _diff_lines(
    name: str, arguments: dict[str, JsonValue], result: JsonValue
) -> list[tuple[str, str]]:
    if isinstance(result, dict):
        raw_diff = result.get("diff")
        if isinstance(raw_diff, str) and raw_diff:
            entries: list[tuple[str, str]] = []
            for line in clean_text(raw_diff, multiline=True).splitlines():
                if line.startswith(("+++", "---", "@@")):
                    entries.append(("meta", line))
                elif line.startswith("+"):
                    entries.append(("add", line))
                elif line.startswith("-"):
                    entries.append(("remove", line))
                else:
                    entries.append(("", line))
            return entries
    path = ""
    for key in ("path", "file_path"):
        value = arguments.get(key)
        if isinstance(value, str):
            path = value
            break
    lines: list[tuple[str, str]] = [("meta", f"--- a/{path}"), ("meta", f"+++ b/{path}")]
    if name == "write":
        content = arguments.get("content")
        if isinstance(content, str):
            for line in content.splitlines():
                lines.append(("add", f"+{line}"))
        return lines
    old = arguments.get("old_text")
    new = arguments.get("new_text")
    if isinstance(old, str):
        for line in old.splitlines():
            lines.append(("remove", f"-{line}"))
    if isinstance(new, str):
        for line in new.splitlines():
            lines.append(("add", f"+{line}"))
    return lines


class ToolLine(Static):
    """One-line tool call with running/done/failed marker and expandable output."""

    can_focus = True
    BINDINGS = [Binding("enter", "toggle_expanded", "Expand", show=False)]

    def __init__(self, call_id: str, name: str, arguments: dict[str, JsonValue]) -> None:
        self.call_id = call_id
        self.tool_name = name
        self.arguments = dict(arguments)
        self.state = "running"
        self.seconds: float | None = None
        self.result: JsonValue = None
        self.is_error = False
        self.expanded = False
        self._spinner = 0
        super().__init__(Text(""), markup=False, classes="tool-line")

    def finish(self, result: JsonValue, *, is_error: bool, seconds: float | None = None) -> None:
        self.state = "failed" if is_error else "done"
        self.result = result
        self.is_error = is_error
        self.seconds = seconds
        self._refresh_view()

    def advance_spinner(self) -> None:
        """Advance the running marker frame."""
        if self.state == "running":
            self._spinner += 1
            self._refresh_view()

    def _marker(self) -> tuple[str, str]:
        if self.state == "failed":
            return "✗", "error"
        if self.state == "done":
            return "✓", "success"
        return SPINNER_FRAMES[self._spinner % len(SPINNER_FRAMES)], "warning"

    def _diff_text(self) -> Text:
        diff = Text()
        entries = _diff_lines(self.tool_name, self.arguments, self.result)
        shown = entries[:_MAX_OUTPUT_LINES]
        for index, (kind, line) in enumerate(shown):
            if index:
                diff.append("\n")
            safe = clean_text(line, multiline=False)
            if kind == "add":
                colour = theme_color(self, "success")
                diff.append(safe, style=f"bold {colour}" if colour else "bold")
            elif kind == "remove":
                colour = theme_color(self, "error")
                diff.append(safe, style=f"bold {colour}" if colour else "bold")
            elif kind == "meta":
                diff.append(safe, style="dim")
            else:
                diff.append(safe)
        if len(entries) > _MAX_OUTPUT_LINES:
            diff.append(f"\n… ({len(entries) - _MAX_OUTPUT_LINES} more lines)")
        return diff

    def _output_text(self) -> Text:
        raw = _result_output(self.result)
        lines = clean_text(raw, multiline=True).splitlines()
        if not lines:
            lines = ["(no output)"]
        shown = lines[:_MAX_OUTPUT_LINES]
        body = "\n".join(shown)
        if len(lines) > _MAX_OUTPUT_LINES:
            body += f"\n… ({len(lines) - _MAX_OUTPUT_LINES} more lines)"
        return Text(body, style="dim")

    def _preview_text(self) -> Text | None:
        if self.tool_name == "shell":
            raw = _raw_output(self.result)
            if raw is None:
                return None
            lines = [
                line.rstrip()
                for line in clean_text(raw, multiline=True).splitlines()
                if line.strip()
            ]
            if not lines:
                return None
            preview = Text()
            for index, line in enumerate(lines[-3:]):
                if index:
                    preview.append("\n")
                preview.append("  " + line, style="dim")
            if len(lines) > 3:
                preview.append(
                    f"\n  … {len(lines) - 3} more lines, Enter to expand",
                    style="dim",
                )
            return preview
        if self.tool_name in ("write", "edit"):
            entries = [
                (kind, line)
                for kind, line in _diff_lines(self.tool_name, self.arguments, self.result)
                if kind in ("add", "remove", "")
            ]
            if not entries:
                return None
            success = theme_color(self, "success")
            error = theme_color(self, "error")
            preview = Text()
            for index, (kind, line) in enumerate(entries[:6]):
                if index:
                    preview.append("\n")
                safe = clean_text(line, multiline=False)
                if kind == "add":
                    style = f"bold {success}" if success else "bold"
                elif kind == "remove":
                    style = f"bold {error}" if error else "bold"
                else:
                    style = "dim"
                preview.append("  " + safe, style=style)
            if len(entries) > 6:
                preview.append(
                    f"\n  … {len(entries) - 6} more lines, Enter to expand",
                    style="dim",
                )
            return preview
        return None

    def _refresh_view(self) -> None:
        marker, token = self._marker()
        colour = theme_color(self, token)
        line = Text()
        line.append(f"{marker} ", style=f"bold {colour}" if colour else "bold")
        line.append(clean_text(self.tool_name, multiline=False), style="bold")
        detail = _primary_argument(self.tool_name, self.arguments)
        if detail:
            line.append(" ")
            line.append(clip(clean_text(detail, multiline=False), 120))
        finished = self.state in ("done", "failed")
        if finished and self.tool_name == "shell":
            exit_code = _result_exit_code(self.result)
            if exit_code is not None:
                line.append(f"  exit {exit_code}", style="dim")
        if self.state == "done" and self.tool_name in ("write", "edit"):
            entries = _diff_lines(self.tool_name, self.arguments, self.result)
            adds = sum(1 for kind, _line in entries if kind == "add")
            rems = sum(1 for kind, _line in entries if kind == "remove")
            success = theme_color(self, "success")
            error = theme_color(self, "error")
            line.append("  ")
            line.append(f"+{adds}", style=f"bold {success}" if success else "bold")
            line.append(" ")
            line.append(f"-{rems}", style=f"bold {error}" if error else "bold")
        if finished and self.seconds is not None:
            line.append(f"  {self.seconds:.1f}s", style="dim")
        if self.state == "failed":
            error_line = _result_error_line(self.result)
            if error_line:
                error_colour = theme_color(self, "error")
                line.append("\n  " + error_line, style=error_colour or "bold")
        if self.expanded:
            if self.tool_name in ("write", "edit") and not self.is_error:
                for row in self._diff_text().split("\n"):
                    line.append("\n  ")
                    line.append_text(row)
            else:
                body = self._output_text().plain
                line.append_text(Text("\n  " + "\n  ".join(body.splitlines()), style="dim"))
        elif finished:
            preview = self._preview_text()
            if preview is not None:
                line.append("\n")
                line.append_text(preview)
        self.update(line)

    def _sync_expanded_class(self) -> None:
        if self.expanded:
            self.add_class("expanded")
        else:
            self.remove_class("expanded")

    def on_mount(self) -> None:
        self._sync_expanded_class()
        self._refresh_view()

    def action_toggle_expanded(self) -> None:
        self.expanded = not self.expanded
        self._sync_expanded_class()
        self._refresh_view()

    def on_click(self, event: events.Click) -> None:
        self.expanded = not self.expanded
        self._sync_expanded_class()
        self._refresh_view()
        event.stop()


class ReasoningLine(Static):
    """One-line reasoning summary that expands to the full reasoning."""

    can_focus = True
    BINDINGS = [Binding("enter", "toggle_expanded", "Expand", show=False)]

    def __init__(self) -> None:
        self._chunks: list[str] = []
        self._started = time.monotonic()
        self._duration: int | None = None
        self._expanded = False
        super().__init__(Text(""), markup=False, classes="reasoning-line")
        self._refresh_view()

    def add_delta(self, text: str) -> None:
        self._chunks.append(text)
        if self._duration is None:
            self._refresh_view()

    def finish(self) -> None:
        if self._duration is None:
            self._duration = int(round(max(0.0, time.monotonic() - self._started)))
            self._refresh_view()

    def _refresh_view(self) -> None:
        if self._duration is None:
            head = "◌ Thinking…"
        else:
            head = f"◇ Thought for {self._duration}s"
        line = Text(head, style="dim")
        if self._expanded and self._chunks:
            body = clean_text("".join(self._chunks), multiline=True).rstrip()
            if body:
                lines = body.splitlines()[:_MAX_OUTPUT_LINES]
                line.append("\n  ")
                line.append("\n  ".join(lines), style="dim")
        self.update(line)

    def on_mount(self) -> None:
        self._refresh_view()

    def action_toggle_expanded(self) -> None:
        self._expanded = not self._expanded
        self._refresh_view()

    def on_click(self, event: events.Click) -> None:
        self._expanded = not self._expanded
        self._refresh_view()
        event.stop()


_GUIDANCE: Final = re.compile(
    r"\b(set|try|check|run|configure|choose|use|install|verify|update|add|fix|restart|quit|help|wait|retry)\b",
    re.IGNORECASE,
)


class NoticeLine(Static):
    """Inline informative, warning or error notice."""

    def __init__(self, level: Literal["info", "warning", "error"], text: str) -> None:
        self._level = level
        self._body = clean_text(text, multiline=True).strip()
        if level == "error" and self._body and not _GUIDANCE.search(self._body):
            self._body = (
                self._body.rstrip(".") + ". Check the configuration or command and try again."
            )
        super().__init__(Text(""), markup=False, classes=f"notice-line notice-{level}")
        self._refresh_view()

    def on_mount(self) -> None:
        self._refresh_view()

    def _refresh_view(self) -> None:
        prefix, token = {
            "info": ("· ", "primary"),
            "warning": ("! ", "warning"),
            "error": ("✗ ", "error"),
        }[self._level]
        colour = theme_color(self, token)
        built = Text()
        built.append(prefix, style=f"bold {colour}" if colour else "")
        built.append(self._body)
        self.update(built)


class QueuedLine(Static):
    """Shows messages queued while a turn is running."""

    def __init__(self) -> None:
        super().__init__(Text(""), markup=False, id="queued")
        self.display = False

    def set_queued(self, items: Sequence[str]) -> None:
        if not items:
            self.update(Text(""))
            self.display = False
            return
        shown = items[:3]
        lines = [f"queued: {clip(clean_text(item, multiline=False), 90)}" for item in shown]
        if len(items) > 3:
            lines.append(f"queued: +{len(items) - 3} more")
        self.update(Text("\n".join(lines), style="dim"))
        self.display = True


class PickerPopup(Static):
    """Filtered slash-command and file picker list."""

    def __init__(self) -> None:
        super().__init__(Text(""), markup=False, id="picker")
        self.display = False
        self._rows: list[tuple[str, str]] = []
        self.selected = 0

    @property
    def rows(self) -> list[tuple[str, str]]:
        return list(self._rows)

    def show_rows(
        self,
        rows: Sequence[tuple[str, str]],
        *,
        selected: int = 0,
        header: str = "",
    ) -> None:
        self._rows = list(rows)
        self.selected = selected
        accent = theme_color(self, "primary")
        lines = Text()
        if header:
            lines.append(header, style="dim")
            if rows:
                lines.append("\n")
        if not rows:
            if not header:
                self.hide()
                return
        label_width = min(
            40,
            max(
                (len(clip(clean_text(label, multiline=False), 40)) for label, _ in self._rows),
                default=0,
            ),
        )
        try:
            total_width = _app_of(self).size.width
        except Exception:
            total_width = 80
        detail_width = max(12, total_width - 4 - 2 - label_width - 2)
        for index, (label, detail) in enumerate(self._rows):
            if index:
                lines.append("\n")
            marker = "▸ " if index == self.selected else "  "
            style = f"bold {accent}" if accent and index == self.selected else ""
            lines.append(marker, style=style)
            safe_label = clip(clean_text(label, multiline=False), 40)
            safe_detail = clean_text(detail, multiline=False)
            if safe_detail:
                lines.append(safe_label.ljust(label_width), style=style)
                lines.append("  " + clip(safe_detail, detail_width), style="dim")
            else:
                lines.append(safe_label, style=style)
        self.update(lines)
        self.display = True

    def hide(self) -> None:
        self._rows = []
        self.selected = 0
        self.update(Text(""))
        self.display = False


class StatusBar(Static):
    """Bottom status line with a left group and a right-aligned group."""

    _MODE_TOKENS: Final = {
        "ask": "accent",
        "auto-edit": "warning",
        "plan": "success",
        "full": "error",
    }

    def __init__(self) -> None:
        super().__init__(Text(""), markup=False, id="status")

    def update_status(self, text: str) -> None:
        self.update(Text(clean_text(text, multiline=False)))

    def update_bar(
        self,
        *,
        mode: str,
        model: str,
        context: str,
        cost: str | None,
        sandbox_on: bool,
        busy: str | None,
        width: int,
    ) -> None:
        available = max(10, width - 2)
        if width < 70:
            cost = None
        mode_colour = theme_color(self, self._MODE_TOKENS.get(mode, "accent"))
        error_colour = theme_color(self, "error")

        def build_right(include_cost: bool, include_sandbox: bool) -> Text:
            parts: list[tuple[str, str]] = [(clean_text(context, multiline=False), "")]
            if include_cost and cost:
                parts.append((clean_text(cost, multiline=False), ""))
            if include_sandbox:
                if sandbox_on:
                    parts.append(("sandbox on", "dim"))
                else:
                    parts.append(
                        (
                            "sandbox off",
                            f"bold {error_colour}" if error_colour else "bold",
                        )
                    )
            if busy:
                parts.append((clean_text(busy, multiline=False), ""))
            right = Text()
            for index, (part, style) in enumerate(parts):
                if index:
                    right.append("  ·  ", style="dim")
                if style:
                    right.append(part, style=style)
                else:
                    right.append(part)
            return right

        right = build_right(True, True)
        cost_shown = cost is not None
        sandbox_shown = True
        if len(right.plain) > available:
            while len(right.plain) > available and (cost_shown or sandbox_shown):
                if cost_shown:
                    cost_shown = False
                else:
                    sandbox_shown = False
                right = build_right(cost_shown, sandbox_shown)
        separator = "  ·  "
        model_text = clean_text(model, multiline=False)
        left_len = len(mode) + (len(separator) + len(model_text) if model_text else 0)
        if left_len + 2 + len(right.plain) > available and model_text:
            room = available - len(mode) - len(separator) - len(right.plain) - 2
            if room > 0:
                model_text = clip(model_text, room)
            else:
                model_text = ""
            left_len = len(mode) + (len(separator) + len(model_text) if model_text else 0)
        left = Text()
        left.append(mode, style=f"bold {mode_colour}" if mode_colour else "bold")
        if model_text:
            left.append(separator, style="dim")
            left.append(model_text)
        gap = max(1, available - left_len - len(right.plain))
        full = Text()
        full.append_text(left)
        full.append(" " * gap)
        full.append_text(right)
        self.update(full)


class PromptInput(TextArea):
    """Multi-line prompt input with submit, history and popup navigation."""

    def __init__(self) -> None:
        super().__init__("", soft_wrap=True, id="prompt")
        self.placeholder = "Message Yantra…  / commands  @ files"

    async def _on_key(self, event: events.Key) -> None:
        key = event.key
        app = _app_of(self)
        if key == "enter":
            event.stop()
            event.prevent_default()
            await app.on_prompt_enter()
            return
        if key in ("shift+enter", "ctrl+j"):
            event.stop()
            event.prevent_default()
            self.insert("\n")
            app.on_input_changed(self.text)
            return
        if key in ("up", "down"):
            if app.picker_visible:
                event.stop()
                event.prevent_default()
                app.move_picker(-1 if key == "up" else 1)
                return
            row, _col = self.cursor_location
            if key == "up" and row == 0:
                previous = app.history_previous()
                if previous is not None:
                    event.stop()
                    event.prevent_default()
                    self.set_input_text(previous)
                    return
            if key == "down" and row >= self.text.count("\n"):
                following = app.history_next()
                if following is not None:
                    event.stop()
                    event.prevent_default()
                    self.set_input_text(following)
                    return
        if key == "tab" and app.picker_visible:
            event.stop()
            event.prevent_default()
            await app.accept_picker()
            return
        await super()._on_key(event)

    def set_input_text(self, text: str) -> None:
        """Replace input text and place the cursor at the end."""
        self.load_text(text)
        lines = text.split("\n")
        self.move_cursor((max(0, len(lines) - 1), len(lines[-1])))
        _app_of(self).on_input_changed(self.text)

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        del event
        wrapped = getattr(self, "wrapped_document", None)
        wrapped_height = getattr(wrapped, "height", None)
        if isinstance(wrapped_height, int):
            lines = wrapped_height
        else:
            lines = self.text.count("\n") + 1
        border = 0
        for edge_name in ("border_top", "border_bottom"):
            edge = getattr(self.styles, edge_name, None)
            if edge is not None and edge[0] not in (None, "none"):
                border += 1
        self.styles.height = min(_MAX_INPUT_LINES, max(1, lines)) + border
        try:
            _app_of(self).on_input_changed(self.text)
        except Exception:
            pass


def format_tool_summary(name: str, arguments: dict[str, JsonValue]) -> str:
    """Shared helper for previews outside the widget."""
    return clip(
        clean_text(f"{name} {_primary_argument(name, arguments)}".strip(), multiline=False), 160
    )


def iter_tool_names(value: object) -> list[str]:
    """Best-effort conversion of a public tools attribute into names."""
    result: list[str] = []
    if value is None:
        return result
    raw: object = value() if callable(value) else value
    if isinstance(raw, Iterable):
        iterable = cast(Iterable[object], raw)
        for item in iterable:
            if isinstance(item, str):
                result.append(item)
            else:
                name = getattr(item, "name", None)
                if isinstance(name, str):
                    result.append(name)
    return result
