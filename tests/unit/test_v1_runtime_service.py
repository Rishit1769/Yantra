"""Red-first tests for the owner-scoped local runtime service (§23.2, §23.6).

All runs use the deterministic offline quickstart provider/tool wiring and
explicit temporary state directories; no test opens a network connection,
reads credentials or touches an OS keyring.
"""

from __future__ import annotations

import asyncio
import stat
import sys
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from yantra.core.contracts import ProviderCapabilities
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.core.states import RunState, is_terminal_state
from yantra.devtools.quickstart import (
    CalculatorInput,
    CalculatorOutput,
    OfflineQuickstartProvider,
)
from yantra.providers.base import ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import AgentExecutionEngine, AgentRunConfig
from yantra.runtime.service.client import RuntimeServiceClient
from yantra.runtime.service.discovery import (
    InMemorySecretStore,
    InstanceMetadata,
    MetadataPermissionError,
    current_process_marker,
    metadata_path,
    read_metadata,
    write_metadata,
)
from yantra.runtime.service.ipc import (
    AuthenticationError,
    ProtocolVersionError,
    RequestValidationError,
    ServiceAuthorizationError,
    ServiceConnectionError,
    ServiceUnavailableError,
    UnknownMethodError,
    read_frame,
    write_frame,
)
from yantra.runtime.service.lock import InstanceAlreadyRunningError, InstanceLock
from yantra.runtime.service.server import RuntimeService
from yantra.sdk import RuntimeConfig, YantraRuntime
from yantra.storage.base import Storage
from yantra.storage.memory import InMemoryStorage
from yantra.tools import (
    ExecutionMode,
    SideEffect,
    ToolDefinition,
    ToolRegistry,
)


def _principal() -> Principal:
    owner_id = uuid4()
    return Principal(
        owner_id=owner_id,
        tenant_id=owner_id,
        instance_id=uuid4(),
        channel="test",
        policy_ref="test:none",
        trust_level=TrustLevel.STANDARD,
    )


def _offline_engine(principal: Principal) -> tuple[AgentExecutionEngine, OfflineQuickstartProvider]:
    provider = OfflineQuickstartProvider()
    providers = ProviderRegistry()
    providers.register(provider, display_name="Offline demonstration", is_local=True)
    gateway = ModelGateway(providers, default_model="offline-demo/calculator")
    tools = ToolRegistry()

    def add(arguments: CalculatorInput) -> CalculatorOutput:
        return CalculatorOutput(total=arguments.left + arguments.right)

    tools.register(
        ToolDefinition(
            name="calculator.add",
            description="Add two integers.",
            input_model=CalculatorInput,
            output_model=CalculatorOutput,
            executor=add,
            execution_mode=ExecutionMode.SYNC,
            side_effect=SideEffect.READ_ONLY,
        )
    )
    return AgentExecutionEngine(gateway, tools, principal=principal), provider


def _engine_with_provider(principal: Principal, provider: object) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(
        ModelGateway(providers, default_model="test/model"),
        ToolRegistry(),
        principal=principal,
    )


def _run_config(session_id: UUID) -> AgentRunConfig:
    return AgentRunConfig(
        model="offline-demo/calculator",
        messages=(
            Message(
                role=MessageRole.USER,
                content=(TextContent(text="Calculate 12 + 8 and explain the result."),),
            ),
        ),
        max_steps=3,
        max_tool_calls=1,
        timeout_seconds=5,
        tool_names=("calculator.add",),
        session_id=session_id,
    )


class _WaitingProvider:
    provider_id = "test"
    capabilities = ProviderCapabilities(tool_calling=False, token_usage=True, cancellation=True)

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def complete(self, request: ModelRequest) -> ModelResponse:
        del request
        self.started.set()
        await asyncio.sleep(30)
        raise AssertionError("the provider must be cancelled before it returns")


def _runtime_config(
    engine: AgentExecutionEngine, principal: Principal, storage: Storage
) -> RuntimeConfig:
    return RuntimeConfig(
        storage=storage,
        principal=principal,
        engine=engine,
        poll_interval_seconds=0.01,
    )


def _event_is_terminal(event: dict[str, object]) -> bool:
    state = event.get("state")
    if isinstance(state, str):
        try:
            return is_terminal_state(RunState(state))
        except ValueError:
            return False
    return False


