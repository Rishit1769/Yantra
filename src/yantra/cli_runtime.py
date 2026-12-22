"""Thin service-backed adapters for the v1 YANTRA CLI.

Every lifecycle command goes through :class:`RuntimeServiceClient` discovery
and the same typed client methods used by the SDK. This module never starts a
background service, never accepts credentials on argv and never prints raw
event or approval payloads.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Protocol, cast
from uuid import UUID

from yantra.cli_events import render_approval, render_event, render_status
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.runtime.models import AgentRunConfig
from yantra.runtime.service.client import RuntimeServiceClient
from yantra.runtime.service.discovery import DiscoveryError, default_state_dir
from yantra.runtime.service.ipc import RuntimeServiceError

_DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class CliServiceError(RuntimeError):
    """The CLI could not reach a local runtime service through discovery."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ServiceClient(Protocol):
    """Structural client surface shared by the service client and test fakes."""

    async def aclose(self) -> None: ...

    async def create_session(self) -> UUID: ...

    async def start_run(self, session_id: UUID | str, config: Mapping[str, object]) -> UUID: ...

    async def run_status(self, run_id: UUID | str, session_id: UUID | str) -> dict[str, object]: ...

    async def cancel_run(self, run_id: UUID | str, session_id: UUID | str) -> dict[str, object]: ...

    async def events_page(
        self,
        run_id: UUID | str,
        session_id: UUID | str,
        *,
        after_sequence: int = 0,
        limit: int = 256,
    ) -> dict[str, object]: ...

    async def resolve_approval(
        self,
        approval_id: UUID | str,
        *,
        expected_digest: str,
        decision: str,
    ) -> dict[str, object]: ...

    async def call(
        self, method: str, params: Mapping[str, object] | None = None
    ) -> dict[str, object]: ...


type ClientConnector = Callable[[], Awaitable[ServiceClient]]
type ServiceOperation = Callable[[ServiceClient], Awaitable[int]]


async def connect_service(state_dir: Path | None = None) -> ServiceClient:
    """Discover, verify and connect to the local runtime service."""
    directory = state_dir if state_dir is not None else default_state_dir()
    try:
        client = await RuntimeServiceClient.connect(directory, client_kind="cli")
    except (DiscoveryError, RuntimeServiceError, OSError) as exc:
        detail = exc.message if isinstance(exc, (DiscoveryError, RuntimeServiceError)) else str(exc)
        raise CliServiceError(
            "no runtime service is available "
            f"({detail}). This command does not start background services; "
            "start or connect a runtime service first."
        ) from exc
    return cast(ServiceClient, client)


async def run_service_operation(connect: ClientConnector, operation: ServiceOperation) -> int:
    """Connect, run one operation, and map service failures to a clear exit code."""
    try:
        client = await connect()
    except CliServiceError as exc:
        print(f"Error: {exc.message}")
        return 1
    try:
        return await operation(client)
    except RuntimeServiceError as exc:
        print(f"Runtime service error: {exc.message}")
        return 1
    except ValueError as exc:
        print(f"Error: {exc}")
        return 2
    finally:
        await client.aclose()


def _parse_uuid_text(value: str, label: str) -> UUID:
    try:
        return UUID(value)
    except ValueError:
        print(f"Error: {label} must be a UUID")
        raise ValueError(f"{label} must be a UUID") from None


def valid_digest(value: str) -> bool:
    """Return whether a digest is a lowercase sha256 hex digest."""
    return bool(_DIGEST_PATTERN.fullmatch(value))


async def run_command(
    client: ServiceClient,
    *,
    model: str,
    objective: str,
    session_id: str | None,
    max_steps: int,
    max_tool_calls: int,
    timeout_seconds: float,
) -> int:
    """Start one run over the configured runtime service."""
    if not model.strip():
        print("Error: --model must not be empty")
        return 2
    if not objective.strip():
        print("Error: --objective must not be empty")
        return 2
    if session_id is None:
        session = await client.create_session()
    else:
        session = _parse_uuid_text(session_id, "session")
    config = AgentRunConfig(
        model=model,
        messages=(Message(role=MessageRole.USER, content=(TextContent(text=objective),)),),
        max_steps=max_steps,
        max_tool_calls=max_tool_calls,
        timeout_seconds=timeout_seconds,
        session_id=session,
    )
    payload = cast(dict[str, object], config.model_dump(mode="json"))
    run_id = await client.start_run(session, payload)
    print(f"Run started: {run_id}")
    print(f"Session: {session}")
    print("Use 'yantra status', 'yantra events' or 'yantra cancel' with these identifiers.")
    return 0


