"""Native OAuth connection flows for account bindings (dream_build.md §17.1–17.4).

Implements public-client authorization-code + PKCE (S256) with a loopback
redirect bound to 127.0.0.1, single-use state/pending validation, ID-token
claim validation with an injected signature verifier, and Microsoft
device-code polling. Google device flow is refused (optional broker instead).
Tokens and verifiers are held as ``SecretStr`` and never logged or echoed.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import secrets
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol, cast
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, SecretStr, field_validator

from yantra.core.errors import YantraError

from .bindings import (
    AccountBinding,
    AccountNotFoundError,
    AccountRegistry,
    AccountStatus,
    canonical_account_key,
)
from .policy import ProviderDataPolicy
from .vault import StoredToken, TokenVault

logger = logging.getLogger(__name__)

GOOGLE_AUTHORIZATION_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
GOOGLE_ISSUER = "https://accounts.google.com"
MICROSOFT_AUTHORIZATION_ENDPOINT = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
MICROSOFT_TOKEN_ENDPOINT = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
MICROSOFT_DEVICE_AUTHORIZATION_ENDPOINT = (
    "https://login.microsoftonline.com/common/oauth2/v2.0/devicecode"
)

_PENDING_TTL = timedelta(minutes=10)
_MAX_DEVICE_POLL_SECONDS = 900.0
_STATIC_CALLBACK_PAGE = (
    "<!doctype html><html><head><meta charset='utf-8'><title>YANTRA</title></head>"
    "<body><p>Authorization complete. You can close this window.</p></body></html>"
)


class OAuthError(YantraError):
    """Base error for native OAuth connection failures."""

    code = "oauth_error"


class OAuthStateError(OAuthError):
    """Callback state was missing or did not match the pending authorization."""

    code = "oauth_state_invalid"


class OAuthRedirectError(OAuthError):
    """Callback redirect or path did not exactly match the pending authorization."""

    code = "oauth_redirect_mismatch"


class OAuthPendingExpiredError(OAuthError):
    """Pending authorization expired before completion."""

    code = "oauth_pending_expired"


class OAuthPendingConsumedError(OAuthError):
    """Pending authorization was already consumed (single-use)."""

    code = "oauth_pending_consumed"


class OAuthOwnerMismatchError(OAuthError):
    """Completion was attempted by a different owner than initiated the pairing."""

    code = "oauth_owner_mismatch"


class OAuthTokenExchangeError(OAuthError):
    """Provider token endpoint exchange failed."""

    code = "oauth_token_exchange_failed"


class ConsentDeniedError(OAuthError):
    """User denied consent at the provider."""

    code = "oauth_consent_denied"


class AdminApprovalRequiredError(OAuthError):
    """Provider requires administrator consent or interactive approval."""

    code = "oauth_admin_approval_required"


class OAuthIdTokenError(OAuthError):
    """Identity token was malformed or one of its claims failed validation."""

    code = "oauth_id_token_invalid"


class OAuthAccountConflictError(OAuthError):
    """The resolved provider identity is already bound to an account."""

    code = "oauth_account_conflict"


class HeadlessUnavailableError(OAuthError):
    """No approved headless flow is available for this provider/config."""

    code = "oauth_headless_unavailable"


class DeviceFlowDeclinedError(OAuthError):
    """User or administrator declined the device-code authorization."""

    code = "oauth_device_flow_declined"


class DeviceFlowExpiredError(OAuthError):
    """Device-code authorization expired or polling exceeded its bound."""

    code = "oauth_device_flow_expired"


class OAuthCallbackTimeoutError(OAuthError):
    """Loopback callback did not arrive before its timeout."""

    code = "oauth_callback_timeout"


def _validate_https_url(value: str, label: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise ValueError(f"{label} must be an HTTPS endpoint without credentials")
    return value


class ProviderOAuthConfig(BaseModel):
    """Public-client OAuth configuration; no client secret is permitted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: Literal["google", "microsoft"]
    client_id: str = Field(min_length=1)
    authorization_endpoint: str
    token_endpoint: str
    issuer: str
    redirect_mode: Literal["loopback"] = "loopback"
    scopes: tuple[str, ...] = ()
    device_authorization_endpoint: str | None = None

    @field_validator("authorization_endpoint")
    @classmethod
    def _check_authorization_endpoint(cls, value: str) -> str:
        return _validate_https_url(value, "authorization_endpoint")

    @field_validator("token_endpoint")
    @classmethod
    def _check_token_endpoint(cls, value: str) -> str:
        return _validate_https_url(value, "token_endpoint")

    @field_validator("issuer")
    @classmethod
    def _check_issuer(cls, value: str) -> str:
        return _validate_https_url(value, "issuer")

    @field_validator("device_authorization_endpoint")
    @classmethod
    def _check_device_endpoint(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_https_url(value, "device_authorization_endpoint")


class PendingAuthorization(BaseModel):
    """Single-use authorization-code + PKCE pending state."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: str = Field(min_length=1)
    code_verifier: SecretStr
    code_challenge: str = Field(min_length=1)
    nonce: str = Field(min_length=1)
    redirect_uri: str = Field(min_length=1)
    expires_at: datetime
    owner_id: str = Field(min_length=1)
    authorization_url: str = Field(min_length=1)

    _consumed: bool = PrivateAttr(default=False)

    def consume(self) -> bool:
        """Mark consumed; return False when the pending authorization was reused."""
        if self._consumed:
            return False
        object.__setattr__(self, "_consumed", True)
        return True


class IdTokenVerifier(Protocol):
    """Signature verification port; production must verify JWKS signatures."""

    def verify_signature(
        self,
        *,
        token: SecretStr,
        header: Mapping[str, Any],
        claims: Mapping[str, Any],
    ) -> None: ...


class DeviceAuthorization(BaseModel):
    """Microsoft device-code pending authorization."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    device_code: SecretStr
    user_code: str = Field(min_length=1)
    verification_uri: str = Field(min_length=1)
    expires_at: datetime
    interval: int = Field(ge=1)
    owner_id: str = Field(min_length=1)
    provider: Literal["google", "microsoft"]


class DeviceFlowResult(BaseModel):
    """Successful device-code token response; all tokens are SecretStr."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    access_token: SecretStr
    refresh_token: SecretStr | None = None
    id_token: SecretStr | None = None
    token_type: str = "Bearer"
    scope: str | None = None
    expires_at: datetime | None = None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _validate_loopback_redirect(redirect_uri: str) -> str:
    parsed = urlsplit(redirect_uri)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.port is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise ValueError("loopback redirect_uri must be http://127.0.0.1:<port>/<path>")
    return redirect_uri


def start_authorization(
    owner_id: str,
    provider_config: ProviderOAuthConfig,
    requested_scopes: Sequence[str],
    *,
    redirect_uri: str = "http://127.0.0.1:0/callback",
    now: datetime | None = None,
    policy: ProviderDataPolicy | None = None,
) -> PendingAuthorization:
    """Create single-use state, PKCE S256 verifier and the authorization URL."""
    if not owner_id:
        raise OAuthError("owner_id is required")
    scopes_source: Sequence[str] = requested_scopes if requested_scopes else provider_config.scopes
    scopes = (policy if policy is not None else ProviderDataPolicy()).validate_requested_scopes(
        provider_config.provider, scopes_source
    )
    _validate_loopback_redirect(redirect_uri)
    started = _aware(now) if now is not None else _utc_now()
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = _base64url(hashlib.sha256(verifier.encode("ascii")).digest())
    nonce = secrets.token_urlsafe(32)
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": provider_config.client_id,
        "redirect_uri": redirect_uri,
        "scope": " ".join(scopes),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "nonce": nonce,
    }
    if provider_config.provider == "google":
        params["access_type"] = "offline"
        params["prompt"] = "consent"
    authorization_url = f"{provider_config.authorization_endpoint}?{urlencode(params)}"
    return PendingAuthorization(
        state=state,
        code_verifier=SecretStr(verifier),
        code_challenge=challenge,
        nonce=nonce,
        redirect_uri=redirect_uri,
        expires_at=started + _PENDING_TTL,
        owner_id=owner_id,
        authorization_url=authorization_url,
    )


def _decode_jwt_segment(segment: str, label: str) -> dict[str, Any]:
    try:
        padded = segment + "=" * (-len(segment) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        decoded: Any = json.loads(raw.decode("utf-8"))
    except (ValueError, binascii.Error, UnicodeError) as exc:
        raise OAuthIdTokenError(f"identity token {label} is malformed") from exc
    if not isinstance(decoded, dict):
        raise OAuthIdTokenError(f"identity token {label} is not a JSON object")
    return cast(dict[str, Any], decoded)


def _validate_id_token(
    raw_token: str,
    *,
    pending: PendingAuthorization,
    provider_config: ProviderOAuthConfig,
    verifier: IdTokenVerifier,
    now: datetime,
) -> dict[str, Any]:
    parts = raw_token.split(".")
    if len(parts) != 3:
        raise OAuthIdTokenError("identity token is malformed")
    header = _decode_jwt_segment(parts[0], "header")
    claims = _decode_jwt_segment(parts[1], "payload")
    algorithm = header.get("alg")
    if not isinstance(algorithm, str) or not algorithm or algorithm.lower() == "none":
        raise OAuthIdTokenError("identity token algorithm is not acceptable")
    try:
        verifier.verify_signature(token=SecretStr(raw_token), header=header, claims=claims)
    except OAuthIdTokenError:
        raise
    except Exception as exc:
        raise OAuthIdTokenError("identity token signature verification failed") from exc

    issuer = claims.get("iss")
    if not isinstance(issuer, str) or issuer != provider_config.issuer:
        raise OAuthIdTokenError("identity token issuer mismatch")
    audience = claims.get("aud")
    if isinstance(audience, str):
        audience_ok = audience == provider_config.client_id
    elif isinstance(audience, list):
        audience_items = cast(list[Any], audience)
        audience_ok = any(
            isinstance(item, str) and item == provider_config.client_id for item in audience_items
        )
    else:
        audience_ok = False
    if not audience_ok:
        raise OAuthIdTokenError("identity token audience mismatch")
    nonce = claims.get("nonce")
    if not isinstance(nonce, str) or not hmac.compare_digest(
        nonce.encode("utf-8"), pending.nonce.encode("utf-8")
    ):
        raise OAuthIdTokenError("identity token nonce mismatch")
    expires = claims.get("exp")
    if isinstance(expires, bool) or not isinstance(expires, (int, float)):
        raise OAuthIdTokenError("identity token expiration is missing")
    if float(expires) <= now.timestamp():
        raise OAuthIdTokenError("identity token is expired")
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject:
        raise OAuthIdTokenError("identity token subject is missing")
    return claims


def _extract_token(payload: Mapping[str, Any], name: str) -> SecretStr | None:
    value = payload.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise OAuthTokenExchangeError(f"provider token response field {name} is invalid")
    return SecretStr(value)


def _display_email(claims: Mapping[str, Any], subject: str, provider: str) -> str:
    for key in ("email", "preferred_username", "upn"):
        value = claims.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return f"{subject}@{provider}"


def _account_id_for_key(account_key: str) -> str:
    return f"acct-{account_key[:32]}"


def _credential_ref(account_id: str) -> str:
    return f"keyring://yantra-accounts/{account_id}"


async def complete_authorization(
    pending: PendingAuthorization,
    callback_params: Mapping[str, str],
    *,
    http: httpx.AsyncClient,
    now: datetime,
    owner_id: str,
    registry: AccountRegistry,
    vault: TokenVault,
    provider_config: ProviderOAuthConfig,
    id_token_verifier: IdTokenVerifier,
    callback_redirect_uri: str | None = None,
    alias: str | None = None,
    local_tool_grants: Sequence[str] = (),
) -> AccountBinding:
    """Validate a callback, exchange the code and bind the verified identity."""
    if not pending.consume():
        raise OAuthPendingConsumedError("pending authorization was already used")
    current = _aware(now)
    if owner_id != pending.owner_id:
        raise OAuthOwnerMismatchError("authorization belongs to a different owner")
    if current >= _aware(pending.expires_at):
        raise OAuthPendingExpiredError("pending authorization has expired")
    if callback_redirect_uri is not None and callback_redirect_uri != pending.redirect_uri:
        raise OAuthRedirectError("callback redirect did not match the pending redirect_uri")

    provider_error = callback_params.get("error")
    if provider_error is not None:
        if provider_error == "access_denied":
            raise ConsentDeniedError("provider authorization was denied")
        if provider_error in {
            "admin_consent_required",
            "interaction_required",
            "consent_required",
            "login_required",
        }:
            raise AdminApprovalRequiredError(
                "provider requires account or administrator approval before connecting"
            )
        raise OAuthError("provider authorization failed with an actionable error")

    state = callback_params.get("state")
    if not isinstance(state, str) or not hmac.compare_digest(
        state.encode("utf-8"), pending.state.encode("utf-8")
    ):
        raise OAuthStateError("callback state did not match the pending authorization")
    code = callback_params.get("code")
    if not isinstance(code, str) or not code:
        raise OAuthError("callback is missing the authorization code")

    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": pending.redirect_uri,
        "client_id": provider_config.client_id,
        "code_verifier": pending.code_verifier.get_secret_value(),
    }
    try:
        response = await http.post(
            provider_config.token_endpoint,
            data=form,
            headers={"Accept": "application/json"},
        )
    except httpx.HTTPError as exc:
        raise OAuthTokenExchangeError("provider token exchange request failed") from exc
    payload = _parse_json_object(response, "token exchange")
    if response.status_code != 200:
        raise OAuthTokenExchangeError(
            f"provider token exchange failed with status {response.status_code}"
        )
    if "error" in payload:
        error_code = payload.get("error")
        if error_code == "invalid_grant":
            raise ConsentDeniedError("provider rejected the authorization code")
        raise OAuthTokenExchangeError("provider token exchange returned an error")

    access_token = _extract_token(payload, "access_token")
    if access_token is None:
        raise OAuthTokenExchangeError("provider token response is missing access_token")
    refresh_token = _extract_token(payload, "refresh_token")
    if refresh_token is None:
        raise OAuthTokenExchangeError(
            "provider did not return a refresh token; reauthorization is required"
        )
    id_token = _extract_token(payload, "id_token")
    if id_token is None:
        raise OAuthIdTokenError("provider token response is missing id_token")

    claims = _validate_id_token(
        id_token.get_secret_value(),
        pending=pending,
        provider_config=provider_config,
        verifier=id_token_verifier,
        now=current,
    )
    subject = claims["sub"]
    assert isinstance(subject, str)
    tenant_hint: str | None = None
    if provider_config.provider == "microsoft":
        tenant = claims.get("tid")
        if not isinstance(tenant, str) or not tenant:
            raise OAuthIdTokenError("Microsoft identity token is missing tenant id")
        tenant_hint = tenant
    issuer = claims["iss"]
    assert isinstance(issuer, str)
    account_key = canonical_account_key(
        provider=provider_config.provider,
        issuer=issuer,
        subject=subject,
        tenant_hint=tenant_hint,
    )
    account_id = _account_id_for_key(account_key)
    credential_ref = _credential_ref(account_id)

    existing = registry.list_for_owner(owner_id)
    if any(binding.account_key == account_key for binding in existing):
        raise OAuthAccountConflictError("account identity is already connected")
    try:
        bound = registry.get(account_id)
    except AccountNotFoundError:
        bound = None
    if bound is not None:
        raise OAuthAccountConflictError("account identity is already bound to another owner")

    response_scope = payload.get("scope")
    granted_scopes = (
        tuple(part for part in response_scope.split() if part)
        if isinstance(response_scope, str) and response_scope.strip()
        else provider_config.scopes
    )
    token_type = payload.get("token_type")
    stored = StoredToken(
        refresh_token=refresh_token,
        scope=" ".join(granted_scopes) if granted_scopes else None,
        token_type=token_type if isinstance(token_type, str) and token_type else "Bearer",
    )
    display_email = _display_email(claims, subject, provider_config.provider)
    binding = AccountBinding(
        account_id=account_id,
        owner_id=owner_id,
        provider=provider_config.provider,
        issuer=issuer,
        subject=subject,
        tenant_hint=tenant_hint,
        display_email=display_email,
        alias=alias if alias else display_email,
        granted_scopes=granted_scopes,
        local_tool_grants=tuple(local_tool_grants),
        credential_ref=credential_ref,
        status=AccountStatus.CONNECTING,
    )
    vault.store(credential_ref, stored)
    try:
        connected = registry.connect(binding)
    except Exception:
        vault.delete(credential_ref)
        raise
    logger.info(
        "oauth account bound id=%s provider=%s",
        connected.account_id,
        connected.provider,
    )
    return connected


def _parse_json_object(response: httpx.Response, operation: str) -> dict[str, Any]:
    try:
        payload: Any = response.json()
    except ValueError as exc:
        raise OAuthTokenExchangeError(f"provider {operation} response was not JSON") from exc
    if not isinstance(payload, dict):
        raise OAuthTokenExchangeError(f"provider {operation} response was not an object")
    return cast(dict[str, Any], payload)


class LoopbackCallbackServer:
    """Single-request loopback callback listener bound to 127.0.0.1 only."""

    def __init__(self, *, path: str = "/callback", timeout_seconds: float = 300.0) -> None:
        if not path.startswith("/"):
            raise ValueError("callback path must start with '/'")
        self._path = path
        self._timeout_seconds = timeout_seconds
        self._server: asyncio.Server | None = None
        self._future: asyncio.Future[dict[str, str]] | None = None
        self._port: int | None = None
        self._first_request_seen = False

    @property
    def host(self) -> str:
        return "127.0.0.1"

    @property
    def port(self) -> int:
        if self._port is None:
            raise OAuthError("loopback server has not been started")
        return self._port

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.port}{self._path}"

    async def start(self) -> str:
        if self._server is not None:
            raise OAuthError("loopback server is already running")
        self._future = asyncio.get_running_loop().create_future()
        self._server = await asyncio.start_server(self._handle_connection, host="127.0.0.1", port=0)
        sockets = self._server.sockets
        if not sockets:
            await self.close()
            raise OAuthError("loopback server did not bind a socket")
        self._port = int(sockets[0].getsockname()[1])
        return self.redirect_uri

    async def wait_for_callback(self, *, timeout_seconds: float | None = None) -> dict[str, str]:
        if self._future is None:
            raise OAuthError("loopback server has not been started")
        limit = timeout_seconds if timeout_seconds is not None else self._timeout_seconds
        try:
            params = await asyncio.wait_for(self._future, timeout=limit)
        except TimeoutError as exc:
            raise OAuthCallbackTimeoutError("loopback callback timed out") from exc
        finally:
            await self.close()
        return params

    async def close(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            try:
                await server.wait_closed()
            except Exception:  # pragma: no cover - best effort shutdown
                pass

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            if self._first_request_seen:
                await self._respond(writer, 409, "Conflict", "Already handled")
                return
            self._first_request_seen = True
            try:
                raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
            except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                await self._respond(writer, 400, "Bad Request", "Bad request")
                self._fail_future(OAuthError("malformed loopback callback request"))
                return
            request_line = raw.split(b"\r\n", 1)[0].decode("latin-1")
            pieces = request_line.split(" ")
            if len(pieces) != 3 or pieces[0] != "GET":
                await self._respond(writer, 405, "Method Not Allowed", "Method not allowed")
                self._fail_future(OAuthError("loopback callback must be a GET request"))
                return
            target = pieces[1]
            parsed = urlsplit(target)
            if parsed.path != self._path:
                await self._respond(writer, 400, "Bad Request", "Invalid callback path")
                self._fail_future(OAuthRedirectError("callback path did not match"))
                return
            query = parse_qs(parsed.query, keep_blank_values=True)
            if any(len(values) != 1 for values in query.values()):
                await self._respond(writer, 400, "Bad Request", "Duplicate parameters")
                self._fail_future(OAuthError("duplicate callback parameter"))
                return
            params = {key: values[0] for key, values in query.items()}
            await self._respond(writer, 200, "OK", _STATIC_CALLBACK_PAGE, html=True)
            future = self._future
            if future is not None and not future.done():
                future.set_result(params)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # pragma: no cover - best effort
                pass

    def _fail_future(self, error: Exception) -> None:
        future = self._future
        if future is not None and not future.done():
            future.set_exception(error)

    async def _respond(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        body: str,
        *,
        html: bool = False,
    ) -> None:
        body_bytes = body.encode("utf-8")
        content_type = "text/html; charset=utf-8" if html else "text/plain; charset=utf-8"
        header = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body_bytes)}\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(header + body_bytes)
        await writer.drain()


async def start_device_flow(
    owner_id: str,
    provider_config: ProviderOAuthConfig,
    requested_scopes: Sequence[str],
    *,
    http: httpx.AsyncClient,
    now: datetime | None = None,
    policy: ProviderDataPolicy | None = None,
) -> DeviceAuthorization:
    """Start Microsoft device-code authorization; Google headless is refused."""
    if provider_config.provider != "microsoft":
        raise HeadlessUnavailableError(
            "Google has no general-purpose device-code flow; use the optional OAuth broker "
            "or a loopback browser connection instead."
        )
    if provider_config.device_authorization_endpoint is None:
        raise HeadlessUnavailableError(
            "This Microsoft registration has no device authorization endpoint; use the "
            "authorization-code flow or configure an eligible public-client registration."
        )
    scopes_source: Sequence[str] = requested_scopes if requested_scopes else provider_config.scopes
    scopes = (policy if policy is not None else ProviderDataPolicy()).validate_requested_scopes(
        provider_config.provider, scopes_source
    )
    started = _aware(now) if now is not None else _utc_now()
    try:
        response = await http.post(
            provider_config.device_authorization_endpoint,
            data={"client_id": provider_config.client_id, "scope": " ".join(scopes)},
            headers={"Accept": "application/json"},
        )
    except httpx.HTTPError as exc:
        raise OAuthTokenExchangeError("device authorization request failed") from exc
    payload = _parse_json_object(response, "device authorization")
    if response.status_code != 200:
        raise OAuthTokenExchangeError(
            f"device authorization failed with status {response.status_code}"
        )
    device_code = payload.get("device_code")
    user_code = payload.get("user_code")
    verification_uri = payload.get("verification_uri")
    expires_in = payload.get("expires_in")
    interval = payload.get("interval", 5)
    if (
        not isinstance(device_code, str)
        or not device_code
        or not isinstance(user_code, str)
        or not user_code
        or not isinstance(verification_uri, str)
        or not verification_uri
        or isinstance(expires_in, bool)
        or not isinstance(expires_in, (int, float))
        or expires_in <= 0
        or isinstance(interval, bool)
        or not isinstance(interval, int)
        or interval < 1
    ):
        raise OAuthTokenExchangeError("device authorization response was malformed")
    bounded_seconds = min(float(expires_in), _MAX_DEVICE_POLL_SECONDS)
    return DeviceAuthorization(
        device_code=SecretStr(device_code),
        user_code=user_code,
        verification_uri=verification_uri,
        expires_at=started + timedelta(seconds=bounded_seconds),
        interval=interval,
        owner_id=owner_id,
        provider=provider_config.provider,
    )


async def poll_device_flow(
    authorization: DeviceAuthorization,
    provider_config: ProviderOAuthConfig,
    *,
    http: httpx.AsyncClient,
    now: Callable[[], datetime] | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    max_wait_seconds: float = _MAX_DEVICE_POLL_SECONDS,
) -> DeviceFlowResult:
    """Poll the Microsoft token endpoint until success, error or bounded expiry."""
    if provider_config.provider != "microsoft":
        raise HeadlessUnavailableError("device-code flow is only available for Microsoft")
    clock = now if now is not None else _utc_now
    sleeper = sleep if sleep is not None else asyncio.sleep
    deadline = min(
        _aware(authorization.expires_at),
        _aware(clock()) + timedelta(seconds=max_wait_seconds),
    )
    interval = authorization.interval
    slow_down_interval_max = 60
    while True:
        current = _aware(clock())
        if current >= deadline:
            raise DeviceFlowExpiredError("device authorization expired; restart the connection")
        try:
            response = await http.post(
                provider_config.token_endpoint,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "client_id": provider_config.client_id,
                    "device_code": authorization.device_code.get_secret_value(),
                },
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise OAuthTokenExchangeError("device token request failed") from exc
        payload = _parse_json_object(response, "device token")
        if response.status_code == 200 and "error" not in payload:
            access_token = _extract_token(payload, "access_token")
            if access_token is None:
                raise OAuthTokenExchangeError("device token response is missing access_token")
            refresh_token = _extract_token(payload, "refresh_token")
            id_token = _extract_token(payload, "id_token")
            token_type = payload.get("token_type")
            scope = payload.get("scope")
            expires_in = payload.get("expires_in")
            expires_at: datetime | None = None
            if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool):
                expires_at = current + timedelta(seconds=float(expires_in))
            return DeviceFlowResult(
                access_token=access_token,
                refresh_token=refresh_token,
                id_token=id_token,
                token_type=token_type if isinstance(token_type, str) and token_type else "Bearer",
                scope=scope if isinstance(scope, str) else None,
                expires_at=expires_at,
            )
        error = payload.get("error")
        if error == "authorization_pending":
            await sleeper(float(interval))
            continue
        if error == "slow_down":
            interval = min(interval + 5, slow_down_interval_max)
            await sleeper(float(interval))
            continue
        if error == "expired_token":
            raise DeviceFlowExpiredError("provider device code expired; restart the connection")
        if error in {"authorization_declined", "access_denied"}:
            raise DeviceFlowDeclinedError("device authorization was declined")
        if error is not None:
            raise OAuthTokenExchangeError("provider device token endpoint returned an error")
        raise OAuthTokenExchangeError(
            f"device token request failed with status {response.status_code}"
        )