def test_instance_lock_second_acquisition_raises(tmp_path: Path) -> None:
    lock_path = tmp_path / "runtime.lock"
    first = InstanceLock(lock_path)
    second = InstanceLock(lock_path)
    first.acquire()
    try:
        assert first.held is True
        with pytest.raises(InstanceAlreadyRunningError):
            second.acquire()
        assert second.held is False
    finally:
        first.release()
    assert first.held is False
    second.acquire()
    assert second.held is True
    second.release()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_metadata_is_owner_only_and_loose_permissions_are_rejected(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    metadata = InstanceMetadata(
        instance_id="instance-1",
        protocol_version="1.0",
        schema_version=1,
        endpoint_kind="unix",
        endpoint=str(state_dir / "service.sock"),
        pid=1234,
        process_start_marker=current_process_marker(),
        created_at="2026-01-01T00:00:00+00:00",
    )
    path = write_metadata(state_dir, metadata)
    assert path == metadata_path(state_dir)
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert read_metadata(state_dir) == metadata
    path.chmod(0o644)
    with pytest.raises(MetadataPermissionError):
        read_metadata(state_dir)


# Unix socket with peer credentials on POSIX; authenticated loopback on Windows.
_PLATFORM_ENDPOINT_KIND = "loopback" if sys.platform == "win32" else "unix"


async def _open_raw_endpoint(
    metadata: InstanceMetadata,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    if sys.platform == "win32":
        host, _, port = metadata.endpoint.rpartition(":")
        return await asyncio.open_connection(host, int(port))
    return await asyncio.open_unix_connection(metadata.endpoint)


async def test_local_service_end_to_end_cursor_paging_and_reconnect(tmp_path: Path) -> None:
    principal = _principal()
    engine, provider = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)
    state_dir = tmp_path / "state"
    lock = InstanceLock(state_dir / "runtime.lock")
    lock.acquire()
    store = InMemorySecretStore()
    try:
        async with YantraRuntime(_runtime_config(engine, principal, storage)) as runtime:
            service = RuntimeService(
                runtime, principal, lock, state_dir=state_dir, secret_store=store
            )
            await service.start()
            try:
                metadata = read_metadata(state_dir)
                assert metadata.endpoint_kind == _PLATFORM_ENDPOINT_KIND
                assert metadata.protocol_version == "1.0"
                assert metadata.schema_version == 1
                endpoint = Path(metadata.endpoint)
                if sys.platform == "win32":
                    assert metadata.endpoint.startswith("127.0.0.1:")
                else:
                    assert endpoint.exists()
                    assert stat.S_IMODE(endpoint.stat().st_mode) & 0o077 == 0
                client = await RuntimeServiceClient.connect(
                    state_dir, client_kind="cli", secret_store=store
                )
                try:
                    session_id = await client.create_session()
                    run_id = await client.start_run(session_id, _run_config(session_id))
                    events: list[dict[str, object]] = []
                    cursor = 0
                    for _ in range(200):
                        page = await client.events_page(
                            run_id, session_id, after_sequence=cursor, limit=2
                        )
                        raw_events = page["events"]
                        assert isinstance(raw_events, list)
                        assert len(raw_events) <= 2
                        for raw in raw_events:
                            if isinstance(raw, dict):
                                events.append(raw)
                        page_cursor = page["cursor"]
                        if isinstance(page_cursor, int):
                            cursor = page_cursor
                        if events and _event_is_terminal(events[-1]):
                            break
                        if not raw_events:
                            await asyncio.sleep(0.01)
                    sequences = [event["sequence"] for event in events]
                    assert sequences == list(range(1, len(events) + 1))
                    assert events[-1]["state"] == "completed"
                    health = await client.health()
                    assert health["status"] == "ok"
                    assert health["admission_open"] is True
                finally:
                    await client.aclose()
                client2 = await RuntimeServiceClient.connect(
                    state_dir, client_kind="ui", secret_store=store
                )
                async with client2:
                    later = [
                        event
                        async for event in client2.events(
                            run_id,
                            session_id,
                            2,
                            poll_interval_seconds=0.01,
                        )
                    ]
                    assert [event["sequence"] for event in later] == [
                        sequence for sequence in sequences if sequence > 2
                    ]
                    status = await client2.run_status(run_id, session_id)
                    assert status["done"] is True
                    assert status["state"] == "completed"
                assert len(provider.requests) == 2
            finally:
                await service.aclose()
        assert not metadata_path(state_dir).exists()
        if sys.platform != "win32":
            assert not endpoint.exists()
        assert not lock.held
    finally:
        lock.release()


async def test_client_rejects_protocol_major_2_and_server_rejects_raw_hello(
    tmp_path: Path,
) -> None:
    principal = _principal()
    engine, _provider = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)
    state_dir = tmp_path / "state"
    lock = InstanceLock(state_dir / "runtime.lock")
    lock.acquire()
    try:
        async with YantraRuntime(_runtime_config(engine, principal, storage)) as runtime:
            store = InMemorySecretStore()
            service = RuntimeService(
                runtime, principal, lock, state_dir=state_dir, secret_store=store
            )
            await service.start()
            try:
                with pytest.raises(ProtocolVersionError):
                    await RuntimeServiceClient.connect(
                        state_dir,
                        client_kind="cli",
                        protocol_version="2.0",
                        secret_store=store,
                    )
                metadata = read_metadata(state_dir)
                reader, writer = await _open_raw_endpoint(metadata)
                try:
                    await write_frame(
                        writer,
                        {"type": "hello", "protocol": "2.0", "client_kind": "test"},
                    )
                    frame = await read_frame(reader)
                finally:
                    writer.close()
                    await writer.wait_closed()
                assert frame["type"] == "error"
                assert frame["code"] == ProtocolVersionError.code
            finally:
                await service.aclose()
    finally:
        lock.release()