async def status_command(client: ServiceClient, *, run_id: str, session_id: str) -> int:
    """Show one run's current state snapshot."""
    _parse_uuid_text(run_id, "run id")
    _parse_uuid_text(session_id, "session")
    snapshot = await client.run_status(run_id, session_id)
    print(render_status(snapshot))
    return 0


async def cancel_command(client: ServiceClient, *, run_id: str, session_id: str) -> int:
    """Request cooperative cancellation of one run."""
    _parse_uuid_text(run_id, "run id")
    _parse_uuid_text(session_id, "session")
    result = await client.cancel_run(run_id, session_id)
    cancelled = result.get("cancelled")
    print(f"Run cancel requested: {'yes' if cancelled is True else 'unknown'}")
    print(f"Status: {render_status({'state': 'cancelled' if cancelled is True else 'unknown'})}")
    return 0


async def events_command(
    client: ServiceClient,
    *,
    run_id: str,
    session_id: str,
    after: int,
    limit: int,
) -> int:
    """Read one redacted event page strictly after a durable cursor."""
    _parse_uuid_text(run_id, "run id")
    _parse_uuid_text(session_id, "session")
    page = await client.events_page(run_id, session_id, after_sequence=after, limit=limit)
    raw_events = page.get("events")
    if not isinstance(raw_events, list):
        print("Runtime service error: events page is malformed")
        return 1
    cursor = page.get("cursor")
    cursor_value = cursor if type(cursor) is int else after
    for raw in cast(list[object], raw_events):
        if not isinstance(raw, dict):
            print("Runtime service error: event entry is malformed")
            return 1
        event = cast(dict[str, object], raw)
        print(render_event(event))
        sequence = event.get("sequence")
        if type(sequence) is int and sequence > cursor_value:
            cursor_value = sequence
    print(f"Events cursor: {cursor_value}")
    if page.get("has_more") is True:
        print("More events available; re-run with --after " + str(cursor_value))
    return 0


async def approvals_list_command(client: ServiceClient) -> int:
    """List pending approval summaries if the runtime service exposes them."""
    result = await client.call("approvals.list", {})
    raw = result.get("approvals")
    if raw is None:
        raw = result.get("pending")
    if raw is None:
        print("No pending approvals.")
        return 0
    if not isinstance(raw, list):
        print("Runtime service error: approvals list is malformed")
        return 1
    entries = cast(list[object], raw)
    if not entries:
        print("No pending approvals.")
        return 0
    for item in entries:
        if isinstance(item, dict):
            print(render_approval(cast(dict[str, object], item)))
            print("")
    return 0


async def approvals_show_command(client: ServiceClient, *, approval_id: str) -> int:
    """Show one pending approval preview with allowlisted fields."""
    _parse_uuid_text(approval_id, "approval id")
    result = await client.call("approvals.show", {"approval_id": approval_id})
    print(render_approval(result))
    return 0


async def approvals_resolve_command(
    client: ServiceClient,
    *,
    approval_id: str,
    digest: str,
    decision: str,
) -> int:
    """Resolve one approval through the same digest-bound client method as the SDK."""
    if decision not in ("approve", "deny"):
        print("Error: decision must be approve or deny")
        return 2
    if not valid_digest(digest):
        print("Error: --digest must be a lowercase sha256 hex digest")
        return 2
    _parse_uuid_text(approval_id, "approval id")
    result = await client.resolve_approval(approval_id, expected_digest=digest, decision=decision)
    print(f"Approval {decision} submitted.")
    print(render_approval(result))
    return 0


def run_async_operation(connect: ClientConnector, operation: ServiceOperation) -> int:
    """Entry point used by the synchronous CLI for one service-backed operation."""
    return asyncio.run(run_service_operation(connect, operation))
