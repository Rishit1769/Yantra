"""Redacted event inspector with durable cursor reconnect and deduplication.

The inspector re-reads event pages strictly after its durable cursor. If the
connection is lost it calls the injected connector and retries from the same
cursor; events already observed are never rendered twice. Rendering always
goes through :func:`yantra.cli_events.render_event`, which projects only
allowlisted scalar fields so credentials and raw payloads never surface.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import cast

from yantra.cli_events import render_event
from yantra.cli_runtime import ServiceClient
from yantra.desktop.models import EventEntry, EventPage
from yantra.runtime.service.ipc import IpcProtocolError, RuntimeServiceError, ServiceConnectionError

type Reconnector = Callable[[], Awaitable[ServiceClient]]

_MAX_RECONNECT_ATTEMPTS = 3


class EventInspector:
    """Cursor-based event reader bound to one attached desktop client."""

    def __init__(
        self,
        client: ServiceClient,
        *,
        reconnect: Reconnector | None = None,
        page_limit: int = 100,
        cursor: int = 0,
    ) -> None:
        if not 1 <= page_limit <= 256:
            raise ValueError("page_limit must be between 1 and 256")
        if type(cursor) is not int or cursor < 0:
            raise ValueError("cursor must be a non-negative integer")
        self.client = client
        self._reconnect = reconnect
        self._page_limit = page_limit
        self._cursor = cursor
        self._seen: set[int] = set()
        self._run_id: str | None = None
        self._session_id: str | None = None

    @property
    def cursor(self) -> int:
        """Durable cursor of the last consumed event sequence."""
        return self._cursor

    @property
    def seen_sequences(self) -> frozenset[int]:
        """Sequences already rendered by this inspector instance."""
        return frozenset(self._seen)

    def attach(self, run_id: str, session_id: str, *, cursor: int = 0) -> None:
        """Bind the inspector to one run/session from a durable cursor."""
        if not run_id.strip() or not session_id.strip():
            raise ValueError("run and session identifiers must be non-empty")
        if type(cursor) is not int or cursor < 0:
            raise ValueError("cursor must be a non-negative integer")
        self._run_id = run_id
        self._session_id = session_id
        self._cursor = cursor
        self._seen = {sequence for sequence in range(1, cursor + 1)}

    def reset(self) -> None:
        """Clear cursor and deduplication state for a new run."""
        self._cursor = 0
        self._seen.clear()

    async def poll(self) -> EventPage:
        """Read one page, reconnecting from the durable cursor on connection loss."""
        if self._run_id is None or self._session_id is None:
            return EventPage(
                entries=(),
                cursor=self._cursor,
                has_more=False,
                reconnected=False,
                error="inspector is not attached to a run",
            )
        reconnect_used = False
        last_error: str | None = None
        for _attempt in range(_MAX_RECONNECT_ATTEMPTS):
            try:
                page = await self.client.events_page(
                    self._run_id,
                    self._session_id,
                    after_sequence=self._cursor,
                    limit=self._page_limit,
                )
            except ServiceConnectionError as exc:
                last_error = exc.message
                if self._reconnect is None:
                    break
                try:
                    self.client = await self._reconnect()
                except (RuntimeServiceError, OSError) as reconnect_exc:
                    last_error = (
                        reconnect_exc.message
                        if isinstance(reconnect_exc, RuntimeServiceError)
                        else str(reconnect_exc)
                    )
                    break
                reconnect_used = True
                continue
            except RuntimeServiceError as exc:
                return EventPage(
                    entries=(),
                    cursor=self._cursor,
                    has_more=False,
                    reconnected=reconnect_used,
                    error=exc.message,
                )
            return self._consume(page, reconnect_used=reconnect_used)
        return EventPage(
            entries=(),
            cursor=self._cursor,
            has_more=False,
            reconnected=reconnect_used,
            error=last_error or "event stream unavailable; cursor preserved",
        )

    def _consume(self, page: dict[str, object], *, reconnect_used: bool) -> EventPage:
        raw_events = page.get("events")
        if not isinstance(raw_events, list):
            return EventPage(
                entries=(),
                cursor=self._cursor,
                has_more=False,
                reconnected=reconnect_used,
                error="event page is malformed; cursor preserved",
            )
        entries: list[EventEntry] = []
        try:
            for raw in cast(list[object], raw_events):
                if not isinstance(raw, dict):
                    continue
                event = cast(dict[str, object], raw)
                sequence = event.get("sequence")
                if type(sequence) is not int:
                    continue
                if sequence <= self._cursor or sequence in self._seen:
                    continue
                self._seen.add(sequence)
                self._cursor = sequence
                event_type = event.get("event_type")
                kind = event_type if isinstance(event_type, str) else None
                entries.append(
                    EventEntry(sequence=sequence, event_type=kind, text=render_event(event))
                )
        except IpcProtocolError as exc:
            return EventPage(
                entries=tuple(entries),
                cursor=self._cursor,
                has_more=False,
                reconnected=reconnect_used,
                error=exc.message,
            )
        cursor = page.get("cursor")
        if type(cursor) is int and cursor > self._cursor:
            self._cursor = cursor
        return EventPage(
            entries=tuple(entries),
            cursor=self._cursor,
            has_more=page.get("has_more") is True,
            reconnected=reconnect_used,
        )
