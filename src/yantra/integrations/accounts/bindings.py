"""Account binding lifecycle, owner-scoped registry and write-preview defaults.

Implements the immutable identity/lifecycle contract of dream_build.md §17.5
and the multi-account selection rules of §17.7.1: account keys derive from
immutable provider/issuer/subject(/tenant) identity, bindings never carry raw
tokens, and write resolution never silently substitutes another account.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from yantra.core.errors import YantraError
from yantra.security.credentials import CredentialError, CredentialReference

from .vault import TokenVault, TokenVaultError

logger = logging.getLogger(__name__)


class AccountError(YantraError):
    """Base error for account binding operations."""

    code = "account_error"


class AccountNotFoundError(AccountError):
    """No binding exists for the requested account/owner pair."""

    code = "account_not_found"


class AccountConflictError(AccountError):
    """A binding with the same account id or immutable account key already exists."""

    code = "account_conflict"


class AccountSelectionError(AccountError):
    """An explicit or default account could not be resolved for a write."""

    code = "account_selection_error"


class InvalidAccountStateError(AccountError):
    """An operation is not valid for the binding's current lifecycle status."""

    code = "account_invalid_state"


class AccountStatus(StrEnum):
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    EXPIRED = "EXPIRED"
    CONSENT_REQUIRED = "CONSENT_REQUIRED"
    REVOKED = "REVOKED"
    DISCONNECTED = "DISCONNECTED"
    ERROR = "ERROR"


ProviderName = Literal["google", "microsoft"]


