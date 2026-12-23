"""Inline approval queue and panel for the Yantra terminal UI."""

from __future__ import annotations

import json
import time
import unicodedata
from collections import deque
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Final, cast
from uuid import UUID

from pydantic import JsonValue
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Static

from yantra.app.approvals import remember_key
from yantra.app.events import ApprovalAnswer, ApprovalNeeded
from yantra.app.tui.widgets import clip, theme_color

APPROVAL_GUARD_SECONDS: Final = 0.3
_COVERAGE_CALLS: Final = "all {name} calls for this session"
_MAX_DIFF_LINES: Final = 500
_HIDDEN_WARNING: Final = "Contains hidden characters, shown as \\x.. or \\u...."
_ESCAPED_CATEGORIES: Final = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn"})


def _raw_text(value: object) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=True, sort_keys=True)
    except TypeError:
        return str(value)


def _escape_text(value: object, *, multiline: bool) -> tuple[str, bool]:
    raw = _raw_text(value)
    pieces: list[str] = []
    escaped = False
    for char in raw:
        if char == "\n":
            if multiline:
                pieces.append(char)
            else:
                pieces.append("\\n")
                escaped = True
            continue
        if char == "\t":
            if multiline:
                pieces.append(char)
            else:
                pieces.append("\\t")
                escaped = True
            continue
        category = unicodedata.category(char)
        if category in _ESCAPED_CATEGORIES or (category == "Zs" and char != " "):
            code = ord(char)
            if code <= 0xFF:
                pieces.append(f"\\x{code:02x}")
            elif code <= 0xFFFF:
                pieces.append(f"\\u{code:04x}")
            else:
                pieces.append(f"\\U{code:08x}")
            escaped = True
            continue
        pieces.append(char)
    return "".join(pieces), escaped


def exact_text(value: object, *, multiline: bool = True) -> str:
    """Render a value without removing or hiding any character."""
    text, _escaped = _escape_text(value, multiline=multiline)
    return text


def _contains_hidden(value: object) -> bool:
    if isinstance(value, str):
        return _escape_text(value, multiline=True)[1]
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return any(_contains_hidden(key) or _contains_hidden(item) for key, item in mapping.items())
    if isinstance(value, (list, tuple)):
        items = cast(list[object] | tuple[object, ...], value)
        return any(_contains_hidden(item) for item in items)
    return False


def coverage_text(tool_name: str, arguments: dict[str, JsonValue]) -> str:
    """Exactly what pressing ``a`` remembers for this session."""
    key = remember_key(tool_name, arguments)
    if key is not None and key[0] == "shell":
        command = clip(exact_text(key[1], multiline=False), 40)
        return f"this exact shell command ({command})"
    name = key[1] if key is not None else tool_name
    return _COVERAGE_CALLS.format(name=exact_text(name, multiline=False))


def badge_text(tool_name: str, arguments: dict[str, JsonValue]) -> str:
    """Short label for the approval header."""
    key = remember_key(tool_name, arguments)
    if key is not None and key[0] == "shell":
        return f"shell {clip(exact_text(key[1], multiline=False), 60)}"
    return exact_text(tool_name, multiline=False)