async def test_loopback_requires_correct_secret_and_never_publishes_it(
    tmp_path: Path,
) -> None:
    principal = _principal()
    engine, _provider = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)
    state_dir = tmp_path / "state"
    lock = InstanceLock(state_dir / "runtime.lock")
    lock.acquire()
    try:
        async with YantraRuntime(_runtime_config(engine, principal, storage)) as runtime:
            store = InMemorySecretStore()
            service = RuntimeService(
                runtime,
                principal,
                lock,
                state_dir=state_dir,
                endpoint_kind="loopback",
                secret_store=store,
            )
            await service.start()
            try:
                metadata = read_metadata(state_dir)
                assert metadata.endpoint_kind == "loopback"
                assert metadata.endpoint.startswith("127.0.0.1:")
                secret = store.get_secret(metadata.instance_id)
                assert secret is not None
                raw = metadata_path(state_dir).read_text(encoding="utf-8")
                assert secret not in raw
                wrong_store = InMemorySecretStore()
                wrong_store.set_secret(metadata.instance_id, "0" * len(secret))
                with pytest.raises(AuthenticationError):
                    await RuntimeServiceClient.connect(
                        state_dir, client_kind="cli", secret_store=wrong_store
                    )
                with pytest.raises(AuthenticationError):
                    await RuntimeServiceClient.connect(
                        state_dir, client_kind="cli", secret_store=InMemorySecretStore()
                    )
                async with await RuntimeServiceClient.connect(
                    state_dir, client_kind="cli", secret_store=store
                ) as client:
                    health = await client.health()
                    assert health["status"] == "ok"
                    assert health["endpoint_kind"] == "loopback"
            finally:
                await service.aclose()
            assert store.get_secret(metadata.instance_id) is None
    finally:
        lock.release()


async def test_foreign_principal_session_read_is_refused(tmp_path: Path) -> None:
    principal = _principal()
    foreign = _principal()
    engine, _provider = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)
    state_dir = tmp_path / "state"
    lock = InstanceLock(state_dir / "runtime.lock")
    lock.acquire()
    try:
        async with YantraRuntime(_runtime_config(engine, principal, storage)) as runtime:
            session = await runtime.sessions.create(principal=principal)
            handle = await runtime.start(
                agent=_run_config(session.session_id),
                principal=principal,
                session=session.session_id,
            )
            await handle.result()
            service = RuntimeService(runtime, foreign, lock, state_dir=state_dir)
            await service.start()
            try:
                async with await RuntimeServiceClient.connect(
                    state_dir, client_kind="cli"
                ) as client:
                    with pytest.raises(ServiceAuthorizationError):
                        await client.events_page(handle.run_id, session.session_id)
                    with pytest.raises(ServiceAuthorizationError):
                        await client.create_session()
            finally:
                await service.aclose()
    finally:
        lock.release()


