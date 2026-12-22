"""Thin service-backed adapters for the v1 YANTRA CLI.

Every lifecycle command goes through :class:`RuntimeServiceClient` discovery
and the same typed client methods used by the SDK. This module never starts a
background service, never accepts credentials on argv and never prints raw
event or approval payloads.
"""

from __future__ import annotations

import asyncio
import getpass
import re
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Protocol, cast
from urllib.parse import urlencode
from uuid import UUID

from yantra.cli_events import render_approval, render_event, render_status
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.runtime.models import AgentRunConfig
from yantra.runtime.service.client import RuntimeServiceClient
from yantra.runtime.service.discovery import DiscoveryError, default_state_dir
from yantra.runtime.service.ipc import RuntimeServiceError

_DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_CALLBACK_TIMEOUT_SECONDS = 300.0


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

    async def accounts_list(self) -> dict[str, object]: ...

    async def accounts_disconnect(self, account_id: str) -> dict[str, object]: ...

    async def accounts_begin_connect(
        self, provider: str, *, redirect_uri: str | None = None
    ) -> dict[str, object]: ...

    async def accounts_reauthorize(
        self, account_id: str, *, redirect_uri: str | None = None
    ) -> dict[str, object]: ...

    async def accounts_complete_connect(
        self, attempt_id: str, callback_url: str
    ) -> dict[str, object]: ...

    async def remote_list(self) -> dict[str, object]: ...

    async def remote_revoke(self, binding_id: str) -> dict[str, object]: ...

    async def remote_status(self, binding_id: str | None = None) -> dict[str, object]: ...

    async def remote_begin_pair(self, channel: str) -> dict[str, object]: ...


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
            f"({detail}). This command requires runtime service discovery and "
            "does not start background services; start or connect a runtime service first."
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


