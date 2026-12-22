"""Per-binding single-flight token refresh with atomic rotation and revocation.

Implements dream_build.md §17.5 and §17.7.1: refresh runs under a per-binding
lock, rotated refresh tokens are written to the vault before use, expiry is
respected with clock skew, access tokens exist only in memory, and token
values never appear in logs or error messages.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, SecretStr

from yantra.core.errors import YantraError

from .bindings import AccountError, AccountRegistry, AccountStatus
from .vault import StoredToken, TokenVault, TokenVaultError

logger = logging.getLogger(__name__)


class TokenRefreshError(YantraError):
    """Token refresh failed without exposing token material."""

    code = "token_refresh_error"


class InvalidGrantError(TokenRefreshError):
    """Provider rejected the grant; reauthorization is required."""

    code = "invalid_grant"

    def __init__(
        self,
        message: str = "provider rejected the authorization grant",
        *,
        reason: Literal["invalid_grant", "revoked"] = "invalid_grant",
    ) -> None:
        self.reason = reason
        super().__init__(message)


class TokenRefreshResult(BaseModel):
    """Successful provider refresh response; tokens are SecretStr only."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    access_token: SecretStr
    refresh_token: SecretStr | None = None
    expires_at: datetime
    scope: str | None = None


class ProviderTokenEndpoint(Protocol):
    """Injected OAuth token endpoint adapter."""

    async def refresh(
        self,
        binding_account_id: str,
        credential_ref: str,
        refresh_token: SecretStr,
    ) -> TokenRefreshResult: ...


@dataclass(frozen=True, slots=True)
class AccessToken:
    token: SecretStr
    expires_at: datetime


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class TokenRefresher:
    """Single-flight token refresher keyed per account binding."""

    def __init__(
        self,
        registry: AccountRegistry,
        vault: TokenVault,
        endpoint: ProviderTokenEndpoint,
        *,
        clock: Callable[[], datetime] | None = None,
        skew_seconds: int = 60,
        pending_action_cancellers: Sequence[Callable[[str], None]] = (),
    ) -> None:
        self._registry = registry
        self._vault = vault
        self._endpoint = endpoint
        self._clock = clock if clock is not None else _utc_now
        self._skew = timedelta(seconds=skew_seconds)
        self._locks: dict[str, asyncio.Lock] = {}
        self._inflight: dict[str, asyncio.Task[SecretStr]] = {}
        self._cache: dict[str, AccessToken] = {}
        self._cancellers: list[Callable[[str], None]] = list(pending_action_cancellers)

    def cached_access(self, account_id: str) -> SecretStr | None:
        cached = self._cache.get(account_id)
        return cached.token if cached is not None else None

    def register_pending_action_canceller(self, callback: Callable[[str], None]) -> None:
        self._cancellers.append(callback)

    def _cached_if_usable(self, account_id: str) -> SecretStr | None:
        """Return a fresh cached token only while the binding is still connected.

        A disconnect, revocation or consent change recorded on the registry
        drops the cached access token immediately, even if it has not expired.
        """
        cached = self._cache.get(account_id)
        if cached is None:
            return None
        if self._registry.get(account_id).status is not AccountStatus.CONNECTED:
            self._cache.pop(account_id, None)
            return None
        return cached.token if self._is_fresh(cached) else None

    async def get_access_token(self, account_id: str) -> SecretStr:
        cached = self._cached_if_usable(account_id)
        if cached is not None:
            return cached
        return await self.refresh(account_id)

    async def refresh(self, account_id: str, *, force: bool = False) -> SecretStr:
        """Refresh one binding; concurrent callers share the in-flight attempt."""
        if not force:
            cached = self._cached_if_usable(account_id)
            if cached is not None:
                return cached
        existing = self._inflight.get(account_id)
        if existing is not None and not existing.done():
            return await existing
        task = asyncio.create_task(self._refresh_locked(account_id, force=force))
        self._inflight[account_id] = task
        try:
            return await task
        finally:
            if self._inflight.get(account_id) is task:
                del self._inflight[account_id]

    async def _refresh_locked(self, account_id: str, *, force: bool) -> SecretStr:
        lock = self._locks.setdefault(account_id, asyncio.Lock())
        async with lock:
            if not force:
                cached = self._cached_if_usable(account_id)
                if cached is not None:
                    return cached
            return await self._do_refresh(account_id)

    async def _do_refresh(self, account_id: str) -> SecretStr:
        binding = self._registry.get(account_id)
        refreshable = (AccountStatus.CONNECTED, AccountStatus.EXPIRED, AccountStatus.ERROR)
        if binding.status not in refreshable:
            raise AccountError("account requires reauthorization before refresh")
        stored = self._vault.load(binding.credential_ref)
        if stored is None:
            self._cache.pop(account_id, None)
            self._registry.mark_status(account_id, AccountStatus.EXPIRED)
            raise TokenRefreshError("no stored credential; reauthorization required")
        try:
            result = await self._endpoint.refresh(
                binding.account_id,
                binding.credential_ref,
                stored.refresh_token,
            )
        except InvalidGrantError as exc:
            status = (
                AccountStatus.REVOKED if exc.reason == "revoked" else AccountStatus.CONSENT_REQUIRED
            )
            self._cache.pop(account_id, None)
            self._registry.mark_status(account_id, status)
            logger.warning("account refresh rejected id=%s status=%s", account_id, status.value)
            raise
        except YantraError:
            self._cache.pop(account_id, None)
            self._registry.mark_status(account_id, AccountStatus.ERROR)
            logger.warning("account refresh failed id=%s", account_id)
            raise
        except Exception as exc:
            self._cache.pop(account_id, None)
            self._registry.mark_status(account_id, AccountStatus.ERROR)
            logger.warning("account refresh failed id=%s error=%s", account_id, type(exc).__name__)
            raise TokenRefreshError("provider token refresh failed") from exc

        rotated = StoredToken(
            refresh_token=result.refresh_token
            if result.refresh_token is not None
            else stored.refresh_token,
            scope=result.scope if result.scope is not None else stored.scope,
            token_type=stored.token_type,
        )
        try:
            self._vault.store(binding.credential_ref, rotated)
        except TokenVaultError:
            self._cache.pop(account_id, None)
            self._registry.mark_status(account_id, AccountStatus.ERROR)
            logger.warning("account refresh vault rotation failed id=%s", account_id)
            raise
        expires_at = _aware(result.expires_at)
        self._cache[account_id] = AccessToken(token=result.access_token, expires_at=expires_at)
        self._registry.mark_status(
            account_id,
            AccountStatus.CONNECTED,
            last_verified_at=self._clock(),
        )
        logger.debug("account refreshed id=%s", account_id)
        return result.access_token

    def handle_revocation(self, account_id: str) -> None:
        """Drop cached access and cancel pending actions for a revoked binding."""
        self._cache.pop(account_id, None)
        existing = self._registry.get(account_id)
        if existing.status is not AccountStatus.DISCONNECTED:
            self._registry.mark_status(account_id, AccountStatus.REVOKED)
        for callback in self._cancellers:
            callback(account_id)
        logger.info("account revocation handled id=%s", account_id)

    def _is_fresh(self, cached: AccessToken) -> bool:
        return _aware(cached.expires_at) - self._skew > _aware(self._clock())