async def test_cancel_via_client_reaches_cancelled_terminal(tmp_path: Path) -> None:
    principal = _principal()
    provider = _WaitingProvider()
    engine = _engine_with_provider(principal, provider)
    storage = InMemoryStorage().bind_principal(principal)
    state_dir = tmp_path / "state"
    lock = InstanceLock(state_dir / "runtime.lock")
    lock.acquire()
    try:
        async with YantraRuntime(_runtime_config(engine, principal, storage)) as runtime:
            service = RuntimeService(runtime, principal, lock, state_dir=state_dir)
            await service.start()
            try:
                async with await RuntimeServiceClient.connect(
                    state_dir, client_kind="cli"
                ) as client:
                    session_id = await client.create_session()
                    config = AgentRunConfig(
                        model="test/model",
                        messages=(
                            Message(
                                role=MessageRole.USER,
                                content=(TextContent(text="wait"),),
                            ),
                        ),
                        timeout_seconds=30,
                        session_id=session_id,
                    )
                    run_id = await client.start_run(session_id, config)
                    await asyncio.wait_for(provider.started.wait(), timeout=5)
                    result = await client.cancel_run(run_id, session_id)
                    assert result["cancelled"] is True
                    events = [
                        event
                        async for event in client.events(
                            run_id,
                            session_id,
                            poll_interval_seconds=0.01,
                        )
                    ]
                    assert events[-1]["state"] == "cancelled"
                    status: dict[str, object] = {}
                    for _ in range(100):
                        status = await client.run_status(run_id, session_id)
                        if status.get("done") is True:
                            break
                        await asyncio.sleep(0.01)
                    assert status["state"] == "cancelled"
            finally:
                await service.aclose()
    finally:
        lock.release()


async def test_shutdown_stops_admission_removes_files_and_releases_lock(
    tmp_path: Path,
) -> None:
    principal = _principal()
    engine, _provider = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)
    state_dir = tmp_path / "state"
    lock = InstanceLock(state_dir / "runtime.lock")
    lock.acquire()
    try:
        async with YantraRuntime(_runtime_config(engine, principal, storage)) as runtime:
            service = RuntimeService(runtime, principal, lock, state_dir=state_dir)
            await service.start()
            metadata = read_metadata(state_dir)
            endpoint = Path(metadata.endpoint)
            client = await RuntimeServiceClient.connect(state_dir, client_kind="cli")
            try:
                session_id = await client.create_session()
                service.stop_admission()
                with pytest.raises(ServiceUnavailableError):
                    await client.start_run(session_id, _run_config(session_id))
                with pytest.raises(ServiceUnavailableError):
                    await client.create_session()
                await service.aclose()
                assert not metadata_path(state_dir).exists()
                assert not endpoint.exists()
                assert not lock.held
                with pytest.raises(ServiceConnectionError):
                    await client.health()
                replacement = InstanceLock(state_dir / "runtime.lock")
                replacement.acquire()
                replacement.release()
            finally:
                await client.aclose()
    finally:
        lock.release()


async def test_unknown_method_returns_typed_error(tmp_path: Path) -> None:
    principal = _principal()
    engine, _provider = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)
    state_dir = tmp_path / "state"
    lock = InstanceLock(state_dir / "runtime.lock")
    lock.acquire()
    try:
        async with YantraRuntime(_runtime_config(engine, principal, storage)) as runtime:
            service = RuntimeService(runtime, principal, lock, state_dir=state_dir)
            await service.start()
            try:
                async with await RuntimeServiceClient.connect(
                    state_dir, client_kind="cli"
                ) as client:
                    with pytest.raises(UnknownMethodError):
                        await client.call("does.not.exist", {})
            finally:
                await service.aclose()
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# Optional accounts/remote capabilities over the authenticated local IPC
# ---------------------------------------------------------------------------


class _MemoryVault:
    """Minimal in-memory TokenVault for IPC tests (no OS keyring)."""

    def __init__(self) -> None:
        self.records: dict[str, object] = {}
        self.deleted: list[str] = []

    def load(self, reference: str) -> object:
        return self.records.get(reference)

    def store(self, reference: str, token: object) -> None:
        self.records[reference] = token

    def delete(self, reference: str) -> None:
        self.deleted.append(reference)
        self.records.pop(reference, None)


