"""Toolkit-neutral YANTRA desktop client core.

This package is pure Python and contains no GUI toolkit dependency. It provides
view models and controllers over :class:`RuntimeServiceClient` for setup state,
sessions, agent task runs, Connect/Remote actions, digest-bound approvals and a
redacted, cursor-reconnecting event inspector. Closing the desktop client
detaches it and never stops the consented host service.
"""

from yantra.desktop.client import DesktopClient, connect_desktop_client
from yantra.desktop.inspector import EventInspector, EventPage
from yantra.desktop.models import (
    AccountView,
    ApprovalResolution,
    ApprovalView,
    AuthorizationView,
    DesktopServiceError,
    DisconnectView,
    EventEntry,
    PairingView,
    RemoteBindingView,
    RemoteRevokeView,
    RemoteStatusView,
    SessionSummary,
    SetupStatus,
    TaskView,
)

__all__ = [
    "AccountView",
    "ApprovalResolution",
    "ApprovalView",
    "AuthorizationView",
    "DesktopClient",
    "DesktopServiceError",
    "DisconnectView",
    "EventEntry",
    "EventInspector",
    "EventPage",
    "PairingView",
    "RemoteBindingView",
    "RemoteRevokeView",
    "RemoteStatusView",
    "SessionSummary",
    "SetupStatus",
    "TaskView",
    "connect_desktop_client",
]