class ApprovalQueue:
    """FIFO queue of pending approvals with a per-item key guard."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._items: deque[ApprovalNeeded] = deque()
        self._shown_at = 0.0

    @property
    def current(self) -> ApprovalNeeded | None:
        return self._items[0] if self._items else None

    def __len__(self) -> int:
        return len(self._items)

    def push(self, event: ApprovalNeeded) -> None:
        if not self._items:
            self._shown_at = self._clock()
        if any(item.request_id == event.request_id for item in self._items):
            return
        self._items.append(event)

    def ready(self) -> bool:
        """False during the 300 ms grace period after an item appears."""
        return self.current is not None and self._clock() - self._shown_at >= APPROVAL_GUARD_SECONDS

    def pop_current(self) -> ApprovalNeeded | None:
        if not self._items:
            return None
        item = self._items.popleft()
        if self._items:
            self._shown_at = self._clock()
        return item

    def remove(self, request_id: UUID) -> tuple[ApprovalNeeded | None, bool]:
        """Remove an approval by id; return (removed item, whether it was current)."""
        current = self.current
        was_current = current is not None and current.request_id == request_id
        removed: ApprovalNeeded | None = None
        for item in list(self._items):
            if item.request_id == request_id:
                removed = item
                self._items.remove(item)
                break
        if removed is not None and was_current and self._items:
            self._shown_at = self._clock()
        return removed, was_current

    def clear(self) -> None:
        self._items.clear()


def answer_for_key(key: str) -> ApprovalAnswer | None:
    """Map an approval key press to an ApprovalAnswer."""
    if key in ("y", "Y", "once"):
        return "once"
    if key in ("a", "A", "session"):
        return "session"
    if key in ("n", "N", "escape", "deny"):
        return "deny"
    return None


def remaining_text(expires_at: datetime) -> str:
    """Human-readable approval time left."""
    now = datetime.now(UTC)
    expires = expires_at if expires_at.tzinfo is not None else expires_at.replace(tzinfo=UTC)
    seconds = int(max(0.0, (expires - now).total_seconds()))
    if seconds <= 0:
        return "expired"
    minutes, seconds = divmod(seconds, 60)
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def _append_clipped_lines(
    content: Text,
    text: str,
    *,
    prefix: str,
    style: str,
    warning_style: str,
) -> None:
    lines = text.splitlines()
    for line in lines[:_MAX_DIFF_LINES]:
        content.append(f"{prefix}{line}\n", style=style)
    if len(lines) > _MAX_DIFF_LINES:
        content.append(
            f"… {len(lines) - _MAX_DIFF_LINES} more lines not shown\n",
            style=warning_style,
        )


def _finish_body(content: Text, *, hidden: bool, warning: str) -> Text:
    if not hidden:
        return content
    warning_style = f"bold {warning}" if warning else "bold"
    body = Text()
    body.append(_HIDDEN_WARNING, style=warning_style)
    if content:
        body.append("\n")
    body.append_text(content)
    return body


def approval_body(
    event: ApprovalNeeded,
    *,
    success: str = "",
    error: str = "",
    warning: str = "",
) -> Text:
    """Full command, diff or arguments shown for an approval."""
    add_style = f"bold {success}" if success else "bold"
    remove_style = f"bold {error}" if error else "bold"
    warning_style = f"bold {warning}" if warning else "bold"
    content = Text()
    hidden = _contains_hidden(event.tool_name) or _contains_hidden(event.summary)
    if event.diff is not None and event.diff.strip():
        diff_text, diff_hidden = _escape_text(event.diff, multiline=True)
        hidden = hidden or diff_hidden
        lines = diff_text.splitlines()
        for index, line in enumerate(lines[:_MAX_DIFF_LINES]):
            if index:
                content.append("\n")
            if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
                content.append(line, style="dim")
            elif line.startswith("+"):
                content.append(line, style=add_style)
            elif line.startswith("-"):
                content.append(line, style=remove_style)
            else:
                content.append(line)
        if len(lines) > _MAX_DIFF_LINES:
            content.append(
                f"\n… {len(lines) - _MAX_DIFF_LINES} more lines not shown",
                style=warning_style,
            )
        return _finish_body(content, hidden=hidden, warning=warning)
    if event.tool_name == "shell":
        command = event.arguments.get("command")
        if isinstance(command, str):
            command_text, command_hidden = _escape_text(command, multiline=True)
            hidden = hidden or command_hidden
            content.append("$ ", style="dim")
            content.append(command_text)
            return _finish_body(content, hidden=hidden, warning=warning)
    if event.tool_name in ("write", "edit"):
        path = event.arguments.get("path")
        if isinstance(path, str):
            path_text, path_hidden = _escape_text(path, multiline=False)
            hidden = hidden or path_hidden
            content.append(f"path: {path_text}\n", style="dim")
        if event.tool_name == "write":
            body_content = event.arguments.get("content")
            if isinstance(body_content, str):
                content_text, content_hidden = _escape_text(body_content, multiline=True)
                hidden = hidden or content_hidden
                _append_clipped_lines(
                    content,
                    content_text,
                    prefix="+",
                    style=add_style,
                    warning_style=warning_style,
                )
                return _finish_body(content, hidden=hidden, warning=warning)
        old = event.arguments.get("old_text")
        new = event.arguments.get("new_text")
        if isinstance(old, str):
            old_text, old_hidden = _escape_text(old, multiline=True)
            hidden = hidden or old_hidden
            _append_clipped_lines(
                content,
                old_text,
                prefix="-",
                style=remove_style,
                warning_style=warning_style,
            )
        if isinstance(new, str):
            new_text, new_hidden = _escape_text(new, multiline=True)
            hidden = hidden or new_hidden
            _append_clipped_lines(
                content,
                new_text,
                prefix="+",
                style=add_style,
                warning_style=warning_style,
            )
        if isinstance(old, str) or isinstance(new, str):
            return _finish_body(content, hidden=hidden, warning=warning)
    arguments = event.arguments
    for key in sorted(arguments):
        value = arguments[key]
        key_text, key_hidden = _escape_text(key, multiline=False)
        hidden = hidden or key_hidden or _contains_hidden(value)
        value_text, value_hidden = _escape_text(value, multiline=True)
        hidden = hidden or value_hidden
        content.append(key_text, style="dim")
        content.append(": ")
        content.append(value_text + "\n")
    return _finish_body(content, hidden=hidden, warning=warning)


class ApprovalPanel(Vertical):
    """Replaces the input area while an approval is pending."""

    can_focus = True

    def __init__(self) -> None:
        super().__init__(id="approval")
        self.display = False
        self._header = Static(Text(""), markup=False, id="approval-header")
        self._body = Static(Text(""), markup=False, id="approval-body-text")
        self._footer = Static(Text(""), markup=False, id="approval-footer")
        self._event: ApprovalNeeded | None = None
        self._queued = 0

    def compose(self) -> ComposeResult:
        yield self._header
        with VerticalScroll(id="approval-body"):
            yield self._body
        yield self._footer

    def show_item(self, event: ApprovalNeeded, queued: int) -> None:
        self._event = event
        self._queued = queued
        accent = theme_color(self, "primary")
        warning = theme_color(self, "warning")
        header = Text()
        header.append("Approval needed", style=f"bold {warning}" if warning else "bold")
        header.append("  ")
        header.append(badge_text(event.tool_name, event.arguments))
        if event.summary:
            header.append("  " + clip(exact_text(event.summary, multiline=False), 100), style="dim")
        if queued:
            header.append(f"  (+{queued} queued)", style="dim")
        self._header.update(header)
        success = theme_color(self, "success")
        error = theme_color(self, "error")
        self._body.update(approval_body(event, success=success, error=error, warning=warning))
        self._refresh_footer(accent)
        try:
            scroll = self.query_one("#approval-body", VerticalScroll)
            scroll.scroll_home(animate=False)
        except Exception:
            pass
        self.call_after_refresh(self.refresh_time)

    def refresh_time(self) -> None:
        accent = theme_color(self, "primary")
        self._refresh_footer(accent)

    def _refresh_footer(self, accent: str) -> None:
        event = self._event
        if event is None:
            return
        coverage = coverage_text(event.tool_name, event.arguments)
        footer = Text()
        hidden_rows = self._rows_below()
        if hidden_rows:
            warning = theme_color(self, "warning")
            footer.append(
                f"{hidden_rows} more lines below, PageDown to read them\n",
                style=f"bold {warning}" if warning else "bold",
            )
        footer.append("y", style=f"bold {accent}" if accent else "bold")
        footer.append(" allow once   ")
        footer.append("a", style=f"bold {accent}" if accent else "bold")
        footer.append(f" allow {coverage}   ")
        footer.append("n/Esc", style=f"bold {accent}" if accent else "bold")
        footer.append(" deny   ")
        footer.append(f"· expires in {remaining_text(event.expires_at)}", style="dim")
        if self._queued:
            footer.append(f" · {self._queued} more queued", style="dim")
        self._footer.update(footer)

    def _rows_below(self) -> int:
        """Rows of the request that are out of view below the visible part."""
        try:
            scroll = self.query_one("#approval-body", VerticalScroll)
        except Exception:
            return 0
        return max(0, int(scroll.max_scroll_y - scroll.scroll_y))

    def set_queued(self, queued: int) -> None:
        self._queued = queued
        self.refresh_time()


__all__ = [
    "APPROVAL_GUARD_SECONDS",
    "ApprovalPanel",
    "ApprovalQueue",
    "answer_for_key",
    "approval_body",
    "badge_text",
    "coverage_text",
    "exact_text",
    "remaining_text",
]
