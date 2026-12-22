"""Cross-owner access is denied at every owner-scoped boundary."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, DisclosureSurface, Lineage, PayloadRef, SourceKind
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.devtools.quickstart import CalculatorInput, CalculatorOutput, OfflineQuickstartProvider
from yantra.distributed import (
    CLAIM_SCOPE,
    EFFECT_SCOPE,
    HEARTBEAT_SCOPE,
    SETTLE_SCOPE,
    CapabilityManifest,
    Coordinator,
    CredentialRef,
    EnrollmentRequest,
    InMemoryLeaseStore,
    TaskDefinition,
    WorkerIdentity,
    WorkerLimits,
)
from yantra.inspector.server import InspectorServer
from yantra.integrations.accounts import (
    AccountBinding,
    AccountNotFoundError,
    AccountRegistry,
    StoredToken,
)
from yantra.memory import (
    LocalMemoryStore,
    MemoryKind,
    MemoryQuery,
    MemoryRecord,
    RetentionConsent,
    RetentionPolicy,
    RetrievalContext,
)
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import AgentExecutionEngine, AgentRunConfig
from yantra.runtime.admission import ResourceVector
from yantra.runtime.service.client import RuntimeServiceClient
from yantra.runtime.service.ipc import ServiceAuthorizationError
from yantra.runtime.service.lock import InstanceLock
from yantra.runtime.service.server import RuntimeService
from yantra.sdk import RuntimeConfig, YantraRuntime
from yantra.storage.memory import InMemoryStorage
from yantra.tools import (
    ExecutionMode,
    SideEffect,
    ToolDefinition,
    ToolRegistry,
)

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------

MEM_OWNER = UUID("123e4567-e89b-12d3-a456-426614174000")
MEM_TENANT = UUID("223e4567-e89b-12d3-a456-426614174001")
OTHER_OWNER = UUID("0f8fad5b-d9cb-469f-a165-70867728950e")
OTHER_TENANT = UUID("0f8fad5b-d9cb-469f-a165-70867728950f")
POLICY_REF = "memory.default"
POLICY_VERSION = 1

MEM_PRINCIPAL = Principal(
    owner_id=MEM_OWNER,
    tenant_id=MEM_TENANT,
    instance_id=UUID("323e4567-e89b-12d3-a456-426614174002"),
    channel="local",
    policy_ref=POLICY_REF,
    trust_level=TrustLevel.STANDARD,
)
OTHER_PRINCIPAL = Principal(
    owner_id=OTHER_OWNER,
    tenant_id=OTHER_TENANT,
    instance_id=UUID("423e4567-e89b-12d3-a456-426614174003"),
    channel="local",
    policy_ref=POLICY_REF,
    trust_level=TrustLevel.STANDARD,
)


class _AllowRetention:
    def authorize_retention(self, record: MemoryRecord) -> bool:
        del record
        return True


def _memory_record() -> MemoryRecord:
    return MemoryRecord(
        memory_id=uuid4(),
        owner_id=MEM_OWNER,
        tenant_id=MEM_TENANT,
        kind=MemoryKind.EPISODIC,
        content_ref=PayloadRef(
            ref="content-a",
            size=128,
            media_type="text/plain",
            lineage_id="lineage-a",
            version=1,
        ),
        source_refs=("run-1",),
        created_at=NOW - timedelta(days=1),
        updated_at=NOW - timedelta(hours=1),
        expiry=NOW + timedelta(days=30),
        sensitivity=Classification.USER_PRIVATE,
        confidence=0.75,
        retention_policy=RetentionPolicy(
            consent=RetentionConsent.EXPLICIT_OPT_IN,
            policy_ref=POLICY_REF,
            policy_version=POLICY_VERSION,
        ),
        provenance=Lineage(
            owner_id=MEM_OWNER,
            source_kind=SourceKind.LOCAL,
            source_ref="run-1",
            source_version="1",
            classification=Classification.USER_PRIVATE,
            provider_policy_version=POLICY_VERSION,
            purposes=("memory.retrieval",),
            destinations=("model",),
        ),
    )


def _memory_query() -> MemoryQuery:
    return MemoryQuery(
        query="release checklist",
        allowed_kinds=(MemoryKind.EPISODIC, MemoryKind.SEMANTIC),
    )


def test_memory_owner_and_tenant_scope_isolated_on_read_and_delete() -> None:
    store = LocalMemoryStore()
    record = _memory_record()
    written = store.write(
        record,
        "release checklist sign-off",
        principal=MEM_PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=NOW,
        authority=_AllowRetention(),
    )
    assert written.allowed is True

    assert store.candidates(_memory_query(), principal=OTHER_PRINCIPAL, now=NOW, limit=10) == ()
    hydrated = store.hydrate(record, principal=OTHER_PRINCIPAL, now=NOW, max_chars=100)
    assert hydrated.text == ""
    context = RetrievalContext(
        purpose="memory.retrieval",
        destination="model",
        surface=DisclosureSurface.MODEL,
    )
    assert (
        store.authorize_hydration(
            record, _memory_query(), context, principal=OTHER_PRINCIPAL, now=NOW
        )
        is False
    )
    assert store.delete(record.memory_id, principal=OTHER_PRINCIPAL) is False
    assert len(store) == 1
    matches = store.candidates(_memory_query(), principal=MEM_PRINCIPAL, now=NOW, limit=10)
    assert [match.memory_id for match in matches] == [record.memory_id]


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


class _FakeVault:
    def __init__(self) -> None:
        self.records: dict[str, StoredToken] = {}

    def load(self, reference: str) -> StoredToken | None:
        return self.records.get(reference)

    def store(self, reference: str, token: StoredToken) -> None:
        self.records[reference] = token

    def delete(self, reference: str) -> None:
        self.records.pop(reference, None)


def _account_binding(account_id: str, owner_id: str) -> AccountBinding:
    return AccountBinding(
        account_id=account_id,
        owner_id=owner_id,
        provider="google",
        issuer="https://accounts.google.com",
        subject=f"sub-{account_id}",
        tenant_hint="tenant-a",
        display_email="user@example.com",
        alias=f"Alias {account_id}",
        granted_scopes=("https://www.googleapis.com/auth/gmail.readonly",),
        local_tool_grants=("mail.draft.create",),
        credential_ref=f"keyring://yantra-accounts/{account_id}",
    )


def test_account_select_and_write_resolution_never_cross_owners() -> None:
    registry = AccountRegistry(_FakeVault(), clock=lambda: NOW)
    registry.connect(_account_binding("acct-1", "owner-1"))
    registry.set_default("owner-1", "agent-1", "acct-1")

    with pytest.raises(AccountNotFoundError):
        registry.select("owner-2", "acct-1")
    with pytest.raises(AccountNotFoundError):
        registry.resolve_for_write("owner-2", "agent-1", "acct-1")
    assert registry.list_for_owner("owner-2") == ()
    assert [binding.account_id for binding in registry.list_for_owner("owner-1")] == ["acct-1"]


# ---------------------------------------------------------------------------
# Inspector
# ---------------------------------------------------------------------------


class _ForeignInspectorClient:
    async def events_page(self, *args: object, **kwargs: object) -> dict[str, object]:
        raise ServiceAuthorizationError("session is not available for this principal")

    async def run_status(self, *args: object, **kwargs: object) -> dict[str, object]:
        raise ServiceAuthorizationError("session is not available for this principal")


async def _inspector_request(port: int, path: str, token: str) -> int:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    request = (
        f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {token}\r\n\r\n"
    ).encode("ascii")
    writer.write(request)
    await writer.drain()
    data = await reader.read()
    writer.close()
    await writer.wait_closed()
    head = data.split(b"\r\n\r\n", 1)[0].decode("latin-1")
    return int(head.split("\r\n", 1)[0].split(" ")[1])


async def test_inspector_maps_cross_owner_read_to_forbidden() -> None:
    session_id = str(uuid4())
    run_id = str(uuid4())
    server = InspectorServer(
        _ForeignInspectorClient(),  # type: ignore[arg-type]
        session_id=session_id,
        run_id=run_id,
        port=0,
    )
    await server.start()
    try:
        status = await _inspector_request(
            server.bound_port,
            f"/api/runs/{session_id}/{run_id}/timeline",
            server.token,
        )
        assert status == 403
    finally:
        await server.close()


# ---------------------------------------------------------------------------
# Runtime service
# ---------------------------------------------------------------------------


def _runtime_principal() -> Principal:
    owner_id = uuid4()
    return Principal(
        owner_id=owner_id,
        tenant_id=owner_id,
        instance_id=uuid4(),
        channel="test",
        policy_ref="test:none",
        trust_level=TrustLevel.STANDARD,
    )


def _offline_engine(principal: Principal) -> AgentExecutionEngine:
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
    return AgentExecutionEngine(gateway, tools, principal=principal)


async def test_runtime_service_refuses_foreign_principal_session_and_run(
    tmp_path: Any,
) -> None:
    principal = _runtime_principal()
    foreign = _runtime_principal()
    engine = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)
    state_dir = tmp_path / "state"
    lock = InstanceLock(state_dir / "runtime.lock")
    lock.acquire()
    try:
        config = RuntimeConfig(
            storage=storage,
            principal=principal,
            engine=engine,
            poll_interval_seconds=0.01,
        )
        async with YantraRuntime(config) as runtime:
            session = await runtime.sessions.create(principal=principal)
            run_config = AgentRunConfig(
                model="offline-demo/calculator",
                messages=(
                    Message(
                        role=MessageRole.USER,
                        content=(TextContent(text="Calculate 12 + 8."),),
                    ),
                ),
                max_steps=3,
                max_tool_calls=1,
                timeout_seconds=5,
                tool_names=("calculator.add",),
                session_id=session.session_id,
            )
            handle = await runtime.start(
                agent=run_config,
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


# ---------------------------------------------------------------------------
# Distributed coordinator
# ---------------------------------------------------------------------------


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


async def _enroll(coordinator: Coordinator, *, owner_id: UUID) -> Any:
    worker_id = uuid4()
    scopes = frozenset({CLAIM_SCOPE, HEARTBEAT_SCOPE, EFFECT_SCOPE, SETTLE_SCOPE})
    return await coordinator.enroll(
        EnrollmentRequest(
            identity=WorkerIdentity(worker_id=worker_id, owner_id=owner_id, name="worker"),
            manifest=CapabilityManifest(
                capabilities=frozenset({"cpu"}),
                tools=frozenset({"search"}),
                verified=True,
            ),
            limits=WorkerLimits(
                capacity=ResourceVector(worker_slots=4, cpu_millicores=4000),
                max_concurrent_tasks=1,
            ),
            credential=CredentialRef(uri=f"vault://workers/{worker_id}/credential", scopes=scopes),
            approved_by_owner=True,
        )
    )


def _task(clock: _FakeClock, *, owner_id: UUID) -> TaskDefinition:
    return TaskDefinition(
        owner_id=owner_id,
        run_id=uuid4(),
        task_id=uuid4(),
        definition_digest="sha256:" + "0" * 64,
        allowed_tools=frozenset({"search"}),
        resource_reservation=ResourceVector(worker_slots=1, cpu_millicores=500),
        deadline=clock.now + 120.0,
        policy_epoch=3,
        required_capabilities=frozenset({"cpu"}),
    )


async def test_distributed_worker_cannot_claim_another_owners_task() -> None:
    clock = _FakeClock()
    coordinator = Coordinator(InMemoryLeaseStore(), clock=clock)
    owner_a = uuid4()
    owner_b = uuid4()
    worker = await _enroll(coordinator, owner_id=owner_a)
    task = _task(clock, owner_id=owner_b)
    await coordinator.register_task(task)
    cast_credential = worker.credential_id
    with pytest.raises(Exception) as excinfo:
        await coordinator.claim_task(
            task.task_id,
            worker_id=worker.worker_id,
            credential_id=cast_credential,
        )
    assert "owner" in str(excinfo.value)