def _field_text(value: object, *, max_length: int = 200) -> str | None:
    """Return bounded printable text for one allowlisted scalar field."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        cleaned = "".join(
            char if char.isprintable() and char not in "\r\n\t" else " " for char in value
        )
        cleaned = " ".join(cleaned.split())
        if not cleaned:
            return None
        return cleaned[:max_length]
    return None


def _print_authorization_started(result: Mapping[str, object], *, subject: str) -> int:
    attempt_id = _field_text(result.get("attempt_id"))
    url = _field_text(result.get("authorization_url"), max_length=2048)
    expires = _field_text(result.get("expires_at"))
    if attempt_id is None or url is None:
        print("Runtime service error: account authorization response is malformed")
        return 1
    print(f"{subject} authorization started.")
    print(f"Attempt: {attempt_id}")
    print(f"Authorization URL: {url}")
    if expires is not None:
        print(f"Expires: {expires}")
    print(
        "Open the URL in a browser to authorize; no credentials were accepted on the command line."
    )
    return 0


def _print_connected_account(summary: Mapping[str, object]) -> None:
    account_id = _field_text(summary.get("account_id")) or "?"
    provider = _field_text(summary.get("provider")) or "unknown"
    status = _field_text(summary.get("status")) or "unknown"
    alias = _field_text(summary.get("alias")) or "-"
    email = _field_text(summary.get("display_email")) or "-"
    print(f"Account connected: {account_id}")
    print(f"Provider: {provider}  Status: {status}  Alias: {alias}  Email: {email}")


async def _run_authorization_flow(
    client: ServiceClient,
    *,
    subject: str,
    begin: Callable[[str], Awaitable[dict[str, object]]],
    manual: bool,
    callback_timeout_seconds: float | None,
) -> int:
    from yantra.integrations.accounts.oauth import LoopbackCallbackServer, OAuthError

    timeout = (
        callback_timeout_seconds
        if callback_timeout_seconds is not None
        else _CALLBACK_TIMEOUT_SECONDS
    )
    loopback = LoopbackCallbackServer(timeout_seconds=timeout)
    redirect_uri = await loopback.start()
    if manual:
        # No listener is needed when the user pastes the redirected URL.
        await loopback.close()
    try:
        result = await begin(redirect_uri)
    except BaseException:
        await loopback.close()
        raise
    status = _print_authorization_started(result, subject=subject)
    if status != 0:
        await loopback.close()
        return status
    attempt_id = _field_text(result.get("attempt_id"))
    if attempt_id is None:
        await loopback.close()
        print("Runtime service error: account authorization response is malformed")
        return 1
    if manual:
        raw = await asyncio.to_thread(
            getpass.getpass, "Paste the full redirected URL (input is not echoed): "
        )
        callback_url = raw.strip()
        if not callback_url:
            print("Error: no callback URL was provided")
            return 2
    else:
        print("Waiting for the browser authorization callback...")
        try:
            params = await loopback.wait_for_callback(timeout_seconds=timeout)
        except OAuthError as exc:
            print(f"Error: {exc}")
            return 1
        callback_url = f"{redirect_uri}?{urlencode(params)}"
        print("Authorization callback received.")
    account = await client.accounts_complete_connect(attempt_id, callback_url)
    _print_connected_account(account)
    return 0


async def connect_begin_command(
    client: ServiceClient,
    *,
    provider: str,
    manual: bool = False,
    callback_timeout_seconds: float | None = None,
) -> int:
    """Start account authorization, complete it via loopback or manual paste."""
    return await _run_authorization_flow(
        client,
        subject=f"Account {provider}",
        begin=lambda redirect_uri: client.accounts_begin_connect(
            provider, redirect_uri=redirect_uri
        ),
        manual=manual,
        callback_timeout_seconds=callback_timeout_seconds,
    )


async def connect_list_command(client: ServiceClient) -> int:
    """List connected accounts using an allowlisted scalar projection."""
    result = await client.accounts_list()
    raw = result.get("accounts")
    if not isinstance(raw, list):
        print("Runtime service error: accounts list is malformed")
        return 1
    entries = cast(list[object], raw)
    if not entries:
        print("No connected accounts.")
        return 0
    for item in entries:
        if not isinstance(item, dict):
            print("Runtime service error: account entry is malformed")
            return 1
        entry = cast(dict[str, object], item)
        account_id = _field_text(entry.get("account_id")) or "?"
        provider = _field_text(entry.get("provider")) or "unknown"
        status = _field_text(entry.get("status")) or "unknown"
        alias = _field_text(entry.get("alias")) or "-"
        email = _field_text(entry.get("display_email")) or "-"
        print(
            f"Account: {account_id} provider={provider} status={status} alias={alias} email={email}"
        )
    return 0


async def connect_disconnect_command(client: ServiceClient, *, account_id: str) -> int:
    """Disconnect one account and report provider revocation state."""
    result = await client.accounts_disconnect(account_id)
    if result.get("disconnected") is not True:
        print("Runtime service error: account disconnect response is malformed")
        return 1
    returned = _field_text(result.get("account_id")) or _field_text(account_id) or "?"
    print(f"Account disconnected: {returned}")
    if result.get("provider_revoked") is True:
        print("Provider revocation: performed")
    else:
        print("Provider revocation: not performed (remove app access manually at the provider)")
    instructions = _field_text(result.get("instructions"), max_length=512)
    if instructions is not None:
        print(f"Instructions: {instructions}")
    return 0


async def connect_reauthorize_command(
    client: ServiceClient,
    *,
    account_id: str,
    manual: bool = False,
    callback_timeout_seconds: float | None = None,
) -> int:
    """Start a fresh authorization attempt for an existing account binding."""

    async def begin(redirect_uri: str) -> dict[str, object]:
        result = await client.accounts_reauthorize(account_id, redirect_uri=redirect_uri)
        return result

    return await _run_authorization_flow(
        client,
        subject=f"Account {account_id} reauthorization",
        begin=begin,
        manual=manual,
        callback_timeout_seconds=callback_timeout_seconds,
    )


async def remote_pair_command(client: ServiceClient, *, channel: str) -> int:
    """Create a short single-use pairing challenge and print only its code."""
    result = await client.remote_begin_pair(channel)
    code = _field_text(result.get("code"))
    if code is None:
        print("Runtime service error: remote pairing response is malformed")
        return 1
    challenge_id = _field_text(result.get("challenge_id"))
    expires = _field_text(result.get("expires_at"))
    print(f"Remote pairing started for {channel}.")
    if challenge_id is not None:
        print(f"Challenge: {challenge_id}")
    print(f"Pairing code: {code}")
    if expires is not None:
        print(f"Expires: {expires}")
    print("Send this code from a private chat with the official bot.")
    return 0


async def remote_list_command(client: ServiceClient) -> int:
    """List remote bindings using an allowlisted scalar projection."""
    result = await client.remote_list()
    raw = result.get("bindings")
    if not isinstance(raw, list):
        print("Runtime service error: remote binding list is malformed")
        return 1
    entries = cast(list[object], raw)
    if not entries:
        print("No remote bindings.")
        return 0
    for item in entries:
        if not isinstance(item, dict):
            print("Runtime service error: remote binding entry is malformed")
            return 1
        entry = cast(dict[str, object], item)
        binding_id = _field_text(entry.get("binding_id")) or "?"
        channel = _field_text(entry.get("channel")) or "unknown"
        state = _field_text(entry.get("state")) or "unknown"
        print(f"Binding: {binding_id} channel={channel} state={state} online=no")
    return 0


async def remote_revoke_command(client: ServiceClient, *, binding_id: str) -> int:
    """Revoke one remote binding through the service pairing authority."""
    result = await client.remote_revoke(binding_id)
    if result.get("revoked") is not True:
        print("Runtime service error: remote revoke response is malformed")
        return 1
    returned = _field_text(result.get("binding_id")) or _field_text(binding_id) or "?"
    state = _field_text(result.get("state")) or "unknown"
    print(f"Remote binding revoked: {returned} state={state}")
    return 0


async def remote_status_command(client: ServiceClient, *, binding_id: str | None = None) -> int:
    """Show redacted remote online state for all bindings or one binding."""
    result = await client.remote_status(binding_id)
    if binding_id is None:
        raw = result.get("bindings")
        if not isinstance(raw, list):
            print("Runtime service error: remote status response is malformed")
            return 1
        online = "yes" if result.get("online") is True else "no"
        print(f"Remote online: {online}")
        entries = cast(list[object], raw)
        if not entries:
            print("No remote bindings.")
            return 0
        for item in entries:
            if not isinstance(item, dict):
                print("Runtime service error: remote status entry is malformed")
                return 1
            entry = cast(dict[str, object], item)
            entry_id = _field_text(entry.get("binding_id")) or "?"
            channel = _field_text(entry.get("channel")) or "unknown"
            state = _field_text(entry.get("state")) or "unknown"
            entry_online = "yes" if entry.get("online") is True else "no"
            print(f"Binding: {entry_id} channel={channel} state={state} online={entry_online}")
        return 0
    returned = _field_text(result.get("binding_id")) or _field_text(binding_id) or "?"
    known = "yes" if result.get("known") is True else "no"
    state = _field_text(result.get("state")) or "unknown"
    online = "yes" if result.get("online") is True else "no"
    print(f"Remote binding: {returned} known={known} state={state} online={online}")
    return 0