def _google_provider_config() -> object:
    from yantra.integrations.accounts import (
        GOOGLE_AUTHORIZATION_ENDPOINT,
        GOOGLE_ISSUER,
        GOOGLE_TOKEN_ENDPOINT,
        ProviderOAuthConfig,
    )

    return ProviderOAuthConfig(
        provider="google",
        client_id="client-123.apps.googleusercontent.com",
        authorization_endpoint=GOOGLE_AUTHORIZATION_ENDPOINT,
        token_endpoint=GOOGLE_TOKEN_ENDPOINT,
        issuer=GOOGLE_ISSUER,
        scopes=("https://www.googleapis.com/auth/gmail.readonly",),
    )


def _connected_account_binding(owner_id: str) -> object:
    from yantra.integrations.accounts import (
        GOOGLE_ISSUER,
        AccountBinding,
        AccountStatus,
    )

    return AccountBinding(
        account_id="acct-ipc-1",
        owner_id=owner_id,
        provider="google",
        issuer=GOOGLE_ISSUER,
        subject="subj-ipc-1",
        display_email="owner@example.com",
        alias="Work",
        credential_ref="keyring://yantra-accounts/acct-ipc-1",
        granted_scopes=("https://www.googleapis.com/auth/gmail.readonly",),
        status=AccountStatus.CONNECTING,
    )


async def test_accounts_and_remote_capabilities_round_trip_over_ipc(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from pydantic import SecretStr

    from yantra.integrations.accounts import (
        AccountRegistry,
        StoredToken,
    )
    from yantra.remote.contracts import RemoteChannel
    from yantra.remote.pairing import PairingService

    refresh_secret = "1//IPC-REFRESH-SECRET-CANARY-77777"
    principal = _principal()
    engine, _provider = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)
    state_dir = tmp_path / "state"
    lock = InstanceLock(state_dir / "runtime.lock")
    lock.acquire()
    try:
        async with YantraRuntime(_runtime_config(engine, principal, storage)) as runtime:
            vault = _MemoryVault()
            registry = AccountRegistry(vault)  # type: ignore[arg-type]
            binding = _connected_account_binding(str(principal.owner_id))
            registry.connect(binding)  # type: ignore[arg-type]
            vault.store(
                "keyring://yantra-accounts/acct-ipc-1",
                StoredToken(refresh_token=SecretStr(refresh_secret)),
            )
            config = _google_provider_config()
            pairing = PairingService(
                instance_id="instance-ipc-1",
                owner_ref=str(principal.owner_id),
                clock=lambda: datetime(2026, 12, 22, 12, 0, tzinfo=UTC),
            )
            service = RuntimeService(
                runtime,
                principal,
                lock,
                state_dir=state_dir,
                account_registry=registry,
                account_providers={
                    "gmail": config,
                    "google": config,
                    "google-calendar": config,
                },  # type: ignore[dict-item]
                pairing_service=pairing,
            )
            await service.start()
            try:
                async with await RuntimeServiceClient.connect(
                    state_dir, client_kind="cli"
                ) as client:
                    listed = await client.accounts_list()
                    accounts = listed["accounts"]
                    assert isinstance(accounts, list) and len(accounts) == 1
                    entry = accounts[0]
                    assert isinstance(entry, dict)
                    assert entry["account_id"] == "acct-ipc-1"
                    assert entry["status"] == "CONNECTED"
                    assert refresh_secret not in str(listed)

                    connect_start = await client.accounts_begin_connect("gmail")
                    assert isinstance(connect_start["attempt_id"], str)
                    assert "accounts.google.com" in str(connect_start["authorization_url"])
                    assert "code_verifier" not in connect_start
                    assert refresh_secret not in str(connect_start)

                    reauth = await client.accounts_reauthorize("acct-ipc-1")
                    assert isinstance(reauth["attempt_id"], str)
                    assert "accounts.google.com" in str(reauth["authorization_url"])
                    assert reauth["attempt_id"] != connect_start["attempt_id"]

                    disconnected = await client.accounts_disconnect("acct-ipc-1")
                    assert disconnected["disconnected"] is True
                    assert "keyring://yantra-accounts/acct-ipc-1" in vault.deleted
                    assert not vault.records
                    listed_after = await client.accounts_list()
                    after_entries = listed_after["accounts"]
                    assert isinstance(after_entries, list)
                    assert after_entries[0]["status"] == "DISCONNECTED"

                    pair = await client.remote_begin_pair("telegram")
                    code = pair["code"]
                    assert isinstance(code, str) and len(code) == 8
                    remote_list = await client.remote_list()
                    assert remote_list["bindings"] == []

                    # Claim and confirm through the real pairing authority, then
                    # verify IPC list/status/revoke reuse its lifecycle.
                    from yantra.remote.pairing import ConfirmedIdentity

                    claim = pairing.claim(
                        code,
                        RemoteChannel.TELEGRAM,
                        platform_user_id="user-1",
                        chat_id="chat-1",
                        is_private_chat=True,
                    )
                    confirmed = pairing.confirm(
                        claim.claim_id,
                        ConfirmedIdentity(platform_user_id="user-1"),
                    )
                    remote_list = await client.remote_list()
                    bindings = remote_list["bindings"]
                    assert isinstance(bindings, list) and len(bindings) == 1
                    assert bindings[0]["binding_id"] == confirmed.binding_id
                    assert bindings[0]["state"] == "active"

                    status = await client.remote_status(confirmed.binding_id)
                    assert status["known"] is True
                    assert status["state"] == "active"
                    assert status["online"] is False

                    revoked = await client.remote_revoke(confirmed.binding_id)
                    assert revoked["binding_id"] == confirmed.binding_id
                    assert revoked["state"] == "revoked"
                    status_after = await client.remote_status(confirmed.binding_id)
                    assert status_after["state"] == "revoked"
            finally:
                await service.aclose()
    finally:
        lock.release()