def canonical_account_key(
    *,
    provider: str,
    issuer: str,
    subject: str,
    tenant_hint: str | None,
) -> str:
    """Hash immutable identity attributes; display email is deliberately excluded."""
    encoded = json.dumps(
        [provider, issuer, subject, tenant_hint],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class AccountBinding(BaseModel):
    """Immutable account identity/lifecycle record. Never contains tokens."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    account_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    provider: ProviderName
    issuer: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    tenant_hint: str | None = None
    display_email: str = Field(min_length=1)
    alias: str = Field(min_length=1)
    granted_scopes: tuple[str, ...] = ()
    local_tool_grants: tuple[str, ...] = ()
    credential_ref: str = Field(min_length=1)
    status: AccountStatus = AccountStatus.CONNECTING
    last_verified_at: datetime | None = None
    grant_version: int = Field(default=1, ge=1)

    @field_validator("credential_ref")
    @classmethod
    def _validate_credential_ref(cls, value: str) -> str:
        try:
            ref = CredentialReference.parse(value)
        except CredentialError as exc:
            raise ValueError("credential_ref must be a valid credential reference") from exc
        if ref.scheme != "keyring":
            raise ValueError("account credentials must use an OS keyring reference")
        return str(ref)

    @property
    def account_key(self) -> str:
        return canonical_account_key(
            provider=self.provider,
            issuer=self.issuer,
            subject=self.subject,
            tenant_hint=self.tenant_hint,
        )


class ConnectorTool(BaseModel):
    """Typed connector operation bound to an explicit account reference."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    account_ref: str = Field(min_length=1)
    required_provider_scopes: tuple[str, ...] = ()
    required_local_scopes: tuple[str, ...] = ()
    input_schema: dict[str, Any]
    effect_class: str = Field(min_length=1)


class WritePreviewAccount(BaseModel):
    """Account identity shown in every write preview."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    account_id: str
    alias: str
    display_email: str


class RevocationResult(BaseModel):
    """Outcome of provider-side token revocation or manual-removal guidance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    revoked: bool
    instructions: str | None = None


class ProviderRevocationPort(Protocol):
    """Optional provider-side revocation capability."""

    def revoke(self, binding: AccountBinding) -> RevocationResult: ...


_PENDING_APPROVAL_CANCELLER = Callable[[str], None]


class AccountRegistry:
    """In-memory, owner-scoped account binding registry."""

    def __init__(
        self,
        vault: TokenVault,
        *,
        provider_revoker: ProviderRevocationPort | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._vault = vault
        self._provider_revoker = provider_revoker
        self._clock = clock if clock is not None else _utc_now
        self._bindings: dict[str, AccountBinding] = {}
        self._keys: dict[tuple[str, str], str] = {}
        self._defaults: dict[tuple[str, str], str] = {}
        self._pending_cancellers: dict[tuple[str, str], list[_PENDING_APPROVAL_CANCELLER]] = {}

    def connect(self, binding: AccountBinding) -> AccountBinding:
        """Promote a CONNECTING binding to CONNECTED and register it."""
        if binding.status is not AccountStatus.CONNECTING:
            raise InvalidAccountStateError("connect requires a CONNECTING binding")
        if binding.account_id in self._bindings:
            raise AccountConflictError("account binding id already exists")
        key_pair = (binding.owner_id, binding.account_key)
        if key_pair in self._keys:
            raise AccountConflictError("account binding already exists for this identity")
        connected = binding.model_copy(
            update={
                "status": AccountStatus.CONNECTED,
                "last_verified_at": self._clock(),
                "credential_ref": str(CredentialReference.parse(binding.credential_ref)),
            }
        )
        self._bindings[connected.account_id] = connected
        self._keys[key_pair] = connected.account_id
        logger.info(
            "account binding connected id=%s provider=%s",
            connected.account_id,
            connected.provider,
        )
        return connected

    def get(self, account_id: str) -> AccountBinding:
        binding = self._bindings.get(account_id)
        if binding is None:
            raise AccountNotFoundError("account binding was not found")
        return binding

    def list_for_owner(self, owner_id: str) -> tuple[AccountBinding, ...]:
        return tuple(b for b in self._bindings.values() if b.owner_id == owner_id)

    def select(self, owner_id: str, account_id: str) -> AccountBinding:
        """Select an exact binding; never falls back to another account."""
        binding = self._bindings.get(account_id)
        if binding is None or binding.owner_id != owner_id:
            raise AccountNotFoundError("account binding was not found for this owner")
        return binding

    def set_default(self, owner_id: str, agent_id: str, account_id: str) -> AccountBinding:
        """Configure the explicit default account for an agent."""
        binding = self.select(owner_id, account_id)
        if binding.status is not AccountStatus.CONNECTED:
            raise InvalidAccountStateError("default account must be CONNECTED")
        self._defaults[(owner_id, agent_id)] = account_id
        return binding

    def clear_default(self, owner_id: str, agent_id: str) -> None:
        self._defaults.pop((owner_id, agent_id), None)

    def resolve_for_write(
        self,
        owner_id: str,
        agent_id: str,
        account_id: str | None = None,
    ) -> AccountBinding:
        """Resolve explicit account id or the configured agent default."""
        chosen = account_id if account_id is not None else self._defaults.get((owner_id, agent_id))
        if chosen is None:
            raise AccountSelectionError("no account selected and no default configured for agent")
        binding = self.select(owner_id, chosen)
        if binding.status is not AccountStatus.CONNECTED:
            raise InvalidAccountStateError("selected account is not CONNECTED")
        return binding

    def preview_for_write(
        self,
        owner_id: str,
        agent_id: str,
        account_id: str | None = None,
    ) -> WritePreviewAccount:
        binding = self.resolve_for_write(owner_id, agent_id, account_id)
        return WritePreviewAccount(
            account_id=binding.account_id,
            alias=binding.alias,
            display_email=binding.display_email,
        )

    def register_pending_approval_canceller(
        self,
        owner_id: str,
        account_id: str,
        callback: _PENDING_APPROVAL_CANCELLER,
    ) -> None:
        self.select(owner_id, account_id)
        self._pending_cancellers.setdefault((owner_id, account_id), []).append(callback)

    def mark_status(
        self,
        account_id: str,
        status: AccountStatus,
        *,
        last_verified_at: datetime | None = None,
    ) -> AccountBinding:
        """Replace status metadata for an existing binding (internal lifecycle hook)."""
        current = self.get(account_id)
        update: dict[str, Any] = {"status": status}
        if last_verified_at is not None:
            update["last_verified_at"] = last_verified_at
        updated = current.model_copy(update=update)
        self._bindings[account_id] = updated
        return updated

    def disconnect(self, owner_id: str, account_id: str) -> RevocationResult:
        """Disconnect a binding, revoking local access and deleting stored tokens."""
        binding = self.select(owner_id, account_id)
        disconnected = binding.model_copy(
            update={
                "status": AccountStatus.DISCONNECTED,
                "local_tool_grants": (),
                "last_verified_at": self._clock(),
            }
        )
        self._bindings[account_id] = disconnected
        self._defaults = {
            key: value for key, value in self._defaults.items() if value != account_id
        }
        canceller_key = (owner_id, account_id)
        for callback in self._pending_cancellers.pop(canceller_key, []):
            callback(account_id)
        try:
            self._vault.delete(disconnected.credential_ref)
        except TokenVaultError:
            logger.warning("account disconnect could not delete vault credential id=%s", account_id)
            raise
        if self._provider_revoker is None:
            return RevocationResult(
                revoked=False,
                instructions=(
                    f"Open {disconnected.provider} account security settings for "
                    f"{disconnected.display_email} and remove YANTRA's app access."
                ),
            )
        result = self._provider_revoker.revoke(disconnected)
        logger.info(
            "account disconnected id=%s provider_revoked=%s",
            disconnected.account_id,
            result.revoked,
        )
        return result


def _utc_now() -> datetime:
    return datetime.now(UTC)
