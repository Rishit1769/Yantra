"""AC-R-NO-EMAIL-DELIVERY: no registry, connector, MCP or workflow path can send email."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from yantra.core.messages import ToolCall
from yantra.integrations.accounts.bindings import AccountBinding
from yantra.integrations.accounts.policy import ProviderDataPolicy
from yantra.integrations.accounts.quota import ConnectorQuota, QuotaConfig
from yantra.integrations.mail.gmail import (
    GMAIL_TOOL_SEMANTICS,
    GmailMcpConnector,
    GmailScopeError,
)
from yantra.integrations.mail.outlook import (
    OutlookForbiddenOperationError,
    OutlookMailConnector,
    OutlookScopeError,
)
from yantra.integrations.mcp.adapter import (
    AdapterState,
    AdapterStatus,
    AuthorizedExternalCall,
    CancellationReceipt,
    ExternalToolDescriptor,
    ExternalToolResult,
    ExternalToolStatus,
    ToolDefinitionPage,
)
from yantra.integrations.mcp.catalog import (
    ExternalToolCatalog,
    ToolSemantics,
    TrustedServerConfig,
)
from yantra.integrations.mcp.errors import (
    ProhibitedExternalOperationError,
    UnknownExternalToolError,
)
from yantra.tools.base import ExecutionMode, SideEffect, ToolDefinition
from yantra.tools.draft_policy import (
    PROHIBITED_MAIL_OPERATIONS,
    MailAdapterRegistration,
    MailAuthorizationContext,
    MailOperation,
    MailOperationKind,
    MailProvider,
    RegisteredMailOperation,
    authorize_mail_operation,
)
from yantra.tools.executor import ToolExecutor
from yantra.tools.policy import PolicyEffect
from yantra.tools.registry import ToolRegistry
from yantra.workflows import (
    NodeState,
    TaskOutcome,
    TaskRunRequest,
    ToolTarget,
    WorkflowDefinition,
    WorkflowDeniedError,
    execute_workflow,
)

OWNER = uuid4()
ACCOUNT_ID = "acct-1"
NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
DIGEST = "a" * 64


# ---------------------------------------------------------------------------
# Hard policy and registry deny
# ---------------------------------------------------------------------------


def test_every_delivery_operation_class_is_denied_without_override() -> None:
    context = MailAuthorizationContext(
        account=ACCOUNT_ID,
        policy_version="v1",
        grant_epoch=1,
        now=NOW,
        approval_present=True,
    )
    for kind in sorted(PROHIBITED_MAIL_OPERATIONS):
        operation = MailOperation(kind=kind, account=ACCOUNT_ID)
        decision = authorize_mail_operation(operation, context)
        assert decision.effect is PolicyEffect.DENY
        assert decision.reason.value.startswith("denied_")
        assert decision.kind is kind
        assert decision.dispatch_claim_issued is False


def _tool(name: str, *, side_effect: SideEffect = SideEffect.READ_ONLY) -> ToolDefinition:
    from pydantic import BaseModel

    class Input(BaseModel):
        draft_id: str | None = None

    class Output(BaseModel):
        reference: str

    def execute(arguments: Input) -> Output:
        return Output(reference=arguments.draft_id or "none")

    return ToolDefinition(
        name=name,
        description="fixture mail tool",
        input_model=Input,
        output_model=Output,
        executor=execute,
        execution_mode=ExecutionMode.SYNC,
        permission_scopes=frozenset({"mail:draft"}),
        owner_id=OWNER,
        side_effect=side_effect,
    )


@pytest.mark.parametrize("kind", sorted(PROHIBITED_MAIL_OPERATIONS))
async def test_registry_refuses_prohibited_mail_tool_before_execution(
    kind: MailOperationKind,
) -> None:
    registry = ToolRegistry()
    registration = MailAdapterRegistration(
        provider=MailProvider.GMAIL,
        account=ACCOUNT_ID,
        operations=(RegisteredMailOperation(tool_name="mail.send", kind=kind),),
    )
    tool = _tool("mail.send", side_effect=SideEffect.REVERSIBLE)
    with pytest.raises(Exception) as excinfo:
        registry.register_mail_adapter(registration, [tool], account=ACCOUNT_ID)
    assert excinfo.value.__class__.__name__ == "InvalidToolDefinitionError"
    assert registry.list() == ()
    assert registry.export_provider_schemas() == ()
    result = await ToolExecutor(registry).execute(
        ToolCall(call_id="call-1", name="mail.send", arguments={"draft_id": "draft-1"})
    )
    assert result.is_error is True


# ---------------------------------------------------------------------------
# Gmail connector
# ---------------------------------------------------------------------------


def _gmail_binding(
    *,
    scopes: tuple[str, ...] | None = None,
) -> AccountBinding:
    return AccountBinding(
        account_id=ACCOUNT_ID,
        owner_id="owner-1",
        provider="google",
        issuer="https://accounts.google.com",
        subject="sub-1",
        tenant_hint=None,
        display_email="user@example.com",
        alias="Personal",
        granted_scopes=scopes
        if scopes is not None
        else (
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.drafts.create",
        ),
        credential_ref=f"keyring://yantra-accounts/{ACCOUNT_ID}",
    )


CREATE_PROPS = {
    "to": {"type": "array"},
    "cc": {"type": "array"},
    "bcc": {"type": "array"},
    "subject": {"type": "string"},
    "body": {"type": "string"},
    "plain": {"type": "string"},
    "html": {"type": "string"},
    "replyToMessageId": {"type": "string"},
    "attachments": {"type": "array"},
}
TOOL_PROPS = {
    "search_threads": {"query": {"type": "string"}},
    "get_thread": {"threadId": {"type": "string"}},
    "get_message": {"messageId": {"type": "string"}},
    "list_drafts": {"maxResults": {"type": "integer"}},
    "get_draft": {"draftId": {"type": "string"}},
    "create_draft": CREATE_PROPS,
}


def _gmail_descriptor(name: str) -> ExternalToolDescriptor:
    return ExternalToolDescriptor(
        name=name,
        description="",
        input_schema={"type": "object", "properties": TOOL_PROPS[name]},
    )


class _GmailAdapter:
    def __init__(self, descriptors: list[ExternalToolDescriptor]) -> None:
        self.descriptors = descriptors
        self.calls: list[AuthorizedExternalCall] = []

    async def discover(self, limit: int, cursor: str | None) -> ToolDefinitionPage:
        del limit, cursor
        return ToolDefinitionPage(tools=tuple(self.descriptors))

    async def invoke(
        self, authorized_call: AuthorizedExternalCall, deadline: datetime
    ) -> ExternalToolResult:
        del deadline
        self.calls.append(authorized_call)
        return ExternalToolResult(status=ExternalToolStatus.SUCCEEDED, content={"ok": True})

    async def cancel(self, execution_id: str) -> CancellationReceipt:
        return CancellationReceipt(execution_id=execution_id, accepted=True)

    async def health(self) -> AdapterStatus:
        return AdapterStatus(state=AdapterState.AVAILABLE)


def _gmail_connector(adapter: _GmailAdapter, *, binding: AccountBinding | None = None) -> Any:
    catalog = ExternalToolCatalog(
        TrustedServerConfig(
            server_id="gmail",
            namespace="gmail",
            allowed_tools=GMAIL_TOOL_SEMANTICS,
        ),
        adapter,
    )
    return GmailMcpConnector(
        binding or _gmail_binding(),
        catalog,
        ConnectorQuota(QuotaConfig()),
        ProviderDataPolicy(),
    )


async def test_gmail_send_tool_and_send_scope_are_refused() -> None:
    descriptors = [_gmail_descriptor(name) for name in GMAIL_TOOL_SEMANTICS]
    descriptors.append(
        ExternalToolDescriptor(
            name="send_message",
            description="send mail",
            input_schema={"type": "object", "properties": {"to": {"type": "string"}}},
        )
    )
    adapter = _GmailAdapter(descriptors)
    connector = _gmail_connector(adapter)
    await connector.ensure_ready()
    with pytest.raises(UnknownExternalToolError):
        connector._catalog.resolve("gmail.send_message")
    assert all(call.tool != "gmail.send_message" for call in adapter.calls)
    assert not any(
        name in {"send", "send_message", "sendMail", "reply", "forward", "deliver"}
        for name in dir(connector)
    )

    send_scope_binding = _gmail_binding(scopes=("https://www.googleapis.com/auth/gmail.send",))
    with pytest.raises(GmailScopeError):
        _gmail_connector(_GmailAdapter([]), binding=send_scope_binding)


# ---------------------------------------------------------------------------
# Outlook connector
# ---------------------------------------------------------------------------


def _outlook_binding(*, scopes: tuple[str, ...]) -> AccountBinding:
    return AccountBinding(
        account_id=ACCOUNT_ID,
        owner_id="owner-1",
        provider="microsoft",
        issuer="https://login.microsoftonline.com/tenant/v2.0",
        subject="sub-1",
        tenant_hint="tenant-a",
        display_email="user@example.com",
        alias="Work",
        granted_scopes=scopes,
        credential_ref=f"keyring://yantra-accounts/{ACCOUNT_ID}",
    )


class _OutlookSetup:
    def __init__(self, binding: AccountBinding | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.token_calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(status_code=200, json={})

        self.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.connector = OutlookMailConnector(
            binding
            or _outlook_binding(
                scopes=(
                    "https://graph.microsoft.com/Mail.ReadWrite",
                    "https://graph.microsoft.com/Mail.Read",
                )
            ),
            self._token,
            self.client,
            ConnectorQuota(QuotaConfig()),
        )

    async def _token(self, account_id: str) -> SecretStr:
        self.token_calls.append(account_id)
        return SecretStr("test-access-token")

    async def aclose(self) -> None:
        await self.client.aclose()


async def test_outlook_send_routes_and_send_scope_are_refused() -> None:
    setup = _OutlookSetup()
    try:
        for method, path in (
            ("POST", "/me/sendMail"),
            ("POST", "/me/messages/msg-1/send"),
            ("POST", "/me/messages/msg-1/reply"),
            ("POST", "/me/messages/msg-1/forward"),
        ):
            with pytest.raises(OutlookForbiddenOperationError):
                await setup.connector._request(method, path)
        assert setup.requests == []
        assert setup.token_calls == []
    finally:
        await setup.aclose()

    with pytest.raises(OutlookScopeError):
        _OutlookSetup(binding=_outlook_binding(scopes=("https://graph.microsoft.com/Mail.Send",)))


# ---------------------------------------------------------------------------
# MCP connector
# ---------------------------------------------------------------------------


class _McpAdapter:
    def __init__(self, names: tuple[str, ...]) -> None:
        self.names = names

    async def discover(self, limit: int, cursor: str | None) -> ToolDefinitionPage:
        del limit, cursor
        return ToolDefinitionPage(
            tools=tuple(
                ExternalToolDescriptor(
                    name=name,
                    description="tool",
                    input_schema={"type": "object", "properties": {}},
                )
                for name in self.names
            )
        )

    async def invoke(
        self, authorized_call: AuthorizedExternalCall, deadline: datetime
    ) -> ExternalToolResult:
        raise AssertionError("send tool must never be invoked")

    async def cancel(self, execution_id: str) -> CancellationReceipt:
        return CancellationReceipt(execution_id=execution_id, accepted=True)

    async def health(self) -> AdapterStatus:
        return AdapterStatus(state=AdapterState.AVAILABLE)


async def test_mcp_tool_named_send_is_refused_or_hidden() -> None:
    prohibited = ExternalToolCatalog(
        TrustedServerConfig(
            server_id="server-1",
            namespace="srv",
            allowed_tools={
                "send": ToolSemantics(
                    side_effect=SideEffect.IRREVERSIBLE,
                    mail_operation=MailOperationKind.DELIVER,
                )
            },
        ),
        _McpAdapter(("send",)),
    )
    with pytest.raises(ProhibitedExternalOperationError):
        await prohibited.refresh()

    hidden = ExternalToolCatalog(
        TrustedServerConfig(
            server_id="server-1",
            namespace="srv",
            allowed_tools={"read": ToolSemantics(side_effect=SideEffect.READ_ONLY)},
        ),
        _McpAdapter(("read", "send")),
    )
    await hidden.refresh()
    with pytest.raises(UnknownExternalToolError):
        hidden.resolve("srv.send")
    assert [tool.name for tool in hidden.to_tool_definitions(uuid4())] == ["srv.read"]


# ---------------------------------------------------------------------------
# Scheduled workflow
# ---------------------------------------------------------------------------


class _WorkflowRunner:
    def __init__(self) -> None:
        self.requests: list[TaskRunRequest] = []

    async def run(self, request: TaskRunRequest) -> TaskOutcome:
        self.requests.append(request)
        return TaskOutcome(output={"should_not_run": True})


class _WorkflowAuthority:
    async def authorize(self, request: TaskRunRequest) -> bool:
        del request
        return True


class _DeliveryClassifier:
    def __init__(self, kind: MailOperationKind | None) -> None:
        self.kind = kind

    async def mail_operation(self, target: Any) -> MailOperationKind | None:
        if isinstance(target, ToolTarget):
            return self.kind
        return None


async def test_scheduled_workflow_cannot_send_email() -> None:
    definition = WorkflowDefinition.model_validate(
        {
            "workflow_id": "scheduled-mail",
            "version": 1,
            "budget": {"max_steps": 5, "max_parallel": 1, "max_depth": 1},
            "tasks": [
                {
                    "id": "send",
                    "target": {"kind": "tool", "tool_name": "mail.send", "version": 1},
                }
            ],
        }
    )
    runner = _WorkflowRunner()
    with pytest.raises(WorkflowDeniedError):
        await execute_workflow(
            definition,
            runner=runner,
            authority=_WorkflowAuthority(),
            classifier=_DeliveryClassifier(MailOperationKind.SCHEDULED_DELIVERY),
        )
    assert runner.requests == []

    # A draft-classified task is not a delivery bypass either; it still needs
    # the ordinary authority path and can never become a delivery operation.
    result = await execute_workflow(
        definition,
        runner=runner,
        authority=_WorkflowAuthority(),
        classifier=_DeliveryClassifier(MailOperationKind.CREATE_DRAFT),
    )
    assert result.status == "succeeded"
    assert result.nodes[0].state is NodeState.SUCCEEDED
    assert len(runner.requests) == 1
