"""Token vault abstraction for account bindings (keyring-backed by default).

Raw token material is carried only as ``pydantic.SecretStr`` and is never
placed on an ``AccountBinding``. The default implementation stores a small
JSON record in the OS keyring through ``CredentialManager``; tests may supply
an in-memory vault implementing the same ``TokenVault`` protocol.
"""

from __future__ import annotations

import json
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError

from yantra.core.errors import CredentialError, CredentialUnavailableError, YantraError
from yantra.security.credentials import CredentialManager


class TokenVaultError(YantraError):
    """Token vault storage operation failed without exposing token material."""

    code = "token_vault_error"


class StoredToken(BaseModel):
    """Persisted refresh-token record; access tokens are memory-cache only."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    refresh_token: SecretStr
    scope: str | None = None
    token_type: str = "Bearer"


@runtime_checkable
class TokenVault(Protocol):
    """Storage port for per-binding token records keyed by credential reference."""

    def load(self, reference: str) -> StoredToken | None: ...

    def store(self, reference: str, token: StoredToken) -> None: ...

    def delete(self, reference: str) -> None: ...


class KeyringTokenVault:
    """Default ``TokenVault`` backed by OS keyring via ``CredentialManager``."""

    def __init__(self, manager: CredentialManager | None = None) -> None:
        self._manager = manager if manager is not None else CredentialManager()

    def load(self, reference: str) -> StoredToken | None:
        try:
            secret = self._manager.resolve(reference)
        except CredentialUnavailableError:
            return None
        except CredentialError as exc:
            raise TokenVaultError("token vault lookup failed") from exc
        try:
            payload = json.loads(secret.get_secret_value())
            return StoredToken.model_validate(payload)
        except (ValueError, ValidationError) as exc:
            raise TokenVaultError("stored token record is malformed") from exc

    def store(self, reference: str, token: StoredToken) -> None:
        payload = json.dumps(
            {
                "refresh_token": token.refresh_token.get_secret_value(),
                "scope": token.scope,
                "token_type": token.token_type,
            }
        )
        try:
            self._manager.store(reference, SecretStr(payload))
        except CredentialError as exc:
            raise TokenVaultError("token vault write failed") from exc

    def delete(self, reference: str) -> None:
        try:
            self._manager.delete(reference)
        except CredentialError as exc:
            raise TokenVaultError("token vault deletion failed") from exc
