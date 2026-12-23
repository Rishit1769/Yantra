"""Red-first tests for the optional OAuth broker (§17.3–17.4)."""

from __future__ import annotations

import logging
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from yantra.integrations.accounts.broker_core import (
    BrokerAuthorizationError,
    BrokerCallback,
    BrokerConfig,
    BrokerConfigurationError,
    BrokerConsentDeniedError,
    BrokerHandoffKeyError,
    BrokerHandoffOpenError,
    BrokerIdentity,
    BrokerProviderConfig,
    BrokerProviderMismatchError,
    BrokerRedirectMismatchError,
    BrokerStateError,
    BrokerStateExpiredError,
    BrokerStateReusedError,
    BrokerStateStore,
    BrokerTokenExchangeError,
    HostKeyRegistry,
    InMemoryHandoffStore,
    open_handoff,
)

T0 = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
PUBLIC_BASE_URL = "https://broker.example.test"
REDIRECT_URI = f"{PUBLIC_BASE_URL}/v1/callback"
CLIENT_SECRET = "BROKER_CLIENT_SECRET_99999"
ACCESS_SECRET = "BROKER_ACCESS_SECRET_11111"
REFRESH_SECRET = "BROKER_REFRESH_SECRET_22222"
ID_TOKEN_SECRET = "BROKER_ID_TOKEN_SECRET_33333"
AUTH_CODE = "BROKER_AUTH_CODE_44444"
STATE_SECRET = "broker-state-signing-secret-0123456789abcdef"


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


def provider_config(provider: str = "google") -> BrokerProviderConfig:
    if provider == "google":
        return BrokerProviderConfig(
            provider="google",
            client_id="google-web-client-id",
            client_secret=SecretStr(CLIENT_SECRET),
            authorization_endpoint="https://accounts.google.com/o/oauth2/v2/auth",
            token_endpoint="https://oauth2.googleapis.com/token",
            redirect_uri=REDIRECT_URI,
            scopes=("https://www.googleapis.com/auth/gmail.readonly",),
            issuer="https://accounts.google.com",
        )
    return BrokerProviderConfig(
        provider="microsoft",
        client_id="microsoft-web-client-id",
        client_secret=SecretStr(CLIENT_SECRET),
        authorization_endpoint="https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        token_endpoint="https://login.microsoftonline.com/common/oauth2/v2.0/token",
        redirect_uri=REDIRECT_URI,
        scopes=("User.Read", "Mail.Read"),
        issuer="https://login.microsoftonline.com/common/v2.0",
    )


def broker_config() -> BrokerConfig:
    return BrokerConfig(
        public_base_url=PUBLIC_BASE_URL,
        providers={
            "google": provider_config("google"),
            "microsoft": provider_config("microsoft"),
        },
    )


def make_state_store(clock: Clock, *, ttl: timedelta = timedelta(minutes=10)) -> BrokerStateStore:
    return BrokerStateStore(SecretStr(STATE_SECRET), ttl=ttl, clock=clock)


