"""Frozen wire contracts for host-side remote ingress (approved spec 21.3-21.5)."""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

BoundedRemoteId = Annotated[
    str,
    Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$"),
]

MAX_CONTENT_REFS = 8
MAX_SAFE_TEXT = 4000
SUPPORTED_SCHEMA_VERSION = 1

_SENSITIVE_TEXT = re.compile(
    r"(?i)(\b(?:api[_-]?key|access[_-]?token|password|secret|authorization)\b\s*[:=]\s*)"
    r"([^\s,;]+)"
)
_BEARER_TEXT = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_TRUNCATION_MARKER = "...[truncated]"


class RemoteChannel(StrEnum):
    """Supported official chat channels."""

    TELEGRAM = "telegram"
    DISCORD = "discord"


class RemoteCommand(StrEnum):
    """Normalized remote commands (spec 22.3).

    Message text is always an objective, never a shell command or approval.
    """

    START = "start"
    STATUS = "status"
    CANCEL = "cancel"
    SELECT_MODEL = "select_model"
    SELECT_INSTANCE = "select_instance"
    SELECT_SESSION = "select_session"
    FILE_EXCHANGE = "file_exchange"
    APPROVAL_REQUEST_HINT = "approval_request_hint"
    DENY_HINT = "deny_hint"


class ProhibitedRemoteAction(StrEnum):
    """Actions that are always denied regardless of granted remote scopes."""

    SHELL = "shell"
    SENSITIVE_FILE_EXPORT = "sensitive_file_export"
    ACCOUNT_MODIFICATION = "account_modification"
    DESTRUCTIVE_EFFECT = "destructive_effect"
    APPROVAL = "approval"


class RemoteScope(StrEnum):
    """Explicitly grantable restricted remote scopes."""

    START = "remote.start"
    STATUS = "remote.status"
    CANCEL = "remote.cancel"
    SELECT = "remote.select"
    FILE_EXCHANGE = "remote.file_exchange"


class BindingState(StrEnum):
    """Lifecycle state of a host-side relay binding."""

    ACTIVE = "active"
    REVOKED = "revoked"


class ResultStatus(StrEnum):
    """Normalized host result status."""

    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNAVAILABLE = "unavailable"
    EXPIRED = "expired"
    LOCAL_APPROVAL_REQUIRED = "local_approval_required"


class DeliveryState(StrEnum):
    """Delivery receipt state; provider accepted is distinct from user read."""

    PENDING = "pending"
    PROVIDER_ACCEPTED = "provider_accepted"
    USER_READ = "user_read"
    FAILED = "failed"
    EXPIRED = "expired"


class DecisionOutcome(StrEnum):
    """Host ingress decision outcome."""

    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    REJECTED = "rejected"
    LOCAL_APPROVAL_REQUIRED = "local_approval_required"


def _require_aware(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return value


class RemoteEnvelope(BaseModel):
    """Normalized inbound remote request envelope (spec 21.3 and 21.5).

    The host validates schema version, binding, expiry, replay window, body
    digest, deduplication identifiers, sequence and policy before constructing
    a restricted principal. Relay signatures never prove human intent.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = Field(default=SUPPORTED_SCHEMA_VERSION, ge=1, le=9999)
    envelope_id: BoundedRemoteId
    channel: RemoteChannel
    platform_event_id: BoundedRemoteId
    platform_user_id: BoundedRemoteId
    chat_id: BoundedRemoteId
    binding_id: BoundedRemoteId
    instance_id: BoundedRemoteId
    session_ref: BoundedRemoteId | None = None
    command: RemoteCommand
    content_refs: tuple[BoundedRemoteId, ...] = Field(default=(), max_length=MAX_CONTENT_REFS)
    issued_at: datetime
    expires_at: datetime
    correlation_id: BoundedRemoteId
    nonce: BoundedRemoteId
    sequence: int = Field(ge=0, le=2**63 - 1)
    body_digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("issued_at", "expires_at")
    @classmethod
    def _validate_aware(cls, value: datetime) -> datetime:
        return _require_aware(value, "timestamp")

    @model_validator(mode="after")
    def _validate_window(self) -> RemoteEnvelope:
        if self.expires_at <= self.issued_at:
            raise ValueError("expires_at must be after issued_at")
        return self


class RelayBinding(BaseModel):
    """Revocable host-side binding of one platform identity to one instance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    binding_id: BoundedRemoteId
    instance_id: BoundedRemoteId
    owner_ref: BoundedRemoteId
    channel: RemoteChannel
    user_id: BoundedRemoteId
    allowed_chat_id: BoundedRemoteId
    granted_remote_scopes: frozenset[RemoteScope] = frozenset()
    state: BindingState = BindingState.ACTIVE
    created_at: datetime
    revoked_at: datetime | None = None

    @field_validator("created_at")
    @classmethod
    def _validate_created(cls, value: datetime) -> datetime:
        return _require_aware(value, "created_at")

    @field_validator("revoked_at")
    @classmethod
    def _validate_revoked_at(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return _require_aware(value, "revoked_at")

    @model_validator(mode="after")
    def _validate_revocation(self) -> RelayBinding:
        if self.state is BindingState.REVOKED and self.revoked_at is None:
            raise ValueError("revoked binding requires revoked_at")
        if self.state is BindingState.ACTIVE and self.revoked_at is not None:
            raise ValueError("active binding must not carry revoked_at")
        return self


class RemoteResult(BaseModel):
    """Bounded remote response; safe_text is redacted and truncated output."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    correlation_id: BoundedRemoteId
    run_id: BoundedRemoteId | None = None
    status: ResultStatus
    safe_text: str = Field(default="", max_length=MAX_SAFE_TEXT)
    artifact_refs: tuple[BoundedRemoteId, ...] = Field(default=(), max_length=MAX_CONTENT_REFS)
    approval_preview: str | None = Field(default=None, max_length=MAX_SAFE_TEXT)
    delivery_state: DeliveryState
    event_cursor: str | None = Field(default=None, max_length=128)


def make_safe_result(text: str, max_chars: int = MAX_SAFE_TEXT) -> str:
    """Redact secret patterns and bound output length with an explicit marker.

    Mirrors the redaction patterns used by the observability logger so remote
    responses never forward bearer tokens or key/value credentials to chat.
    """

    if max_chars < 1 or max_chars > MAX_SAFE_TEXT:
        raise ValueError(f"max_chars must be between 1 and {MAX_SAFE_TEXT}")
    redacted = _SENSITIVE_TEXT.sub(r"\1[REDACTED]", text)
    redacted = _BEARER_TEXT.sub("Bearer [REDACTED]", redacted)
    if len(redacted) <= max_chars:
        return redacted
    if max_chars <= len(_TRUNCATION_MARKER):
        return _TRUNCATION_MARKER[:max_chars]
    keep = max_chars - len(_TRUNCATION_MARKER)
    return redacted[:keep] + _TRUNCATION_MARKER


__all__ = [
    "MAX_CONTENT_REFS",
    "MAX_SAFE_TEXT",
    "SUPPORTED_SCHEMA_VERSION",
    "BoundedRemoteId",
    "BindingState",
    "DecisionOutcome",
    "DeliveryState",
    "ProhibitedRemoteAction",
    "RelayBinding",
    "RemoteChannel",
    "RemoteCommand",
    "RemoteEnvelope",
    "RemoteResult",
    "RemoteScope",
    "ResultStatus",
    "make_safe_result",
]
