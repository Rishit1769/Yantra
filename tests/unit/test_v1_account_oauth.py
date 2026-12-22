"""Red-first tests for native OAuth connection flows (dream_build.md §17.1–17.4)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from yantra.integrations.accounts import (
    GOOGLE_AUTHORIZATION_ENDPOINT,
    GOOGLE_ISSUER,
    GOOGLE_TOKEN_ENDPOINT,
    MICROSOFT_DEVICE_AUTHORIZATION_ENDPOINT,
    MICROSOFT_TOKEN_ENDPOINT,
    AccountRegistry,
    AccountStatus,
    AdminApprovalRequiredError,
    ConsentDeniedError,
    DeviceFlowDeclinedError,
    DeviceFlowExpiredError,
    HeadlessUnavailableError,
    LoopbackCallbackServer,
    OAuthAccountConflictError,
    OAuthCallbackTimeoutError,
    OAuthIdTokenError,
    OAuthOwnerMismatchError,
    OAuthPendingConsumedError,
    OAuthPendingExpiredError,
    OAuthRedirectError,
    OAuthStateError,
    PendingAuthorization,
    ProviderOAuthConfig,
    ScopePolicyError,
    StoredToken,
    complete_authorization,
    poll_device_flow,
    start_authorization,
    start_device_flow,
)

T0 = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
CLIENT_ID = "client-123.apps.googleusercontent.com"
REDIRECT_URI = "http://127.0.0.1:43210/callback"
SCOPES = ("https://www.googleapis.com/auth/gmail.readonly",)
ACCESS_SECRET = "ya29.SECRET_OAUTH_ACCESS_TOKEN_11111"
REFRESH_SECRET = "1//SECRET_OAUTH_REFRESH_TOKEN_22222"
ID_TOKEN_SECRET_SUFFIX = "SECRET_ID_TOKEN_SIGNATURE_33333"
AUTH_CODE = "SECRET_AUTH_CODE_44444"


class FakeVault:
    def __init__(self) -> None:
        self.records: dict[str, StoredToken] = {}
        self.writes = 0
        self.deleted: list[str] = []

    def load(self, reference: str) -> StoredToken | None:
        return self.records.get(reference)

    def store(self, reference: str, token: StoredToken) -> None:
        self.writes += 1
        self.records[reference] = token

    def delete(self, reference: str) -> None:
        self.deleted.append(reference)
        self.records.pop(reference, None)


class FakeVerifier:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = False

    def verify_signature(
        self,
        *,
        token: SecretStr,
        header: Mapping[str, Any],
        claims: Mapping[str, Any],
    ) -> None:
        self.calls.append({"header": dict(header), "claims": dict(claims)})
        assert token.get_secret_value()
        if self.fail:
            raise ValueError("bad signature")


def _b64(data: dict[str, Any]) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def make_id_token(claims: Mapping[str, Any], *, header: Mapping[str, Any] | None = None) -> str:
    head = header if header is not None else {"alg": "RS256", "typ": "JWT"}
    return f"{_b64(dict(head))}.{_b64(dict(claims))}.{ID_TOKEN_SECRET_SUFFIX}"


def google_config() -> ProviderOAuthConfig:
    return ProviderOAuthConfig(
        provider="google",
        client_id=CLIENT_ID,
        authorization_endpoint=GOOGLE_AUTHORIZATION_ENDPOINT,
        token_endpoint=GOOGLE_TOKEN_ENDPOINT,
        issuer=GOOGLE_ISSUER,
        scopes=SCOPES,
    )


def microsoft_config(*, with_device: bool = True) -> ProviderOAuthConfig:
    return ProviderOAuthConfig(
        provider="microsoft",
        client_id="ms-client-id",
        authorization_endpoint="https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        token_endpoint=MICROSOFT_TOKEN_ENDPOINT,
        issuer="https://login.microsoftonline.com/common/v2.0",
        scopes=("User.Read", "Mail.Read"),
        device_authorization_endpoint=(
            MICROSOFT_DEVICE_AUTHORIZATION_ENDPOINT if with_device else None
        ),
    )


def base_claims(pending: PendingAuthorization, **overrides: Any) -> dict[str, Any]:
    claims: dict[str, Any] = {
        "iss": GOOGLE_ISSUER,
        "aud": CLIENT_ID,
        "nonce": pending.nonce,
        "exp": int((T0 + timedelta(hours=1)).timestamp()),
        "sub": "subject-123",
        "email": "user@example.com",
    }
    claims.update(overrides)
    return claims


def token_transport(
    *,
    token_claims: dict[str, Any],
    access: str = ACCESS_SECRET,
    refresh: str = REFRESH_SECRET,
    captured: list[httpx.Request] | None = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.append(request)
        return httpx.Response(
            200,
            json={
                "access_token": access,
                "refresh_token": refresh,
                "id_token": make_id_token(token_claims),
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": "https://www.googleapis.com/auth/gmail.readonly",
            },
        )

    return httpx.MockTransport(handler)


async def complete_happy(
    *,
    owner_id: str = "owner-1",
    subject: str = "subject-123",
    vault: FakeVault | None = None,
    registry: AccountRegistry | None = None,
    verifier: FakeVerifier | None = None,
) -> tuple[Any, FakeVault, AccountRegistry, FakeVerifier]:
    vault = vault if vault is not None else FakeVault()
    registry = registry if registry is not None else AccountRegistry(vault, clock=lambda: T0)
    verifier = verifier if verifier is not None else FakeVerifier()
    config = google_config()
    pending = start_authorization(owner_id, config, SCOPES, redirect_uri=REDIRECT_URI, now=T0)
    claims = base_claims(pending, sub=subject)
    async with httpx.AsyncClient(transport=token_transport(token_claims=claims)) as http:
        binding = await complete_authorization(
            pending,
            {"state": pending.state, "code": AUTH_CODE},
            http=http,
            now=T0 + timedelta(seconds=5),
            owner_id=owner_id,
            registry=registry,
            vault=vault,
            provider_config=config,
            id_token_verifier=verifier,
            callback_redirect_uri=REDIRECT_URI,
        )
    return binding, vault, registry, verifier


def test_provider_config_https_only_and_no_client_secret() -> None:
    with pytest.raises(ValidationError):
        ProviderOAuthConfig(
            provider="google",
            client_id=CLIENT_ID,
            authorization_endpoint="http://accounts.google.com/auth",
            token_endpoint=GOOGLE_TOKEN_ENDPOINT,
            issuer=GOOGLE_ISSUER,
        )
    with pytest.raises(ValidationError):
        ProviderOAuthConfig.model_validate(
            {
                **google_config().model_dump(),
                "client_secret": "not-allowed-secret",
            }
        )
    assert "client_secret" not in ProviderOAuthConfig.model_fields


def test_start_authorization_creates_pkce_state_and_safe_url() -> None:
    pending = start_authorization(
        "owner-1", google_config(), SCOPES, redirect_uri=REDIRECT_URI, now=T0
    )
    parsed = urlsplit(pending.authorization_url)
    query = parse_qs(parsed.query)
    verifier = pending.code_verifier.get_secret_value()
    assert 43 <= len(verifier) <= 128
    assert len(pending.state) >= 32
    assert pending.expires_at == T0 + timedelta(minutes=10)
    assert query["state"] == [pending.state]
    assert query["code_challenge"] == [pending.code_challenge]
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == [REDIRECT_URI]
    assert query["nonce"] == [pending.nonce]
    assert verifier not in pending.authorization_url
    assert "client_secret" not in pending.authorization_url
    expected = (
        base64.urlsafe_b64encode(__import__("hashlib").sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert pending.code_challenge == expected
    assert verifier not in repr(pending)
    assert verifier not in pending.model_dump_json()


def test_send_capable_scope_rejected_before_url() -> None:
    with pytest.raises(ScopePolicyError):
        start_authorization(
            "owner-1",
            google_config(),
            ("https://www.googleapis.com/auth/gmail.send",),
            redirect_uri=REDIRECT_URI,
            now=T0,
        )
    with pytest.raises(ScopePolicyError):
        start_authorization(
            "owner-1",
            microsoft_config(),
            ("Mail.Send",),
            redirect_uri=REDIRECT_URI,
            now=T0,
        )


async def test_happy_path_binds_account_and_stores_refresh_token() -> None:
    binding, vault, registry, verifier = await complete_happy()
    assert binding.status is AccountStatus.CONNECTED
    assert binding.owner_id == "owner-1"
    assert binding.provider == "google"
    assert binding.issuer == GOOGLE_ISSUER
    assert binding.subject == "subject-123"
    assert binding.display_email == "user@example.com"
    assert binding.credential_ref == f"keyring://yantra-accounts/{binding.account_id}"
    assert registry.get(binding.account_id) == binding
    assert len(verifier.calls) == 1
    stored = vault.records[binding.credential_ref]
    assert stored.refresh_token.get_secret_value() == REFRESH_SECRET
    assert ACCESS_SECRET not in repr(binding)
    assert REFRESH_SECRET not in repr(binding)
    dumped = binding.model_dump_json()
    assert ACCESS_SECRET not in dumped
    assert REFRESH_SECRET not in dumped


async def test_microsoft_binding_uses_tenant_id_as_tenant_hint() -> None:
    config = microsoft_config(with_device=False)
    pending = start_authorization(
        "owner-1", config, ("User.Read",), redirect_uri=REDIRECT_URI, now=T0
    )
    claims = base_claims(
        pending,
        iss=config.issuer,
        aud=config.client_id,
        tid="tenant-999",
        preferred_username="ms@example.com",
    )
    claims.pop("email", None)
    vault = FakeVault()
    registry = AccountRegistry(vault, clock=lambda: T0)
    async with httpx.AsyncClient(transport=token_transport(token_claims=claims)) as http:
        binding = await complete_authorization(
            pending,
            {"state": pending.state, "code": AUTH_CODE},
            http=http,
            now=T0 + timedelta(seconds=1),
            owner_id="owner-1",
            registry=registry,
            vault=vault,
            provider_config=config,
            id_token_verifier=FakeVerifier(),
            callback_redirect_uri=REDIRECT_URI,
        )
    assert binding.provider == "microsoft"
    assert binding.tenant_hint == "tenant-999"
    assert binding.display_email == "ms@example.com"


async def test_wrong_state_fails_without_binding_or_vault_write_and_consumes_pending() -> None:
    vault = FakeVault()
    registry = AccountRegistry(vault, clock=lambda: T0)
    config = google_config()
    pending = start_authorization("owner-1", config, SCOPES, redirect_uri=REDIRECT_URI, now=T0)
    claims = base_claims(pending)
    async with httpx.AsyncClient(transport=token_transport(token_claims=claims)) as http:
        with pytest.raises(OAuthStateError):
            await complete_authorization(
                pending,
                {"state": "wrong-state", "code": AUTH_CODE},
                http=http,
                now=T0 + timedelta(seconds=5),
                owner_id="owner-1",
                registry=registry,
                vault=vault,
                provider_config=config,
                id_token_verifier=FakeVerifier(),
                callback_redirect_uri=REDIRECT_URI,
            )
        with pytest.raises(OAuthPendingConsumedError):
            await complete_authorization(
                pending,
                {"state": pending.state, "code": AUTH_CODE},
                http=http,
                now=T0 + timedelta(seconds=5),
                owner_id="owner-1",
                registry=registry,
                vault=vault,
                provider_config=config,
                id_token_verifier=FakeVerifier(),
                callback_redirect_uri=REDIRECT_URI,
            )
    assert registry.list_for_owner("owner-1") == ()
    assert vault.writes == 0
    assert vault.records == {}


async def test_wrong_redirect_expired_pending_and_owner_mismatch_fail() -> None:
    config = google_config()
    vault = FakeVault()
    registry = AccountRegistry(vault, clock=lambda: T0)
    pending = start_authorization("owner-1", config, SCOPES, redirect_uri=REDIRECT_URI, now=T0)
    claims = base_claims(pending)

    async def attempt(
        p: PendingAuthorization,
        *,
        now: datetime,
        owner_id: str = "owner-1",
        redirect_uri: str | None = REDIRECT_URI,
    ) -> Any:
        async with httpx.AsyncClient(transport=token_transport(token_claims=claims)) as http:
            return await complete_authorization(
                p,
                {"state": p.state, "code": AUTH_CODE},
                http=http,
                now=now,
                owner_id=owner_id,
                registry=registry,
                vault=vault,
                provider_config=config,
                id_token_verifier=FakeVerifier(),
                callback_redirect_uri=redirect_uri,
            )

    with pytest.raises(OAuthRedirectError):
        await attempt(
            pending,
            now=T0 + timedelta(seconds=1),
            redirect_uri="http://127.0.0.1:9999/callback",
        )
    pending2 = start_authorization("owner-1", config, SCOPES, redirect_uri=REDIRECT_URI, now=T0)
    with pytest.raises(OAuthPendingExpiredError):
        await attempt(pending2, now=T0 + timedelta(minutes=11))
    pending3 = start_authorization("owner-1", config, SCOPES, redirect_uri=REDIRECT_URI, now=T0)
    with pytest.raises(OAuthOwnerMismatchError):
        await attempt(pending3, now=T0 + timedelta(seconds=1), owner_id="owner-2")
    assert vault.writes == 0
    assert registry.list_for_owner("owner-1") == ()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("nonce", "wrong-nonce"),
        ("aud", "another-client"),
        ("iss", "https://issuer.example.com"),
        ("sub", ""),
        ("exp", int((T0 - timedelta(minutes=1)).timestamp())),
    ],
)
async def test_invalid_id_token_claims_fail_without_binding_or_vault_write(
    field: str, value: Any
) -> None:
    config = google_config()
    vault = FakeVault()
    registry = AccountRegistry(vault, clock=lambda: T0)
    pending = start_authorization("owner-1", config, SCOPES, redirect_uri=REDIRECT_URI, now=T0)
    claims = base_claims(pending)
    claims[field] = value
    async with httpx.AsyncClient(transport=token_transport(token_claims=claims)) as http:
        with pytest.raises(OAuthIdTokenError):
            await complete_authorization(
                pending,
                {"state": pending.state, "code": AUTH_CODE},
                http=http,
                now=T0 + timedelta(seconds=5),
                owner_id="owner-1",
                registry=registry,
                vault=vault,
                provider_config=config,
                id_token_verifier=FakeVerifier(),
                callback_redirect_uri=REDIRECT_URI,
            )
    assert vault.writes == 0
    assert vault.records == {}
    assert registry.list_for_owner("owner-1") == ()


async def test_verifier_failure_and_alg_none_fail_without_binding() -> None:
    config = google_config()
    vault = FakeVault()
    registry = AccountRegistry(vault, clock=lambda: T0)
    pending = start_authorization("owner-1", config, SCOPES, redirect_uri=REDIRECT_URI, now=T0)
    claims = base_claims(pending)
    failing = FakeVerifier()
    failing.fail = True
    async with httpx.AsyncClient(transport=token_transport(token_claims=claims)) as http:
        with pytest.raises(OAuthIdTokenError):
            await complete_authorization(
                pending,
                {"state": pending.state, "code": AUTH_CODE},
                http=http,
                now=T0 + timedelta(seconds=5),
                owner_id="owner-1",
                registry=registry,
                vault=vault,
                provider_config=config,
                id_token_verifier=failing,
                callback_redirect_uri=REDIRECT_URI,
            )
    pending2 = start_authorization("owner-1", config, SCOPES, redirect_uri=REDIRECT_URI, now=T0)
    claims2 = base_claims(pending2)
    none_token = make_id_token(claims2, header={"alg": "none"})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "access_token": ACCESS_SECRET,
                "refresh_token": REFRESH_SECRET,
                "id_token": none_token,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(OAuthIdTokenError):
            await complete_authorization(
                pending2,
                {"state": pending2.state, "code": AUTH_CODE},
                http=http,
                now=T0 + timedelta(seconds=5),
                owner_id="owner-1",
                registry=registry,
                vault=vault,
                provider_config=config,
                id_token_verifier=FakeVerifier(),
                callback_redirect_uri=REDIRECT_URI,
            )
    assert vault.writes == 0


async def test_provider_error_params_fail_actionably_without_network() -> None:
    config = google_config()
    vault = FakeVault()
    registry = AccountRegistry(vault, clock=lambda: T0)
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        for error_value, expected in (
            ("access_denied", ConsentDeniedError),
            ("admin_consent_required", AdminApprovalRequiredError),
            ("interaction_required", AdminApprovalRequiredError),
        ):
            pending = start_authorization(
                "owner-1", config, SCOPES, redirect_uri=REDIRECT_URI, now=T0
            )
            with pytest.raises(expected):
                await complete_authorization(
                    pending,
                    {"state": pending.state, "error": error_value},
                    http=http,
                    now=T0 + timedelta(seconds=5),
                    owner_id="owner-1",
                    registry=registry,
                    vault=vault,
                    provider_config=config,
                    id_token_verifier=FakeVerifier(),
                    callback_redirect_uri=REDIRECT_URI,
                )
    assert called is False
    assert vault.writes == 0
    assert registry.list_for_owner("owner-1") == ()


async def test_existing_identity_under_another_owner_is_refused() -> None:
    binding, vault, registry, _verifier = await complete_happy(owner_id="owner-1")
    writes_before = vault.writes
    config = google_config()
    pending = start_authorization("owner-2", config, SCOPES, redirect_uri=REDIRECT_URI, now=T0)
    claims = base_claims(pending, sub="subject-123")
    async with httpx.AsyncClient(transport=token_transport(token_claims=claims)) as http:
        with pytest.raises(OAuthAccountConflictError):
            await complete_authorization(
                pending,
                {"state": pending.state, "code": AUTH_CODE},
                http=http,
                now=T0 + timedelta(seconds=5),
                owner_id="owner-2",
                registry=registry,
                vault=vault,
                provider_config=config,
                id_token_verifier=FakeVerifier(),
                callback_redirect_uri=REDIRECT_URI,
            )
    assert vault.writes == writes_before
    assert registry.list_for_owner("owner-2") == ()
    assert registry.get(binding.account_id).owner_id == "owner-1"


async def test_tokens_and_codes_never_appear_in_logs_errors_or_reprs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = google_config()
    vault = FakeVault()
    registry = AccountRegistry(vault, clock=lambda: T0)
    pending = start_authorization("owner-1", config, SCOPES, redirect_uri=REDIRECT_URI, now=T0)
    verifier_value = pending.code_verifier.get_secret_value()
    claims = base_claims(pending)
    id_token = make_id_token(claims)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "access_token": ACCESS_SECRET,
                "refresh_token": REFRESH_SECRET,
                "id_token": id_token,
                "token_type": "Bearer",
            },
        )

    with caplog.at_level(logging.DEBUG, logger="yantra.integrations.accounts"):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            binding = await complete_authorization(
                pending,
                {"state": pending.state, "code": AUTH_CODE},
                http=http,
                now=T0 + timedelta(seconds=5),
                owner_id="owner-1",
                registry=registry,
                vault=vault,
                provider_config=config,
                id_token_verifier=FakeVerifier(),
                callback_redirect_uri=REDIRECT_URI,
            )
            # force an error path whose message must not leak the token secret
            pending2 = start_authorization(
                "owner-1", config, SCOPES, redirect_uri=REDIRECT_URI, now=T0
            )
            with pytest.raises(OAuthIdTokenError) as exc_info:
                await complete_authorization(
                    pending2,
                    {"state": pending2.state, "code": AUTH_CODE},
                    http=http,
                    now=T0 + timedelta(seconds=5),
                    owner_id="owner-1",
                    registry=registry,
                    vault=vault,
                    provider_config=config,
                    id_token_verifier=FakeVerifier(),
                    callback_redirect_uri=REDIRECT_URI,
                )
    logged = "\n".join(record.getMessage() for record in caplog.records)
    haystack = " ".join(
        [
            logged,
            str(exc_info.value),
            repr(binding),
            binding.model_dump_json(),
            repr(pending),
            pending.model_dump_json(),
            repr(captured),
        ]
    )
    for secret in (
        ACCESS_SECRET,
        REFRESH_SECRET,
        ID_TOKEN_SECRET_SUFFIX,
        AUTH_CODE,
        verifier_value,
    ):
        assert secret not in haystack


async def test_loopback_server_binds_loopback_only_and_handles_single_request() -> None:
    server = LoopbackCallbackServer(path="/callback", timeout_seconds=5.0)
    redirect_uri = await server.start()
    parsed = urlsplit(redirect_uri)
    assert parsed.hostname == "127.0.0.1"
    assert parsed.path == "/callback"
    assert server.host == "127.0.0.1"
    assert server.port > 0
    assert parsed.port == server.port

    waiter = asyncio.create_task(server.wait_for_callback())
    async with httpx.AsyncClient(trust_env=False) as client:
        response = await client.get(f"{redirect_uri}?code={AUTH_CODE}&state=xyz")
        assert response.status_code == 200
        assert AUTH_CODE not in response.text
        assert "xyz" not in response.text
    params = await waiter
    assert params == {"code": AUTH_CODE, "state": "xyz"}
    # server is closed after the first request: a second request cannot be served
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises(httpx.HTTPError):
            await client.get(f"{redirect_uri}?code=second&state=other")


async def test_loopback_server_rejects_wrong_path_and_closes() -> None:
    server = LoopbackCallbackServer(path="/callback", timeout_seconds=5.0)
    redirect_uri = await server.start()
    waiter = asyncio.create_task(server.wait_for_callback())
    async with httpx.AsyncClient(trust_env=False) as client:
        response = await client.get(f"http://127.0.0.1:{server.port}/wrong?code=x")
        assert response.status_code == 400
    with pytest.raises(OAuthRedirectError):
        await waiter
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises(httpx.HTTPError):
            await client.get(f"{redirect_uri}?code=x&state=y")


async def test_loopback_server_times_out_and_closes() -> None:
    server = LoopbackCallbackServer(path="/callback", timeout_seconds=0.2)
    redirect_uri = await server.start()
    with pytest.raises(OAuthCallbackTimeoutError):
        await server.wait_for_callback()
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises(httpx.HTTPError):
            await client.get(f"{redirect_uri}?code=x&state=y")


async def test_google_device_flow_refused_with_broker_actionable_message() -> None:
    async with httpx.AsyncClient() as http:
        with pytest.raises(HeadlessUnavailableError) as exc_info:
            await start_device_flow(
                "owner-1",
                google_config(),
                SCOPES,
                http=http,
                now=T0,
            )
    assert "broker" in str(exc_info.value).lower()


async def test_microsoft_device_flow_requires_endpoint() -> None:
    async with httpx.AsyncClient() as http:
        with pytest.raises(HeadlessUnavailableError):
            await start_device_flow(
                "owner-1",
                microsoft_config(with_device=False),
                ("User.Read",),
                http=http,
                now=T0,
            )


async def test_microsoft_device_flow_handles_slow_down_then_success() -> None:
    config = microsoft_config()
    requests: list[httpx.Request] = []
    token_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        requests.append(request)
        if request.url == httpx.URL(MICROSOFT_DEVICE_AUTHORIZATION_ENDPOINT):
            return httpx.Response(
                200,
                json={
                    "device_code": "SECRET_DEVICE_CODE_55555",
                    "user_code": "ABCD-EFGH",
                    "verification_uri": "https://microsoft.com/devicelogin",
                    "expires_in": 900,
                    "interval": 5,
                },
            )
        token_calls += 1
        if token_calls == 1:
            return httpx.Response(400, json={"error": "authorization_pending"})
        if token_calls == 2:
            return httpx.Response(400, json={"error": "slow_down"})
        return httpx.Response(
            200,
            json={
                "access_token": "MS_ACCESS_SECRET_66666",
                "refresh_token": "MS_REFRESH_SECRET_77777",
                "token_type": "Bearer",
                "scope": "User.Read Mail.Read",
                "expires_in": 3600,
            },
        )

    now_holder = [T0]
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now_holder[0] += timedelta(seconds=seconds)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        auth = await start_device_flow(
            "owner-1", config, ("User.Read", "Mail.Read"), http=http, now=T0
        )
        assert auth.device_code.get_secret_value() == "SECRET_DEVICE_CODE_55555"
        assert "SECRET_DEVICE_CODE_55555" not in repr(auth)
        assert auth.user_code == "ABCD-EFGH"
        assert auth.expires_at == T0 + timedelta(seconds=900)
        result = await poll_device_flow(
            auth,
            config,
            http=http,
            now=lambda: now_holder[0],
            sleep=fake_sleep,
        )
    assert token_calls == 3
    assert sleeps == [5.0, 10.0]
    assert result.access_token.get_secret_value() == "MS_ACCESS_SECRET_66666"
    assert result.refresh_token is not None
    assert result.refresh_token.get_secret_value() == "MS_REFRESH_SECRET_77777"
    assert "MS_ACCESS_SECRET_66666" not in repr(result)
    assert "MS_REFRESH_SECRET_77777" not in repr(result)
    token_requests = [r for r in requests if r.url == httpx.URL(MICROSOFT_TOKEN_ENDPOINT)]
    assert len(token_requests) == 3
    body = parse_qs(token_requests[0].content.decode("utf-8"))
    assert body["grant_type"] == ["urn:ietf:params:oauth:grant-type:device_code"]
    assert body["device_code"] == ["SECRET_DEVICE_CODE_55555"]


async def test_device_flow_declined_expired_and_bounded_time() -> None:
    config = microsoft_config()

    def device_handler(code: str) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url == httpx.URL(MICROSOFT_DEVICE_AUTHORIZATION_ENDPOINT):
                return httpx.Response(
                    200,
                    json={
                        "device_code": "device-secret",
                        "user_code": "CODE",
                        "verification_uri": "https://microsoft.com/devicelogin",
                        "expires_in": 600,
                        "interval": 1,
                    },
                )
            return httpx.Response(400, json={"error": code})

        return httpx.MockTransport(handler)

    async def fake_sleep(seconds: float) -> None:
        await asyncio.sleep(0)

    for code, expected in (
        ("authorization_declined", DeviceFlowDeclinedError),
        ("expired_token", DeviceFlowExpiredError),
        ("access_denied", DeviceFlowDeclinedError),
    ):
        async with httpx.AsyncClient(transport=device_handler(code)) as http:
            auth = await start_device_flow("owner-1", config, ("User.Read",), http=http, now=T0)
            with pytest.raises(expected):
                await poll_device_flow(auth, config, http=http, now=lambda: T0, sleep=fake_sleep)

    # bounded by max_wait_seconds using the injected clock
    calls = 0

    def pending_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url == httpx.URL(MICROSOFT_DEVICE_AUTHORIZATION_ENDPOINT):
            return httpx.Response(
                200,
                json={
                    "device_code": "device-secret",
                    "user_code": "CODE",
                    "verification_uri": "https://microsoft.com/devicelogin",
                    "expires_in": 600,
                    "interval": 1,
                },
            )
        calls += 1
        return httpx.Response(400, json={"error": "authorization_pending"})

    clock_now = [T0]

    async def advancing_sleep(seconds: float) -> None:
        clock_now[0] += timedelta(seconds=30)

    async with httpx.AsyncClient(transport=httpx.MockTransport(pending_handler)) as http:
        auth = await start_device_flow("owner-1", config, ("User.Read",), http=http, now=T0)
        with pytest.raises(DeviceFlowExpiredError):
            await poll_device_flow(
                auth,
                config,
                http=http,
                now=lambda: clock_now[0],
                sleep=advancing_sleep,
                max_wait_seconds=120,
            )
    assert calls >= 1