def make_token_transport(
    captured: list[httpx.Request],
    *,
    status_code: int = 200,
    body: dict[str, Any] | None = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if body is not None:
            return httpx.Response(status_code, json=body)
        return httpx.Response(
            status_code,
            json={
                "access_token": ACCESS_SECRET,
                "refresh_token": REFRESH_SECRET,
                "id_token": ID_TOKEN_SECRET,
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": "https://www.googleapis.com/auth/gmail.readonly",
            },
        )

    return httpx.MockTransport(handler)


def test_importing_yantra_and_accounts_does_not_import_optional_broker_deps() -> None:
    script = (
        "import sys; "
        "import yantra; "
        "import yantra.integrations.accounts; "
        "import yantra.integrations.accounts.broker_core; "
        "assert 'fastapi' not in sys.modules, 'fastapi imported eagerly'; "
        "assert 'cryptography' not in sys.modules, 'cryptography imported eagerly'"
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_broker_config_requires_https_and_exact_redirect() -> None:
    with pytest.raises(ValidationError):
        BrokerConfig(
            public_base_url="http://broker.example.test",
            providers={"google": provider_config("google")},
        )
    with pytest.raises(ValidationError):
        BrokerConfig(
            public_base_url=PUBLIC_BASE_URL,
            providers={
                "google": BrokerProviderConfig(
                    provider="google",
                    client_id="google-web-client-id",
                    client_secret=SecretStr(CLIENT_SECRET),
                    authorization_endpoint="https://accounts.google.com/o/oauth2/v2/auth",
                    token_endpoint="https://oauth2.googleapis.com/token",
                    redirect_uri=f"{PUBLIC_BASE_URL}/other-callback",
                    scopes=("https://www.googleapis.com/auth/gmail.readonly",),
                )
            },
        )
    with pytest.raises(ValidationError):
        BrokerProviderConfig(
            provider="google",
            mode="native",  # type: ignore[arg-type]
            client_id="google-native-client-id",
            client_secret=SecretStr(CLIENT_SECRET),
            authorization_endpoint="https://accounts.google.com/o/oauth2/v2/auth",
            token_endpoint="https://oauth2.googleapis.com/token",
            redirect_uri=REDIRECT_URI,
        )
    config = broker_config()
    assert config.callback_url == REDIRECT_URI
    assert CLIENT_SECRET not in repr(config)


def test_state_forgery_expiry_reuse_wrong_provider_and_redirect_rejected() -> None:
    clock = Clock()
    store = make_state_store(clock)
    issued = store.issue(
        instance_id="inst-a",
        owner_id="owner-1",
        provider="google",
        operation="mail.read",
        redirect_uri=REDIRECT_URI,
        scopes=("https://www.googleapis.com/auth/gmail.readonly",),
        nonce="nonce-1",
    )
    assert STATE_SECRET not in issued.state_token

    # Forgery: tampered signature/payload rejected.
    encoded, signature = issued.state_token.split(".")
    # Tamper the first character: it carries six signature bits, and the replacement
    # always differs. (The last of 43 characters is already "A" one time in 16.)
    forged = ("B" if signature[0] == "A" else "A") + signature[1:]
    assert forged != signature
    with pytest.raises(BrokerStateError):
        store.validate(f"{encoded}.{forged}")
    with pytest.raises(BrokerStateError):
        store.validate(f"{encoded}x.{signature}")

    # Wrong provider / redirect rejected without consuming state.
    with pytest.raises(BrokerProviderMismatchError):
        store.validate(issued.state_token, provider="microsoft")
    with pytest.raises(BrokerRedirectMismatchError):
        store.validate(issued.state_token, redirect_uri=f"{PUBLIC_BASE_URL}/other")

    state = store.validate(issued.state_token, provider="google", redirect_uri=REDIRECT_URI)
    assert state.instance_id == "inst-a"
    assert state.owner_id == "owner-1"
    assert state.provider == "google"
    assert state.operation == "mail.read"
    assert state.nonce == "nonce-1"

    with pytest.raises(BrokerStateReusedError):
        store.validate(issued.state_token)

    expired = store.issue(
        instance_id="inst-a",
        owner_id="owner-1",
        provider="google",
        operation="mail.read",
        redirect_uri=REDIRECT_URI,
        scopes=(),
    )
    clock.now = T0 + timedelta(minutes=10, seconds=1)
    with pytest.raises(BrokerStateExpiredError):
        store.validate(expired.state_token)

    with pytest.raises(BrokerConfigurationError):
        BrokerStateStore(SecretStr(STATE_SECRET), ttl=timedelta(minutes=11))
    with pytest.raises(BrokerConfigurationError):
        BrokerStateStore(SecretStr("too-short"))


async def test_callback_seals_tokens_for_paired_host_and_handoff_is_one_time(
    caplog: pytest.LogCaptureFixture,
) -> None:
    pytest.importorskip("cryptography")
    from yantra.integrations.accounts.broker_core import generate_host_keypair

    clock = Clock()
    store = make_state_store(clock)
    host_private, host_public = generate_host_keypair()
    other_private, _other_public = generate_host_keypair()
    host_keys = HostKeyRegistry()
    host_keys.register("inst-a", host_public)
    handoffs = InMemoryHandoffStore(clock=clock)
    captured: list[httpx.Request] = []
    transport = make_token_transport(captured)
    async with httpx.AsyncClient(transport=transport) as client:
        callback = BrokerCallback(
            broker_config(),
            store,
            handoffs,
            host_keys,
            client,
            clock=clock,
        )
        issued = store.issue(
            instance_id="inst-a",
            owner_id="owner-1",
            provider="google",
            operation="mail.read",
            redirect_uri=REDIRECT_URI,
            scopes=("https://www.googleapis.com/auth/gmail.readonly",),
            nonce="nonce-1",
        )
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(BrokerRedirectMismatchError):
                await callback.handle(
                    {"state": issued.state_token, "code": AUTH_CODE},
                    redirect_uri=f"{PUBLIC_BASE_URL}/wrong",
                )
        # The mismatched redirect did not consume the state.
        assert len(captured) == 0
        with caplog.at_level(logging.DEBUG):
            receipt = await callback.handle(
                {"state": issued.state_token, "code": AUTH_CODE},
                redirect_uri=REDIRECT_URI,
            )
        assert receipt.instance_id == "inst-a"
        assert receipt.owner_id == "owner-1"
        assert receipt.provider == "google"
        assert len(captured) == 1
        sent_form = parse_qs(captured[0].content.decode("utf-8"))
        assert sent_form["client_secret"] == [CLIENT_SECRET]
        assert sent_form["code"] == [AUTH_CODE]
        assert sent_form["redirect_uri"] == [REDIRECT_URI]

        # Reusing the callback state fails and creates no second handoff.
        with pytest.raises(BrokerStateReusedError):
            await callback.handle({"state": issued.state_token, "code": AUTH_CODE})
        assert handoffs.pending_count() == 1

        # Transient material is not retained by the in-memory stores.
        for record in handoffs._records.values():  # pyright: ignore[reportPrivateUsage]
            dumped = record.model_dump_json()
            for secret in (AUTH_CODE, ACCESS_SECRET, REFRESH_SECRET, ID_TOKEN_SECRET):
                assert secret not in dumped
        for state_record in store._records.values():  # pyright: ignore[reportPrivateUsage]
            assert ACCESS_SECRET not in repr(state_record)
            assert REFRESH_SECRET not in repr(state_record)
            assert AUTH_CODE not in repr(state_record)

        # Handoff is retrievable once by the authenticated instance only.
        assert (
            handoffs.retrieve_once(receipt.handoff_id, instance_id="inst-b", owner_id="owner-1")
            is None
        )
        stored = handoffs.retrieve_once(
            receipt.handoff_id, instance_id="inst-a", owner_id="owner-1"
        )
        assert stored is not None
        assert (
            handoffs.retrieve_once(receipt.handoff_id, instance_id="inst-a", owner_id="owner-1")
            is None
        )
        assert handoffs.pending_count() == 0

        payload = open_handoff(stored.sealed, host_private, "inst-a", "owner-1")
        assert payload.access_token.get_secret_value() == ACCESS_SECRET
        assert payload.refresh_token is not None
        assert payload.refresh_token.get_secret_value() == REFRESH_SECRET
        assert payload.id_token is not None
        assert payload.id_token.get_secret_value() == ID_TOKEN_SECRET
        assert payload.provider == "google"
        assert payload.operation == "mail.read"
        assert payload.nonce == "nonce-1"

        # Stolen code/handoff cannot be opened by another host key or AAD.
        with pytest.raises(BrokerHandoffOpenError):
            open_handoff(stored.sealed, other_private, "inst-a", "owner-1")
        with pytest.raises(BrokerHandoffOpenError):
            open_handoff(stored.sealed, host_private, "inst-b", "owner-1")
        with pytest.raises(BrokerHandoffOpenError):
            open_handoff(stored.sealed, host_private, "inst-a", "owner-2")
        assert ACCESS_SECRET not in stored.sealed
        assert ACCESS_SECRET not in repr(payload)
        assert REFRESH_SECRET not in repr(payload)

    for secret in (AUTH_CODE, ACCESS_SECRET, REFRESH_SECRET, ID_TOKEN_SECRET, CLIENT_SECRET):
        assert secret not in caplog.text


async def test_callback_provider_errors_and_unregistered_host() -> None:
    pytest.importorskip("cryptography")
    from yantra.integrations.accounts.broker_core import generate_host_keypair

    clock = Clock()
    store = make_state_store(clock)
    _private, public = generate_host_keypair()
    host_keys = HostKeyRegistry()
    host_keys.register("inst-a", public)
    handoffs = InMemoryHandoffStore(clock=clock)
    captured: list[httpx.Request] = []
    transport = make_token_transport(captured)
    async with httpx.AsyncClient(transport=transport) as client:
        callback = BrokerCallback(broker_config(), store, handoffs, host_keys, client, clock=clock)
        denied = store.issue(
            instance_id="inst-a",
            owner_id="owner-1",
            provider="google",
            operation="mail.read",
            redirect_uri=REDIRECT_URI,
        )
        with pytest.raises(BrokerConsentDeniedError):
            await callback.handle({"state": denied.state_token, "error": "access_denied"})
        assert len(captured) == 0

        broken = store.issue(
            instance_id="inst-a",
            owner_id="owner-1",
            provider="google",
            operation="mail.read",
            redirect_uri=REDIRECT_URI,
        )
        with pytest.raises(BrokerAuthorizationError):
            await callback.handle({"state": broken.state_token})
        assert len(captured) == 0

        unknown_host = store.issue(
            instance_id="inst-z",
            owner_id="owner-1",
            provider="google",
            operation="mail.read",
            redirect_uri=REDIRECT_URI,
        )
        with pytest.raises(BrokerHandoffKeyError):
            await callback.handle({"state": unknown_host.state_token, "code": AUTH_CODE})
        assert handoffs.pending_count() == 0


async def test_callback_exchange_errors_never_leak_tokens() -> None:
    pytest.importorskip("cryptography")
    from yantra.integrations.accounts.broker_core import generate_host_keypair

    clock = Clock()
    store = make_state_store(clock)
    _private, public = generate_host_keypair()
    host_keys = HostKeyRegistry()
    host_keys.register("inst-a", public)
    handoffs = InMemoryHandoffStore(clock=clock)
    captured: list[httpx.Request] = []
    error_body = {
        "error": "invalid_grant",
        "error_description": f"bad code {AUTH_CODE} token {ACCESS_SECRET}",
    }
    transport = make_token_transport(captured, status_code=400, body=error_body)
    async with httpx.AsyncClient(transport=transport) as client:
        callback = BrokerCallback(broker_config(), store, handoffs, host_keys, client, clock=clock)
        issued = store.issue(
            instance_id="inst-a",
            owner_id="owner-1",
            provider="google",
            operation="mail.read",
            redirect_uri=REDIRECT_URI,
        )
        with pytest.raises(BrokerConsentDeniedError) as exc_info:
            await callback.handle({"state": issued.state_token, "code": AUTH_CODE})
        assert ACCESS_SECRET not in str(exc_info.value)
        assert AUTH_CODE not in str(exc_info.value)
        assert CLIENT_SECRET not in str(exc_info.value)
        assert handoffs.pending_count() == 0

        missing = store.issue(
            instance_id="inst-a",
            owner_id="owner-1",
            provider="google",
            operation="mail.read",
            redirect_uri=REDIRECT_URI,
        )
        transport_ok = make_token_transport([], body={"token_type": "Bearer"})
        client._transport = transport_ok  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(BrokerTokenExchangeError):
            await callback.handle({"state": missing.state_token, "code": AUTH_CODE})


class FakeAuthenticator:
    def __init__(self) -> None:
        self.identities: Mapping[str, BrokerIdentity] = {
            "Bearer token-a": BrokerIdentity(instance_id="inst-a", owner_id="owner-1"),
            "Bearer token-b": BrokerIdentity(instance_id="inst-b", owner_id="owner-1"),
        }

    async def authenticate(self, authorization: str | None) -> BrokerIdentity:
        identity = self.identities.get(authorization or "")
        if identity is None:
            raise ValueError("invalid authentication")
        return identity


def test_broker_app_refuses_non_https_base_url() -> None:
    pytest.importorskip("fastapi")
    pytest.importorskip("cryptography")
    from yantra.integrations.accounts.broker_app import create_broker_app

    clock = Clock()
    store = make_state_store(clock)
    config = broker_config()
    insecure = BrokerConfig.model_construct(
        public_base_url="http://broker.example.test",
        callback_path="/v1/callback",
        providers=config.providers,
        handoff_ttl=config.handoff_ttl,
    )
    with pytest.raises(BrokerConfigurationError):
        create_broker_app(
            insecure,
            store,
            host_keys=HostKeyRegistry(),
            handoffs=InMemoryHandoffStore(clock=clock),
            authenticator=FakeAuthenticator(),
            http=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200))),
            clock=clock,
        )