def _jwt_segment(data: dict[str, object]) -> str:
    import base64
    import json

    raw = json.dumps(data, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class _FakeIdTokenVerifier:
    def __init__(self) -> None:
        self.calls = 0

    def verify_signature(self, *, token: object, header: object, claims: object) -> None:
        del token, header, claims
        self.calls += 1


async def test_accounts_complete_connect_binds_once_and_rejects_reuse_and_expiry(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime, timedelta
    from urllib.parse import parse_qs, urlencode, urlsplit

    import httpx

    from yantra.integrations.accounts import (
        GOOGLE_ISSUER,
        AccountRegistry,
    )

    auth_code = "AUTH-CODE-SECRET-CANARY-77777"
    refresh_secret = "1//IPC-REFRESH-SECRET-CANARY-COMPLETE"
    access_secret = "ya29-IPC-ACCESS-CANARY-COMPLETE"
    redirect_uri = "http://127.0.0.1:43210/callback"
    principal = _principal()
    engine, _provider = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)
    state_dir = tmp_path / "state"
    lock = InstanceLock(state_dir / "runtime.lock")
    lock.acquire()
    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        form = parse_qs(request.content.decode("utf-8"))
        assert form["code"] == [auth_code]
        nonce = nonce_holder["value"]
        claims: dict[str, object] = {
            "iss": GOOGLE_ISSUER,
            "aud": "client-123.apps.googleusercontent.com",
            "nonce": nonce,
            "exp": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
            "sub": "subj-complete-1",
            "email": "new-owner@example.com",
        }
        id_token = (
            f"{_jwt_segment({'alg': 'RS256', 'typ': 'JWT'})}."
            f"{_jwt_segment(claims)}."
            "SIGNATURE-CANARY"
        )
        return httpx.Response(
            200,
            json={
                "access_token": access_secret,
                "refresh_token": refresh_secret,
                "id_token": id_token,
                "token_type": "Bearer",
                "scope": "https://www.googleapis.com/auth/gmail.readonly",
            },
        )

    nonce_holder: dict[str, str] = {"value": ""}
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    verifier = _FakeIdTokenVerifier()
    try:
        async with YantraRuntime(_runtime_config(engine, principal, storage)) as runtime:
            vault = _MemoryVault()
            registry = AccountRegistry(vault)  # type: ignore[arg-type]
            config = _google_provider_config()
            service = RuntimeService(
                runtime,
                principal,
                lock,
                state_dir=state_dir,
                account_registry=registry,
                account_providers={"gmail": config},  # type: ignore[dict-item]
                account_vault=vault,  # type: ignore[arg-type]
                id_token_verifier=verifier,
                http_client=http_client,
            )
            await service.start()
            try:
                async with await RuntimeServiceClient.connect(
                    state_dir, client_kind="cli"
                ) as client:
                    with pytest.raises(RequestValidationError):
                        await client.accounts_begin_connect(
                            "gmail", redirect_uri="https://example.com/callback"
                        )
                    started = await client.accounts_begin_connect(
                        "gmail", redirect_uri=redirect_uri
                    )
                    attempt_id = started["attempt_id"]
                    assert isinstance(attempt_id, str)
                    query = parse_qs(urlsplit(str(started["authorization_url"])).query)
                    assert query["redirect_uri"] == [redirect_uri]
                    state = query["state"][0]
                    nonce_holder["value"] = query["nonce"][0]
                    callback_url = (
                        f"{redirect_uri}?{urlencode({'code': auth_code, 'state': state})}"
                    )

                    completed = await client.accounts_complete_connect(attempt_id, callback_url)
                    assert completed["provider"] == "google"
                    assert completed["status"] == "CONNECTED"
                    assert completed["display_email"] == "new-owner@example.com"
                    assert str(completed["account_id"]).startswith("acct-")
                    assert auth_code not in str(completed)
                    assert refresh_secret not in str(completed)
                    assert access_secret not in str(completed)
                    assert "code_verifier" not in completed
                    assert len(captured_requests) == 1
                    assert verifier.calls == 1
                    assert vault.records
                    listed = await client.accounts_list()
                    entries = listed["accounts"]
                    assert isinstance(entries, list)
                    assert any(entry["account_id"] == completed["account_id"] for entry in entries)

                    # Single use: the same attempt cannot be completed twice.
                    with pytest.raises(RequestValidationError):
                        await client.accounts_complete_connect(attempt_id, callback_url)
                    assert len(captured_requests) == 1

                    # Expired attempts are rejected before any token exchange.
                    second = await client.accounts_begin_connect("gmail", redirect_uri=redirect_uri)
                    second_id = second["attempt_id"]
                    assert isinstance(second_id, str)
                    entry = service._pending_authorizations[second_id]  # noqa: SLF001
                    expired_pending = entry[0].model_copy(
                        update={"expires_at": datetime.now(UTC) - timedelta(seconds=1)}
                    )
                    service._pending_authorizations[second_id] = (  # noqa: SLF001
                        expired_pending,
                        entry[1],
                        entry[2],
                    )
                    with pytest.raises(RequestValidationError, match="expired"):
                        await client.accounts_complete_connect(second_id, callback_url)
                    assert len(captured_requests) == 1
            finally:
                await service.aclose()
    finally:
        await http_client.aclose()
        lock.release()


async def test_unconfigured_accounts_and_remote_reject_as_unknown_method(tmp_path: Path) -> None:
    principal = _principal()
    engine, _provider = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)
    state_dir = tmp_path / "state"
    lock = InstanceLock(state_dir / "runtime.lock")
    lock.acquire()
    try:
        async with YantraRuntime(_runtime_config(engine, principal, storage)) as runtime:
            service = RuntimeService(runtime, principal, lock, state_dir=state_dir)
            await service.start()
            try:
                async with await RuntimeServiceClient.connect(
                    state_dir, client_kind="cli"
                ) as client:
                    with pytest.raises(UnknownMethodError):
                        await client.accounts_list()
                    with pytest.raises(UnknownMethodError):
                        await client.accounts_begin_connect("gmail")
                    with pytest.raises(UnknownMethodError):
                        await client.accounts_disconnect("acct-1")
                    with pytest.raises(UnknownMethodError):
                        await client.accounts_reauthorize("acct-1")
                    with pytest.raises(UnknownMethodError):
                        await client.accounts_complete_connect(
                            "attempt-1", "http://127.0.0.1:43210/callback?code=x"
                        )
                    with pytest.raises(UnknownMethodError):
                        await client.remote_list()
                    with pytest.raises(UnknownMethodError):
                        await client.remote_begin_pair("telegram")
                    with pytest.raises(UnknownMethodError):
                        await client.remote_revoke("binding-1")
                    with pytest.raises(UnknownMethodError):
                        await client.remote_status()
            finally:
                await service.aclose()
    finally:
        lock.release()
