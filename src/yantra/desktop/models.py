"""Immutable, redaction-safe view models for the desktop client core.

Only allowlisted scalar fields are represented here. Raw service payloads,
credentials, tokens and unrestricted event payloads are never stored on these
objects; rendered text is always produced through :mod:`yantra.cli_events`.
"""

from __future__ import annotations

from dataclasses import dataclass


class DesktopServiceError(RuntimeError):
    """The desktop client could not attach to the local runtime service."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True, slots=True)
class SetupStatus:
    """Active model/account/session/host/storage context shown by the shell."""

    model: str | None = None
    account: str | None = None
    session: str | None = None
    host: str = "local runtime service"
    storage_mode: str = "local embedded"


@dataclass(frozen=True, slots=True)
class SessionSummary:
    """One owner-scoped session known to this desktop client."""

    session_id: str


@dataclass(frozen=True, slots=True)
class TaskView:
    """Canonical view of one agent task run."""

    run_id: str
    session_id: str
    state: str
    label: str
    done: bool
    cursor: int | None


@dataclass(frozen=True, slots=True)
class AccountView:
    """Allowlisted projection of one connect account binding."""

    account_id: str
    provider: str
    status: str
    alias: str | None
    display_email: str | None


@dataclass(frozen=True, slots=True)
class AuthorizationView:
    """Public authorization attempt data (never tokens or verifiers)."""

    attempt_id: str
    authorization_url: str
    expires_at: str | None


@dataclass(frozen=True, slots=True)
class DisconnectView:
    """Result of disconnecting one account binding."""

    account_id: str
    disconnected: bool
    provider_revoked: bool
    instructions: str | None


@dataclass(frozen=True, slots=True)
class RemoteBindingView:
    """Allowlisted projection of one remote binding."""

    binding_id: str
    channel: str
    state: str
    online: bool | None = None


@dataclass(frozen=True, slots=True)
class PairingView:
    """Short single-use remote pairing challenge shown to the owner."""

    channel: str
    code: str
    challenge_id: str | None
    expires_at: str | None


@dataclass(frozen=True, slots=True)
class RemoteStatusView:
    """Redacted remote online state across bindings."""

    online: bool | None
    binding: RemoteBindingView | None
    bindings: tuple[RemoteBindingView, ...]


@dataclass(frozen=True, slots=True)
class RemoteRevokeView:
    """Result of revoking one remote binding."""

    binding_id: str
    revoked: bool
    state: str


@dataclass(frozen=True, slots=True)
class ApprovalView:
    """Rendered allowlisted approval preview plus its optional digest."""

    approval_id: str
    status: str | None
    digest: str | None
    rendered: str


@dataclass(frozen=True, slots=True)
class ApprovalResolution:
    """Outcome of an approval/denial request.

    ``submitted`` is false when the request was refused locally (missing or
    invalid digest, digest mismatch); no service call was made in that case.
    """

    approval_id: str
    decision: str
    submitted: bool
    rendered: str
    message: str


@dataclass(frozen=True, slots=True)
class EventEntry:
    """One deduplicated, redacted event line."""

    sequence: int
    event_type: str | None
    text: str


@dataclass(frozen=True, slots=True)
class EventPage:
    """Result of one event inspector poll."""

    entries: tuple[EventEntry, ...]
    cursor: int
    has_more: bool
    reconnected: bool
    error: str | None = None