def test_broker_app_end_to_end_routes_and_no_token_leaks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    pytest.importorskip("fastapi")
    pytest.importorskip("cryptography")
    from fastapi.testclient import TestClient

    from yantra.integrations.accounts.broker_app import create_broker_app
    from yantra.integrations.accounts.broker_core import generate_host_keypair

    httpx_logger = logging.getLogger("httpx")
    prior_httpx_level = httpx_logger.level
    httpx_logger.setLevel(logging.WARNING)

    clock = Clock()
    store = make_state_store(clock)
    host_private, host_public = generate_host_keypair()
    host_keys = HostKeyRegistry()
    host_keys.register("inst-a", host_public)
    handoffs = InMemoryHandoffStore(clock=clock)
    captured: list[httpx.Request] = []
    transport = make_token_transport(captured)
    http_client = httpx.AsyncClient(transport=transport)
    app = create_broker_app(
        broker_config(),
        store,
        host_keys=host_keys,
        handoffs=handoffs,
        authenticator=FakeAuthenticator(),
        http=http_client,
        clock=clock,
    )
    client = TestClient(app)

    with caplog.at_level(logging.DEBUG):
        # Unauthenticated authorize/handoff are rejected.
        assert (
            client.post("/v1/authorize", json={"provider": "google", "operation": "x"}).status_code
            == 401
        )
        assert client.post("/v1/handoff", json={"handoff_id": "x"}).status_code == 401

        auth_response = client.post(
            "/v1/authorize",
            headers={"Authorization": "Bearer token-a"},
            json={
                "provider": "google",
                "operation": "mail.read",
                "scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
            },
        )
        assert auth_response.status_code == 200
        auth_body = cast(dict[str, str], auth_response.json())
        authorization_url = auth_body["authorization_url"]
        state_id = auth_body["state_id"]
        assert authorization_url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
        parsed = urlsplit(authorization_url)
        query = parse_qs(parsed.query)
        assert query["redirect_uri"] == [REDIRECT_URI]
        assert query["response_type"] == ["code"]
        assert query["client_id"] == ["google-web-client-id"]
        assert CLIENT_SECRET not in authorization_url
        assert ACCESS_SECRET not in authorization_url
        assert REFRESH_SECRET not in authorization_url
        assert CLIENT_SECRET not in auth_response.text
        state_token = query["state"][0]

        # Callback returns a static page only; no code/token in body or headers.
        callback_response = client.get(
            "/v1/callback", params={"state": state_token, "code": AUTH_CODE}
        )
        assert callback_response.status_code == 200
        assert "Authorization complete" in callback_response.text
        for secret in (AUTH_CODE, ACCESS_SECRET, REFRESH_SECRET, ID_TOKEN_SECRET, CLIENT_SECRET):
            assert secret not in callback_response.text
            assert secret not in str(callback_response.headers)

        # Duplicate callback params and unknown state produce static errors.
        bad_callback = client.get(
            "/v1/callback", params=[("state", state_token), ("state", state_token)]
        )
        assert bad_callback.status_code == 400
        assert "Authorization could not be completed" in bad_callback.text
        assert state_token not in bad_callback.text
        assert AUTH_CODE not in bad_callback.text

        # Wrong authenticated instance cannot retrieve the handoff, and the
        # record is not consumed by the attempt.
        wrong = client.post(
            "/v1/handoff",
            headers={"Authorization": "Bearer token-b"},
            json={"handoff_id": state_id},
        )
        assert wrong.status_code == 404
        assert handoffs.pending_count() == 1

        handoff_response = client.post(
            "/v1/handoff",
            headers={"Authorization": "Bearer token-a"},
            json={"handoff_id": state_id},
        )
        assert handoff_response.status_code == 200
        handoff_body = handoff_response.json()
        sealed = handoff_body["sealed"]
        for secret in (AUTH_CODE, ACCESS_SECRET, REFRESH_SECRET, ID_TOKEN_SECRET, CLIENT_SECRET):
            assert secret not in handoff_response.text
        assert handoffs.pending_count() == 0

        second = client.post(
            "/v1/handoff",
            headers={"Authorization": "Bearer token-a"},
            json={"handoff_id": state_id},
        )
        assert second.status_code == 404

        payload = open_handoff(sealed, host_private, "inst-a", "owner-1")
        assert payload.access_token.get_secret_value() == ACCESS_SECRET
        assert payload.operation == "mail.read"

        # Forged/unknown state and wrong provider errors are rejected cleanly.
        forged = client.get("/v1/callback", params={"state": "not-a-state", "code": AUTH_CODE})
        assert forged.status_code == 400
        assert AUTH_CODE not in forged.text

        denied_auth = client.post(
            "/v1/authorize",
            headers={"Authorization": "Bearer token-a"},
            json={"provider": "google", "operation": "mail.read", "scopes": ["gmail.send"]},
        )
        assert denied_auth.status_code == 400
        assert denied_auth.json() == {"error": "scope_not_allowed"}

        unconfigured = client.post(
            "/v1/authorize",
            headers={"Authorization": "Bearer token-a"},
            json={
                "provider": "google",
                "operation": "mail.read",
                "scopes": ["https://www.googleapis.com/auth/calendar.readonly"],
            },
        )
        assert unconfigured.status_code == 400
        assert unconfigured.json() == {"error": "scope_not_allowed"}

    httpx_logger.setLevel(prior_httpx_level)
    for secret in (AUTH_CODE, ACCESS_SECRET, REFRESH_SECRET, ID_TOKEN_SECRET, CLIENT_SECRET):
        assert secret not in caplog.text
