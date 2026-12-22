"""Toolkit-neutral desktop client controller over the runtime service IPC.

All mutations go through the same service client methods the CLI and SDK use.
The controller never starts a runtime or background service and never accesses
persistence directly. Closing the desktop detaches the client (``aclose``) and
leaves any consented host service running.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import cast
from uuid import UUID

from yantra.cli_events import render_approval, status_label
from yantra.cli_runtime import ServiceClient, valid_digest
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.desktop.inspector import EventInspector, Reconnector
from yantra.desktop.models import (
    AccountView,
    ApprovalResolution,
    ApprovalView,
    AuthorizationView,
    DesktopServiceError,
    DisconnectView,
    PairingView,
    RemoteBindingView,
    RemoteRevokeView,
    RemoteStatusView,
    SessionSummary,
    SetupStatus,
    TaskView,
)
from yantra.runtime.models import AgentRunConfig
from yantra.runtime.service.client import RuntimeServiceClient
from yantra.runtime.service.discovery import DiscoveryError
from yantra.runtime.service.ipc import RuntimeServiceError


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


def _uuid_text(value: str, label: str) -> str:
    try:
        return str(UUID(value))
    except ValueError as exc:
        raise ValueError(f"{label} must be a UUID") from exc


async def _discover_client(state_dir: Path | None) -> ServiceClient:
    """Attach to an existing runtime service; never starts a background service."""
    directory = state_dir if state_dir is not None else None
    try:
        if directory is None:
            client = await RuntimeServiceClient.connect(_default_state_dir(), client_kind="desktop")
        else:
            client = await RuntimeServiceClient.connect(directory, client_kind="desktop")
    except (DiscoveryError, RuntimeServiceError, OSError) as exc:
        detail = exc.message if isinstance(exc, (DiscoveryError, RuntimeServiceError)) else str(exc)
        raise DesktopServiceError(
            "no runtime service is available "
            f"({detail}). The desktop client requires runtime service discovery and "
            "does not start background services; start or attach with explicit consent first."
        ) from exc
    return cast(ServiceClient, client)


def _default_state_dir() -> Path:
    from yantra.runtime.service.discovery import default_state_dir

    return default_state_dir()


async def connect_desktop_client(state_dir: Path | None = None) -> ServiceClient:
    """Discover and attach to the local runtime service with client kind ``desktop``."""
    return await _discover_client(state_dir)


def _extract_digest(record: Mapping[str, object]) -> str | None:
    for key in ("digest", "expected_digest", "preview_digest"):
        text = _field_text(record.get(key))
        if text is not None and valid_digest(text):
            return text
    preview = record.get("preview")
    if isinstance(preview, dict):
        nested = cast(dict[str, object], preview)
        for key in ("digest", "preview_digest"):
            text = _field_text(nested.get(key))
            if text is not None and valid_digest(text):
                return text
    approval = record.get("approval")
    if isinstance(approval, dict):
        return _extract_digest(cast(dict[str, object], approval))
    return None


def _approval_view(record: Mapping[str, object]) -> ApprovalView:
    nested = record.get("approval")
    source: Mapping[str, object] = (
        cast(dict[str, object], nested) if isinstance(nested, dict) else record
    )
    approval_id = (
        _field_text(source.get("approval_id"))
        or _field_text(source.get("id"))
        or _field_text(record.get("approval_id"))
        or "?"
    )
    status = _field_text(source.get("status")) or _field_text(record.get("status"))
    return ApprovalView(
        approval_id=approval_id,
        status=status,
        digest=_extract_digest(source) or _extract_digest(record),
        rendered=render_approval(source),
    )


def _account_view(entry: Mapping[str, object]) -> AccountView:
    return AccountView(
        account_id=_field_text(entry.get("account_id")) or "?",
        provider=_field_text(entry.get("provider")) or "unknown",
        status=_field_text(entry.get("status")) or "unknown",
        alias=_field_text(entry.get("alias")),
        display_email=_field_text(entry.get("display_email")),
    )


def _binding_view(entry: Mapping[str, object], *, with_online: bool) -> RemoteBindingView:
    online_value = entry.get("online")
    online = online_value if isinstance(online_value, bool) else None
    return RemoteBindingView(
        binding_id=_field_text(entry.get("binding_id")) or "?",
        channel=_field_text(entry.get("channel")) or "unknown",
        state=_field_text(entry.get("state")) or "unknown",
        online=online if with_online else None,
    )


class DesktopClient:
    """Controller for one attached desktop client session."""

    def __init__(
        self,
        client: ServiceClient,
        *,
        model: str | None = None,
        account: str | None = None,
        host: str = "local runtime service",
        storage_mode: str = "local embedded",
        session_id: str | None = None,
        run_id: str | None = None,
        reconnect: Reconnector | None = None,
        page_limit: int = 100,
    ) -> None:
        self._client = client
        self.model = model
        self.account = account
        self.host = host
        self.storage_mode = storage_mode
        self.session_id: str | None = _uuid_text(session_id, "session") if session_id else None
        self.run_id: str | None = _uuid_text(run_id, "run id") if run_id else None
        self._reconnect = reconnect
        self._page_limit = page_limit
        self._sessions: list[SessionSummary] = []
        if self.session_id is not None:
            self._sessions.append(SessionSummary(session_id=self.session_id))
        self._detached = False
        self.inspector = EventInspector(
            client,
            reconnect=self._reconnect_inspector,
            page_limit=page_limit,
        )

    @property
    def attached(self) -> bool:
        """Whether the controller still holds an open client connection."""
        return not self._detached

    async def _reconnect_inspector(self) -> ServiceClient:
        if self._detached:
            raise DesktopServiceError("desktop client is detached")
        if self._reconnect is None:
            raise DesktopServiceError("no reconnect connector is configured")
        replacement = await self._reconnect()
        self._client = replacement
        return replacement

    def setup_status(self) -> SetupStatus:
        """Return the active model/account/session/host/storage context."""
        return SetupStatus(
            model=self.model,
            account=self.account,
            session=self.session_id,
            host=self.host,
            storage_mode=self.storage_mode,
        )

    def list_sessions(self) -> tuple[SessionSummary, ...]:
        """List sessions created or attached through this desktop client."""
        return tuple(self._sessions)

    async def create_session(self) -> SessionSummary:
        """Create one owner-scoped session through the runtime service."""
        self._require_attached()
        session = await self._client.create_session()
        summary = SessionSummary(session_id=str(session))
        if all(existing.session_id != summary.session_id for existing in self._sessions):
            self._sessions.append(summary)
        if self.session_id is None:
            self.session_id = summary.session_id
        return summary

    def attach_session(self, session_id: str) -> SessionSummary:
        """Select an existing session identifier as the active session."""
        normalized = _uuid_text(session_id, "session")
        summary = SessionSummary(session_id=normalized)
        if all(existing.session_id != normalized for existing in self._sessions):
            self._sessions.append(summary)
        self.session_id = normalized
        return summary

    async def start_task(
        self,
        objective: str,
        *,
        model: str | None = None,
        session_id: str | None = None,
        max_steps: int = 8,
        max_tool_calls: int = 16,
        timeout_seconds: float = 300.0,
    ) -> TaskView:
        """Start an agent task run through the same config contract as the CLI."""
        self._require_attached()
        selected_model = model if model is not None else self.model
        if selected_model is None or not selected_model.strip():
            raise ValueError("a model must be selected before starting a task")
        if not objective.strip():
            raise ValueError("objective must not be empty")
        if session_id is not None:
            selected_session = self.attach_session(session_id)
        elif self.session_id is not None:
            selected_session = SessionSummary(session_id=self.session_id)
        else:
            selected_session = await self.create_session()
        session_uuid = UUID(selected_session.session_id)
        config = AgentRunConfig(
            model=selected_model,
            messages=(Message(role=MessageRole.USER, content=(TextContent(text=objective),)),),
            max_steps=max_steps,
            max_tool_calls=max_tool_calls,
            timeout_seconds=timeout_seconds,
            session_id=session_uuid,
        )
        payload = cast(dict[str, object], config.model_dump(mode="json"))
        run_id = await self._client.start_run(selected_session.session_id, payload)
        self.run_id = str(run_id)
        self.session_id = selected_session.session_id
        self.inspector = EventInspector(
            self._client,
            reconnect=self._reconnect_inspector,
            page_limit=self._page_limit,
        )
        self.inspector.attach(str(run_id), selected_session.session_id)
        state = "queued"
        return TaskView(
            run_id=str(run_id),
            session_id=selected_session.session_id,
            state=state,
            label=status_label(state),
            done=False,
            cursor=0,
        )

    async def refresh_task(self, run_id: str | None = None) -> TaskView:
        """Fetch the current run snapshot and map it to a canonical status label."""
        self._require_attached()
        resolved_run = run_id if run_id is not None else self.run_id
        if resolved_run is None or self.session_id is None:
            raise ValueError("no active task run is selected")
        snapshot = await self._client.run_status(resolved_run, self.session_id)
        raw_state = snapshot.get("state")
        if raw_state is None:
            raw_state = snapshot.get("status")
        state = raw_state if isinstance(raw_state, str) else "outcome_unknown"
        cursor_value = snapshot.get("cursor")
        cursor = cursor_value if type(cursor_value) is int else None
        return TaskView(
            run_id=resolved_run,
            session_id=self.session_id,
            state=state,
            label=status_label(state),
            done=snapshot.get("done") is True,
            cursor=cursor,
        )

    async def cancel_task(self, run_id: str | None = None) -> TaskView:
        """Request cooperative cancellation of the active or given run."""
        self._require_attached()
        resolved_run = run_id if run_id is not None else self.run_id
        if resolved_run is None or self.session_id is None:
            raise ValueError("no active task run is selected")
        result = await self._client.cancel_run(resolved_run, self.session_id)
        cancelled = result.get("cancelled") is True
        state = "cancelled" if cancelled else "outcome_unknown"
        return TaskView(
            run_id=resolved_run,
            session_id=self.session_id,
            state=state,
            label=status_label(state),
            done=cancelled,
            cursor=None,
        )

    # ------------------------------------------------------- Connect actions
    async def list_accounts(self) -> tuple[AccountView, ...]:
        """List connected accounts with an allowlisted projection."""
        self._require_attached()
        result = await self._client.accounts_list()
        raw = result.get("accounts")
        if not isinstance(raw, list):
            raise ValueError("accounts list is malformed")
        views: list[AccountView] = []
        for item in cast(list[object], raw):
            if not isinstance(item, dict):
                raise ValueError("account entry is malformed")
            views.append(_account_view(cast(dict[str, object], item)))
        return tuple(views)

    async def begin_connect(
        self, provider: str, *, redirect_uri: str | None = None
    ) -> AuthorizationView:
        """Start account authorization through the service account capability."""
        self._require_attached()
        if not provider.strip():
            raise ValueError("provider must not be empty")
        result = await self._client.accounts_begin_connect(provider, redirect_uri=redirect_uri)
        attempt_id = _field_text(result.get("attempt_id"))
        url = _field_text(result.get("authorization_url"), max_length=2048)
        if attempt_id is None or url is None:
            raise ValueError("account authorization response is malformed")
        return AuthorizationView(
            attempt_id=attempt_id,
            authorization_url=url,
            expires_at=_field_text(result.get("expires_at")),
        )

    async def complete_connect(self, attempt_id: str, callback_url: str) -> AccountView:
        """Complete authorization with the loopback callback URL.

        The callback URL is forwarded only to the service and is never stored
        or rendered by the desktop client.
        """
        self._require_attached()
        if not attempt_id.strip() or not callback_url.strip():
            raise ValueError("attempt_id and callback_url must not be empty")
        result = await self._client.accounts_complete_connect(attempt_id, callback_url)
        source = result.get("account")
        account = cast(dict[str, object], source) if isinstance(source, dict) else result
        return _account_view(account)

    async def reauthorize_account(
        self, account_id: str, *, redirect_uri: str | None = None
    ) -> AuthorizationView:
        """Start a fresh authorization attempt for an existing binding."""
        self._require_attached()
        result = await self._client.accounts_reauthorize(account_id, redirect_uri=redirect_uri)
        attempt_id = _field_text(result.get("attempt_id"))
        url = _field_text(result.get("authorization_url"), max_length=2048)
        if attempt_id is None or url is None:
            raise ValueError("account authorization response is malformed")
        return AuthorizationView(
            attempt_id=attempt_id,
            authorization_url=url,
            expires_at=_field_text(result.get("expires_at")),
        )

    async def disconnect_account(self, account_id: str) -> DisconnectView:
        """Disconnect one account through the service binding registry."""
        self._require_attached()
        if not account_id.strip():
            raise ValueError("account_id must not be empty")
        result = await self._client.accounts_disconnect(account_id)
        if result.get("disconnected") is not True:
            raise ValueError("account disconnect response is malformed")
        returned = _field_text(result.get("account_id")) or account_id
        return DisconnectView(
            account_id=returned,
            disconnected=True,
            provider_revoked=result.get("provider_revoked") is True,
            instructions=_field_text(result.get("instructions"), max_length=512),
        )

    # -------------------------------------------------------- Remote actions
    async def list_remote_bindings(self) -> tuple[RemoteBindingView, ...]:
        """List owner-scoped remote bindings with an allowlisted projection."""
        self._require_attached()
        result = await self._client.remote_list()
        raw = result.get("bindings")
        if not isinstance(raw, list):
            raise ValueError("remote binding list is malformed")
        views: list[RemoteBindingView] = []
        for item in cast(list[object], raw):
            if not isinstance(item, dict):
                raise ValueError("remote binding entry is malformed")
            views.append(_binding_view(cast(dict[str, object], item), with_online=False))
        return tuple(views)

    async def pair_remote(self, channel: str) -> PairingView:
        """Create a short single-use pairing challenge for one channel."""
        self._require_attached()
        if not channel.strip():
            raise ValueError("channel must not be empty")
        result = await self._client.remote_begin_pair(channel)
        code = _field_text(result.get("code"))
        if code is None:
            raise ValueError("remote pairing response is malformed")
        return PairingView(
            channel=channel,
            code=code,
            challenge_id=_field_text(result.get("challenge_id")),
            expires_at=_field_text(result.get("expires_at")),
        )

    async def remote_status(self, binding_id: str | None = None) -> RemoteStatusView:
        """Return redacted remote online state for all bindings or one binding."""
        self._require_attached()
        result = await self._client.remote_status(binding_id)
        if binding_id is None:
            raw = result.get("bindings")
            if not isinstance(raw, list):
                raise ValueError("remote status response is malformed")
            bindings: list[RemoteBindingView] = []
            for item in cast(list[object], raw):
                if not isinstance(item, dict):
                    raise ValueError("remote status entry is malformed")
                bindings.append(_binding_view(cast(dict[str, object], item), with_online=True))
            online_value = result.get("online")
            return RemoteStatusView(
                online=online_value if isinstance(online_value, bool) else None,
                binding=None,
                bindings=tuple(bindings),
            )
        online_raw = result.get("online")
        binding = RemoteBindingView(
            binding_id=_field_text(result.get("binding_id")) or binding_id,
            channel=_field_text(result.get("channel")) or "unknown",
            state=_field_text(result.get("state")) or "unknown",
            online=online_raw if isinstance(online_raw, bool) else None,
        )
        return RemoteStatusView(online=binding.online, binding=binding, bindings=(binding,))

    async def revoke_remote(self, binding_id: str) -> RemoteRevokeView:
        """Revoke one remote binding through the service pairing authority."""
        self._require_attached()
        if not binding_id.strip():
            raise ValueError("binding_id must not be empty")
        result = await self._client.remote_revoke(binding_id)
        if result.get("revoked") is not True:
            raise ValueError("remote revoke response is malformed")
        return RemoteRevokeView(
            binding_id=_field_text(result.get("binding_id")) or binding_id,
            revoked=True,
            state=_field_text(result.get("state")) or "unknown",
        )

    # ------------------------------------------------------ Approval views
    async def list_approvals(self) -> tuple[ApprovalView, ...]:
        """List pending approval previews through the allowlisted renderer."""
        self._require_attached()
        result = await self._client.call("approvals.list", {})
        raw = result.get("approvals")
        if raw is None:
            raw = result.get("pending")
        if raw is None:
            return ()
        if not isinstance(raw, list):
            raise ValueError("approvals list is malformed")
        views: list[ApprovalView] = []
        for item in cast(list[object], raw):
            if isinstance(item, dict):
                views.append(_approval_view(cast(dict[str, object], item)))
        return tuple(views)

    async def show_approval(self, approval_id: str) -> ApprovalView:
        """Show one exact approval preview with allowlisted fields."""
        self._require_attached()
        normalized = _uuid_text(approval_id, "approval id")
        result = await self._client.call("approvals.show", {"approval_id": normalized})
        return _approval_view(result)

    async def resolve_approval(
        self,
        approval_id: str,
        *,
        digest: str | None,
        decision: str,
        preview_digest: str | None = None,
    ) -> ApprovalResolution:
        """Resolve one pending approval and refuse ambiguous input.

        Only the exact decision ``"approve"`` approves; any other or ambiguous
        decision text defaults to ``"deny"``. A lower-case sha256 digest is
        mandatory. If the digest is missing, invalid, or does not match the
        loaded preview digest, no service call is made and the safe default is
        returned with ``submitted=False``.
        """
        self._require_attached()
        normalized_id = _uuid_text(approval_id, "approval id")
        normalized_decision = "approve" if decision.strip().lower() == "approve" else "deny"
        if digest is None or not valid_digest(digest):
            return ApprovalResolution(
                approval_id=normalized_id,
                decision="deny",
                submitted=False,
                rendered="(no action taken)",
                message="a lowercase sha256 preview digest is required; no action was sent",
            )
        if preview_digest is not None and digest != preview_digest:
            return ApprovalResolution(
                approval_id=normalized_id,
                decision="deny",
                submitted=False,
                rendered="(no action taken)",
                message="digest does not match the loaded preview digest; no action was sent",
            )
        result = await self._client.resolve_approval(
            normalized_id, expected_digest=digest, decision=normalized_decision
        )
        return ApprovalResolution(
            approval_id=normalized_id,
            decision=normalized_decision,
            submitted=True,
            rendered=render_approval(result),
            message=f"approval {normalized_decision} submitted",
        )

    # ------------------------------------------------------------- lifecycle
    async def detach(self) -> None:
        """Detach the desktop client without stopping the consented host service."""
        if self._detached:
            return
        self._detached = True
        await self._client.aclose()

    def _require_attached(self) -> None:
        if self._detached:
            raise DesktopServiceError("desktop client is detached")
