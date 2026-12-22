"""Stdlib line-mode TUI adapter over the local runtime service client.

The TUI shows active model/account/session/host/storage mode, renders only
redacted/allowlisted events, reconnects by durable cursor with deduplication,
shows canonical status labels (preserving unknown outcomes), supports approval
preview plus explicit digest-bound approve/deny, and cancellation. It accepts
injected text streams and any structural client so it is fully testable.
"""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable, Mapping
from typing import TextIO, cast
from uuid import UUID

from yantra.cli_events import render_approval, render_event, render_status
from yantra.cli_runtime import ServiceClient, valid_digest
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.runtime.models import AgentRunConfig
from yantra.runtime.service.ipc import RuntimeServiceError, ServiceConnectionError

type Reconnect = Callable[[], Awaitable[ServiceClient]]

_HELP = """Commands:
  status                       show the active run status
  events                       read new redacted events from the durable cursor
  approvals                    list pending approvals (redacted preview)
  show <approval-id>           preview one pending approval
  approve <approval-id> <digest>   approve with the exact preview digest
  deny <approval-id> <digest>      deny with the exact preview digest
  cancel                       request cancellation of the active run
  start <objective...>         start a run with the active model
  attach <run-id> <session-id> attach to an existing run by cursor
  model <name...>              select the displayed active model
  account <label...>           select the displayed active account
  help                         show this command list
  quit                         leave the line-mode TUI""".splitlines()


def _text(value: UUID | str | None) -> str | None:
    return None if value is None else str(value)


class LineTui:
    """Line-oriented TUI session over one service client."""

    def __init__(
        self,
        client: ServiceClient,
        *,
        run_id: UUID | str | None = None,
        session_id: UUID | str | None = None,
        model: str | None = None,
        account: str | None = None,
        host: str = "local runtime service",
        storage_mode: str = "local embedded",
        input_stream: TextIO | None = None,
        output_stream: TextIO | None = None,
        page_limit: int = 100,
        reconnect: Reconnect | None = None,
    ) -> None:
        self.client = client
        self.run_id: str | None = _text(run_id)
        self.session_id: str | None = _text(session_id)
        self.model = model
        self.account = account
        self.host = host
        self.storage_mode = storage_mode
        self._input: TextIO = input_stream if input_stream is not None else sys.stdin
        self._output: TextIO = output_stream if output_stream is not None else sys.stdout
        self._page_limit = page_limit
        self._reconnect = reconnect
        self._cursor = 0
        self._seen: set[int] = set()

    def _write(self, text: str) -> None:
        self._output.write(text + "\n")
        flush = getattr(self._output, "flush", None)
        if callable(flush):
            flush()

    def _render_header(self) -> None:
        self._write("YANTRA TUI (line mode)")
        self._write(f"Model: {self.model or 'none selected'}")
        self._write(f"Account: {self.account or 'none selected'}")
        self._write(f"Session: {self.session_id or 'none'}")
        self._write(f"Host: {self.host}")
        self._write(f"Storage mode: {self.storage_mode}")

    async def run(self) -> int:
        """Render the header and process lines until EOF or ``quit``."""
        self._render_header()
        while True:
            self._write("yantra> ")
            line = self._input.readline()
            if line == "":
                return 0
            keep_going = await self.handle_line(line)
            if not keep_going:
                return 0

    async def handle_line(self, line: str) -> bool:
        stripped = line.strip()
        if not stripped:
            return True
        parts = stripped.split()
        command = parts[0].lower()
        arguments = parts[1:]
        if command in {"quit", "exit"}:
            return False
        if command == "help":
            for entry in _HELP:
                self._write(entry)
            return True
        if command == "status":
            await self._status()
            return True
        if command in {"events", "poll"}:
            await self._poll_events()
            return True
        if command == "cancel":
            await self._cancel()
            return True
        if command == "approvals":
            if arguments and arguments[0].lower() == "show":
                await self._show_approval(arguments[1:])
            else:
                await self._list_approvals()
            return True
        if command == "show":
            await self._show_approval(arguments)
            return True
        if command in {"approve", "deny"}:
            await self._resolve_approval(command, arguments)
            return True
        if command == "start":
            await self._start(" ".join(arguments))
            return True
        if command == "attach":
            await self._attach(arguments)
            return True
        if command == "model":
            if arguments:
                self.model = " ".join(arguments)
                self._write(f"Model: {self.model}")
            else:
                self._write(f"Model: {self.model or 'none selected'}")
            return True
        if command == "account":
            if arguments:
                self.account = " ".join(arguments)
                self._write(f"Account: {self.account}")
            else:
                self._write(f"Account: {self.account or 'none selected'}")
            return True
        self._write(f"Unknown command: {command}. Type 'help' for commands.")
        return True

    async def _status(self) -> None:
        if not self._require_run():
            return
        try:
            snapshot = await self.client.run_status(self._require_run_id(), self._require_session())
        except RuntimeServiceError as exc:
            self._write(f"Status failed: {exc.message}")
            return
        self._write(render_status(snapshot))

    async def _cancel(self) -> None:
        if not self._require_run():
            return
        try:
            result = await self.client.cancel_run(self._require_run_id(), self._require_session())
        except RuntimeServiceError as exc:
            self._write(f"Cancel failed: {exc.message}")
            return
        cancelled = result.get("cancelled") is True
        label = "cancelled" if cancelled else "outcome unknown"
        self._write(f"Cancel requested: {'yes' if cancelled else 'unknown'}")
        self._write(f"state={label}")

    async def _poll_events(self) -> None:
        if not self._require_run():
            return
        run_id = self._require_run_id()
        session_id = self._require_session()
        for _attempt in range(3):
            try:
                page = await self.client.events_page(
                    run_id,
                    session_id,
                    after_sequence=self._cursor,
                    limit=self._page_limit,
                )
            except ServiceConnectionError as exc:
                self._write(
                    f"Connection lost ({exc.message}); reconnecting from cursor {self._cursor}."
                )
                if self._reconnect is not None:
                    try:
                        self.client = await self._reconnect()
                    except RuntimeServiceError as reconnect_exc:
                        self._write(f"Reconnect failed: {reconnect_exc.message}")
                        return
                continue
            except RuntimeServiceError as exc:
                self._write(f"Event read failed: {exc.message}")
                return
            self._render_page(page)
            return
        self._write(f"Event stream unavailable; cursor preserved at {self._cursor} for reconnect.")

    def _render_page(self, page: Mapping[str, object]) -> None:
        raw_events = page.get("events")
        if not isinstance(raw_events, list):
            self._write("Event page is malformed; cursor preserved.")
            return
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
            self._write(render_event(event))
        cursor = page.get("cursor")
        if type(cursor) is int and cursor > self._cursor:
            self._cursor = cursor

    async def _list_approvals(self) -> None:
        try:
            result = await self.client.call("approvals.list", {})
        except RuntimeServiceError as exc:
            self._write(f"Approvals unavailable: {exc.message}")
            return
        raw = result.get("approvals")
        if raw is None:
            raw = result.get("pending")
        if raw is None or (isinstance(raw, list) and not raw):
            self._write("No pending approvals.")
            return
        if not isinstance(raw, list):
            self._write("Approvals list is malformed.")
            return
        for item in cast(list[object], raw):
            if isinstance(item, dict):
                self._write(render_approval(cast(dict[str, object], item)))
                self._write("")

    async def _show_approval(self, arguments: list[str]) -> None:
        if not arguments:
            self._write("Usage: show <approval-id>")
            return
        approval_id = arguments[0]
        try:
            result = await self.client.call("approvals.show", {"approval_id": approval_id})
        except RuntimeServiceError as exc:
            self._write(f"Approval preview unavailable: {exc.message}")
            return
        self._write(render_approval(result))

    async def _resolve_approval(self, decision: str, arguments: list[str]) -> None:
        if len(arguments) < 2:
            self._write(f"Usage: {decision} <approval-id> <digest>")
            self._write("No approval or denial was sent; the exact preview digest is required.")
            return
        approval_id, digest = arguments[0], arguments[1]
        if not valid_digest(digest):
            self._write("Digest must be a lowercase sha256 hex digest; no action taken.")
            return
        try:
            result = await self.client.resolve_approval(
                approval_id, expected_digest=digest, decision=decision
            )
        except RuntimeServiceError as exc:
            self._write(f"Approval {decision} failed: {exc.message}")
            return
        self._write(f"Approval {decision} submitted.")
        self._write(render_approval(result))

    async def _start(self, objective: str) -> None:
        if not objective.strip():
            self._write("Usage: start <objective...>")
            return
        if not self.model:
            self._write("Select a model first with 'model <name>'.")
            return
        try:
            if self.session_id is None:
                session = await self.client.create_session()
                self.session_id = str(session)
            session_uuid = UUID(self.session_id)
            config = AgentRunConfig(
                model=self.model,
                messages=(Message(role=MessageRole.USER, content=(TextContent(text=objective),)),),
                session_id=session_uuid,
            )
            payload = cast(dict[str, object], config.model_dump(mode="json"))
            run_id = await self.client.start_run(self.session_id, payload)
        except ValueError:
            self._write("Session identifier is not a UUID.")
            return
        except RuntimeServiceError as exc:
            self._write(f"Start failed: {exc.message}")
            return
        self.run_id = str(run_id)
        self._cursor = 0
        self._seen.clear()
        self._write(f"Run started: {self.run_id}")
        self._write(f"Session: {self.session_id}")

    async def _attach(self, arguments: list[str]) -> None:
        if len(arguments) < 2:
            self._write("Usage: attach <run-id> <session-id>")
            return
        run_id, session_id = arguments[0], arguments[1]
        try:
            UUID(run_id)
            UUID(session_id)
        except ValueError:
            self._write("Run and session identifiers must be UUIDs.")
            return
        self.run_id = run_id
        self.session_id = session_id
        self._cursor = 0
        self._seen.clear()
        self._write(f"Attached run {run_id} session {session_id} from cursor 0.")

    def _require_run(self) -> bool:
        if self.run_id is None or self.session_id is None:
            self._write("No active run or session. Use 'start <objective...>' or attach.")
            return False
        return True

    def _require_run_id(self) -> str:
        run_id = self.run_id
        if run_id is None:
            raise RuntimeServiceError("no active run")
        return run_id

    def _require_session(self) -> str:
        session_id = self.session_id
        if session_id is None:
            raise RuntimeServiceError("no active session")
        return session_id
