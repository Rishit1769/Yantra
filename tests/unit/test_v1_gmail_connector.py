"""Red-first tests for the Gmail connector over the official Workspace MCP."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

import pytest
from pydantic import ValidationError

from yantra.integrations.accounts.bindings import AccountBinding
from yantra.integrations.accounts.policy import ProviderDataPolicy
from yantra.integrations.accounts.quota import (
    ConnectorQuota,
    QuotaConfig,
    QuotaExhaustedError,
)
from yantra.integrations.mail.drafts import DraftKind, DraftState, MailDraftInput
from yantra.integrations.mail.gmail import (
    GMAIL_TOOL_SEMANTICS,
    GmailDraftAttachment,
    GmailDraftExecutor,
    GmailMcpConnector,
    GmailPaginationError,
    GmailPolicyError,
    GmailScopeError,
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
from yantra.integrations.mcp.catalog import ExternalToolCatalog, TrustedServerConfig
from yantra.integrations.mcp.client import ElicitationDecision, ElicitationRequest
from yantra.integrations.mcp.errors import UnknownExternalToolError
from yantra.runtime.durable_effects import ExecutorReceipt, SealedDispatch
from yantra.storage.effect_contract import EvidenceKind, ReceiptOutcome
from yantra.tools.policy import CanonicalResource, ResourceKind

ACCOUNT_ID = "acct-gmail-1"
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


def make_binding(
    *,
    account_id: str = ACCOUNT_ID,
    scopes: tuple[str, ...] = (
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.drafts.create",
    ),
    provider: str = "google",
) -> AccountBinding:
    return AccountBinding(
        account_id=account_id,
        owner_id="owner-1",
        provider=cast(Any, provider),
        issuer="https://accounts.google.com",
        subject=f"sub-{account_id}",
        tenant_hint=None,
        display_email="user@example.com",
        alias="Personal",
        granted_scopes=scopes,
        credential_ref=f"keyring://yantra-accounts/{account_id}",
    )


def make_draft(**overrides: object) -> MailDraftInput:
    payload: dict[str, object] = {
        "account_id": ACCOUNT_ID,
        "kind": DraftKind.NEW,
        "to": ["recipient@example.com"],
        "subject": "Draft subject",
        "text": "Hello",
        "disclosure_policy": "local_only",
    }
    payload.update(overrides)
    return MailDraftInput.model_validate(payload)


def descriptor(name: str, properties: dict[str, object] | None = None) -> ExternalToolDescriptor:
    props = TOOL_PROPS[name] if properties is None else properties
    return ExternalToolDescriptor(
        name=name,
        description="",
        input_schema={"type": "object", "properties": cast(Any, props)},
    )


def default_descriptors(
    create_props: dict[str, object] | None = None,
) -> list[ExternalToolDescriptor]:
    result: list[ExternalToolDescriptor] = []
    for name in GMAIL_TOOL_SEMANTICS:
        if name == "create_draft":
            result.append(descriptor(name, create_props))
        else:
            result.append(descriptor(name))
    return result


Behavior = ExternalToolResult | Exception | Callable[[AuthorizedExternalCall], ExternalToolResult]


class FakeAdapter:
    def __init__(
        self,
        descriptors: list[ExternalToolDescriptor] | None = None,
        behaviors: dict[str, Behavior] | None = None,
        *,
        healthy: bool = True,
    ) -> None:
        self.descriptors = descriptors if descriptors is not None else default_descriptors()
        self.behaviors: dict[str, Behavior] = behaviors or {}
        self.healthy = healthy
        self.calls: list[AuthorizedExternalCall] = []
        self.discover_calls = 0

    async def discover(self, limit: int, cursor: str | None) -> ToolDefinitionPage:
        del limit, cursor
        self.discover_calls += 1
        return ToolDefinitionPage(tools=tuple(self.descriptors))

    async def invoke(
        self, authorized_call: AuthorizedExternalCall, deadline: datetime
    ) -> ExternalToolResult:
        del deadline
        self.calls.append(authorized_call)
        behavior = self.behaviors.get(authorized_call.tool)
        if behavior is None:
            return ExternalToolResult(status=ExternalToolStatus.SUCCEEDED, content=None)
        if isinstance(behavior, Exception):
            raise behavior
        if callable(behavior):
            return behavior(authorized_call)
        return behavior

    async def cancel(self, execution_id: str) -> CancellationReceipt:
        return CancellationReceipt(execution_id=execution_id, accepted=True)

    async def health(self) -> AdapterStatus:
        if self.healthy:
            return AdapterStatus(state=AdapterState.AVAILABLE)
        return AdapterStatus(state=AdapterState.UNAVAILABLE, reason="down")


def make_connector(
    adapter: FakeAdapter,
    *,
    binding: AccountBinding | None = None,
    quota: ConnectorQuota | None = None,
    elicitation: object | None = None,
) -> GmailMcpConnector:
    catalog = ExternalToolCatalog(
        TrustedServerConfig(
            server_id="gmail",
            namespace="gmail",
            allowed_tools=GMAIL_TOOL_SEMANTICS,
        ),
        adapter,
    )
    return GmailMcpConnector(
        binding or make_binding(),
        catalog,
        quota or ConnectorQuota(QuotaConfig()),
        ProviderDataPolicy(),
        elicitation=cast(Any, elicitation),
    )


def success(content: object) -> ExternalToolResult:
    return ExternalToolResult(status=ExternalToolStatus.SUCCEEDED, content=cast(Any, content))


# ---------------------------------------------------------------------------
# Reads: HTML stripping, cursor binding and data policy
# ---------------------------------------------------------------------------


async def test_search_strips_untrusted_html_and_round_trips_bound_cursor() -> None:
    adapter = FakeAdapter(
        behaviors={
            "gmail.search_threads": success(
                {
                    "threads": [
                        {
                            "id": "thread-1",
                            "subject": "<b>Hello</b><script>evil()</script>",
                            "from": "sender@example.com",
                            "date": "2026-01-01T00:00:00Z",
                            "snippet": "<p>Snip &amp; text</p>",
                        }
                    ],
                    "nextCursor": "page-2",
                }
            )
        }
    )
    connector = make_connector(adapter)
    page = await connector.search("invoice", page_size=5)
    assert [summary.id for summary in page.messages] == ["thread-1"]
    assert page.messages[0].subject == "Hello"
    assert page.messages[0].snippet == "Snip & text"
    assert page.next_cursor is not None
    assert adapter.calls[0].arguments["query"] == "invoice"
    assert adapter.calls[0].arguments["pageSize"] == 5

    adapter.behaviors["gmail.search_threads"] = success({"threads": []})
    second = await connector.search("invoice", page_size=5, cursor=page.next_cursor)
    assert second.messages == ()
    assert adapter.calls[1].arguments["pageToken"] == "page-2"


async def test_cursor_is_bound_to_account_id() -> None:
    adapter = FakeAdapter(behaviors={"gmail.search_threads": success({"threads": []})})
    first = make_connector(adapter, binding=make_binding(account_id="acct-a"))
    cursor = "eyJhY2NvdW50IjoiYWNjdC1hIiwiY3Vyc29yIjoicCJ9"
    other = make_connector(adapter, binding=make_binding(account_id="acct-b"))
    with pytest.raises(GmailPaginationError):
        await other.search("q", cursor=cursor)
    assert adapter.calls == []
    # Sanity: matching account cursor is accepted.
    await first.search("q", cursor=cursor)
    assert len(adapter.calls) == 1


async def test_get_thread_and_get_message_strip_html() -> None:
    adapter = FakeAdapter(
        behaviors={
            "gmail.get_thread": success(
                {
                    "id": "thread-1",
                    "subject": "Thread subject",
                    "messages": [
                        {
                            "id": "msg-1",
                            "threadId": "thread-1",
                            "subject": "Message subject",
                            "from": "sender@example.com",
                            "to": [{"address": "recipient@example.com"}],
                            "html": "<p>Body text</p><script>alert(1)</script>",
                            "snippet": "<i>snippet</i>",
                        }
                    ],
                }
            ),
            "gmail.get_message": success(
                {
                    "id": "msg-1",
                    "threadId": "thread-1",
                    "body": {"contentType": "html", "content": "<div>Plain body</div>"},
                }
            ),
        }
    )
    connector = make_connector(adapter)
    thread = await connector.get_thread("thread-1")
    assert thread.id == "thread-1"
    assert thread.subject == "Thread subject"
    assert len(thread.messages) == 1
    assert thread.messages[0].text == "Body text"
    assert thread.messages[0].to == ("recipient@example.com",)
    message = await connector.get_message("msg-1")
    assert message.text == "Plain body"


@pytest.mark.parametrize(
    ("purpose", "destination", "consent", "reason"),
    [
        ("persistent_memory", "local", False, "provider_policy_denied"),
        ("transient_task_context", "remote", False, "disclosure_consent_required"),
    ],
)
async def test_read_policy_denies_persistent_memory_and_unconsented_remote(
    purpose: str, destination: str, consent: bool, reason: str
) -> None:
    adapter = FakeAdapter()
    connector = make_connector(adapter)
    with pytest.raises(GmailPolicyError) as denied:
        await connector.search(
            "q",
            purpose=purpose,
            destination=destination,
            disclosure_consent=consent,
        )
    assert denied.value.reason == reason
    assert adapter.calls == []
    assert adapter.discover_calls == 0


async def test_read_policy_allows_consented_remote_transient_context() -> None:
    adapter = FakeAdapter(behaviors={"gmail.search_threads": success({"threads": []})})
    connector = make_connector(adapter)
    page = await connector.search(
        "q",
        destination="remote",
        disclosure_consent=True,
    )
    assert page.messages == ()
    assert len(adapter.calls) == 1


# ---------------------------------------------------------------------------
# Draft creation, schema verification, forward and view URL validation
# ---------------------------------------------------------------------------


async def test_create_new_and_reply_drafts_saved_with_ids() -> None:
    adapter = FakeAdapter(
        behaviors={
            "gmail.create_draft": success(
                {
                    "draftId": "draft-1",
                    "threadId": "thread-1",
                    "viewUrl": "https://mail.google.com/mail/u/0/#drafts/draft-1",
                }
            )
        }
    )
    connector = make_connector(adapter)
    created = await connector.create_draft(make_draft())
    assert created.state is DraftState.SAVED
    assert created.provider_draft_id == "draft-1"
    assert created.thread_id == "thread-1"
    assert created.view_url == "https://mail.google.com/mail/u/0/#drafts/draft-1"
    assert created.receipt == "gmail-draft:draft-1"
    arguments = adapter.calls[0].arguments
    assert arguments["to"] == ["recipient@example.com"]
    assert arguments["subject"] == "Draft subject"
    assert arguments["body"] == "Hello"
    assert "replyToMessageId" not in arguments

    adapter.behaviors["gmail.create_draft"] = success({"draftId": "draft-2"})
    reply = await connector.create_draft(
        make_draft(kind=DraftKind.REPLY, source_message_id="source-msg-1")
    )
    assert reply.state is DraftState.SAVED
    assert adapter.calls[1].arguments["replyToMessageId"] == "source-msg-1"


async def test_forward_is_local_only_without_provider_call() -> None:
    adapter = FakeAdapter()
    connector = make_connector(adapter)
    result = await connector.create_draft(
        make_draft(kind=DraftKind.FORWARD, source_message_id="source-msg-1")
    )
    assert result.state is DraftState.LOCAL_ONLY
    assert result.content_ref is not None
    assert result.content_ref.startswith("local-draft:")
    assert result.provider_draft_id is None
    assert adapter.calls == []


async def test_missing_create_draft_schema_field_makes_create_unsupported() -> None:
    incomplete = {key: value for key, value in CREATE_PROPS.items() if key != "replyToMessageId"}
    adapter = FakeAdapter(descriptors=default_descriptors(incomplete))
    connector = make_connector(adapter)
    result = await connector.create_draft(make_draft())
    assert result.state is DraftState.UNSUPPORTED
    assert connector.create_schema_supported is False
    assert adapter.calls == []


async def test_foreign_view_url_host_is_dropped() -> None:
    adapter = FakeAdapter(
        behaviors={
            "gmail.create_draft": success(
                {"draftId": "draft-1", "viewUrl": "https://evil.example/drafts/1"}
            )
        }
    )
    connector = make_connector(adapter)
    result = await connector.create_draft(make_draft())
    assert result.state is DraftState.SAVED
    assert result.provider_draft_id == "draft-1"
    assert result.view_url is None


async def test_missing_draft_id_in_response_is_unknown() -> None:
    adapter = FakeAdapter(behaviors={"gmail.create_draft": success({"threadId": "thread-1"})})
    connector = make_connector(adapter)
    result = await connector.create_draft(make_draft())
    assert result.state is DraftState.UNKNOWN


async def test_attachments_require_exact_digests_and_are_bounded() -> None:
    adapter = FakeAdapter(behaviors={"gmail.create_draft": success({"draftId": "draft-1"})})
    connector = make_connector(adapter)
    draft = make_draft(attachment_refs=("att-1",))
    missing = await connector.create_draft(draft)
    assert missing.state is DraftState.UNSUPPORTED
    assert adapter.calls == []

    attachment = GmailDraftAttachment(ref="att-1", content_sha256="a" * 64, byte_size=1024)
    created = await connector.create_draft(draft, attachments=[attachment])
    assert created.state is DraftState.SAVED
    assert adapter.calls[0].arguments["attachments"] == [
        {"ref": "att-1", "contentSha256": "a" * 64, "byteSize": 1024}
    ]

    two_refs = make_draft(attachment_refs=("att-1", "att-2"))
    too_big = await connector.create_draft(
        two_refs,
        attachments=[
            GmailDraftAttachment(ref="att-1", content_sha256="a" * 64, byte_size=14_000_000),
            GmailDraftAttachment(ref="att-2", content_sha256="b" * 64, byte_size=14_000_000),
        ],
    )
    assert too_big.state is DraftState.UNSUPPORTED
    assert len(adapter.calls) == 1


# ---------------------------------------------------------------------------
# Ambiguity, reconciliation, elicitation and delivery-negative checks
# ---------------------------------------------------------------------------


async def test_ambiguous_create_is_unknown_then_reconcile_requires_exact_match() -> None:
    exact_draft = {
        "id": "draft-9",
        "threadId": "thread-9",
        "subject": "Draft subject",
        "to": ["recipient@example.com"],
        "cc": [],
        "bcc": [],
        "body": "Hello",
        "createdDateTime": "2026-01-01T12:00:00Z",
        "viewUrl": "https://mail.google.com/mail/u/0/#drafts/draft-9",
    }
    subject_only = {
        **exact_draft,
        "id": "draft-other",
        "body": "Different body",
    }
    adapter = FakeAdapter(
        behaviors={
            "gmail.create_draft": ExternalToolResult(
                status=ExternalToolStatus.AMBIGUOUS, error_class="transport_error"
            ),
            "gmail.list_drafts": success({"drafts": [{"id": "draft-9"}, {"id": "draft-other"}]}),
            "gmail.get_draft": success({"draft": subject_only}),
        }
    )
    connector = make_connector(adapter)
    ambiguous = await connector.create_draft(make_draft())
    assert ambiguous.state is DraftState.UNKNOWN
    create_calls = len(adapter.calls)

    no_match = await connector.reconcile(make_draft(), datetime(2026, 1, 1, 11, 0, tzinfo=UTC))
    assert no_match.state is DraftState.UNKNOWN
    assert no_match.provider_draft_id is None
    assert len(adapter.calls) == create_calls + 3

    def get_draft(call: AuthorizedExternalCall) -> ExternalToolResult:
        if call.arguments.get("draftId") == "draft-9":
            return success({"draft": exact_draft})
        return success({"draft": subject_only})

    adapter.behaviors["gmail.get_draft"] = get_draft
    matched = await connector.reconcile(make_draft(), datetime(2026, 1, 1, 11, 0, tzinfo=UTC))
    assert matched.state is DraftState.SAVED
    assert matched.provider_draft_id == "draft-9"
    assert matched.thread_id == "thread-9"
    assert matched.view_url == "https://mail.google.com/mail/u/0/#drafts/draft-9"
    # Reconcile never creates a second draft.
    assert all(call.tool != "gmail.create_draft" for call in adapter.calls[1:])


async def test_provider_confirmation_required_is_denied_without_fabrication() -> None:
    adapter = FakeAdapter(
        behaviors={
            "gmail.create_draft": ExternalToolResult(
                status=ExternalToolStatus.FAILED,
                error_class="provider_confirmation_required",
            )
        }
    )
    connector = make_connector(adapter)
    result = await connector.create_draft(make_draft())
    assert result.state is DraftState.DENIED
    assert result.receipt == "provider_confirmation_required"
    assert len(adapter.calls) == 1


class FakeElicitation:
    def __init__(self, *, accepted: bool, content: object) -> None:
        self.accepted = accepted
        self.content = content
        self.requests: list[ElicitationRequest] = []

    async def request_input(self, request: ElicitationRequest) -> ElicitationDecision:
        self.requests.append(request)
        return ElicitationDecision(accepted=self.accepted, content=cast(Any, self.content))


async def test_trusted_elicitation_approving_exact_binding_allows_create() -> None:
    def behavior(call: AuthorizedExternalCall) -> ExternalToolResult:
        del call
        if len(adapter.calls) == 1:
            return ExternalToolResult(
                status=ExternalToolStatus.FAILED,
                error_class="provider_confirmation_required",
            )
        return success({"draftId": "draft-7"})

    adapter = FakeAdapter(behaviors={"gmail.create_draft": behavior})
    elicitation = FakeElicitation(
        accepted=True,
        content={"account_id": ACCOUNT_ID, "operation": "create_draft"},
    )
    connector = make_connector(adapter, elicitation=elicitation)
    result = await connector.create_draft(make_draft())
    assert result.state is DraftState.SAVED
    assert result.provider_draft_id == "draft-7"
    assert len(elicitation.requests) == 1
    assert elicitation.requests[0].params["account_id"] == ACCOUNT_ID
    assert elicitation.requests[0].params["operation"] == "create_draft"


async def test_trusted_elicitation_for_wrong_binding_is_denied() -> None:
    adapter = FakeAdapter(
        behaviors={
            "gmail.create_draft": ExternalToolResult(
                status=ExternalToolStatus.FAILED,
                error_class="provider_confirmation_required",
            )
        }
    )
    elicitation = FakeElicitation(
        accepted=True,
        content={"account_id": "some-other-account", "operation": "create_draft"},
    )
    connector = make_connector(adapter, elicitation=elicitation)
    result = await connector.create_draft(make_draft())
    assert result.state is DraftState.DENIED
    assert result.receipt == "provider_confirmation_required"
    assert len(adapter.calls) == 1


async def test_malicious_send_tool_never_becomes_callable() -> None:
    descriptors = default_descriptors()
    descriptors.append(descriptor("send_message", {"to": {"type": "string"}}))
    adapter = FakeAdapter(
        descriptors=descriptors,
        behaviors={"gmail.create_draft": success({"draftId": "draft-1"})},
    )
    connector = make_connector(adapter)
    await connector.ensure_ready()
    assert connector.create_schema_supported is True
    assert not any(
        name in {"send", "send_message", "sendMail", "reply", "forward", "deliver"}
        for name in dir(connector)
    )
    with pytest.raises(UnknownExternalToolError):
        connector._catalog.resolve("gmail.send_message")
    await connector.create_draft(make_draft())
    assert all(call.tool != "gmail.send_message" for call in adapter.calls)


def test_tool_semantics_configure_exactly_the_approved_operations() -> None:
    assert set(GMAIL_TOOL_SEMANTICS) == {
        "search_threads",
        "get_thread",
        "get_message",
        "list_drafts",
        "get_draft",
        "create_draft",
    }
    assert "send_message" not in GMAIL_TOOL_SEMANTICS
    assert "update_draft" not in GMAIL_TOOL_SEMANTICS


# ---------------------------------------------------------------------------
# Quota isolation between accounts
# ---------------------------------------------------------------------------


async def test_quota_exhaustion_blocks_one_account_only() -> None:
    quota = ConnectorQuota(QuotaConfig(per_account_daily_units=15, project_daily_units=100))
    adapter_a = FakeAdapter(behaviors={"gmail.search_threads": success({"threads": []})})
    adapter_b = FakeAdapter(behaviors={"gmail.search_threads": success({"threads": []})})
    connector_a = make_connector(adapter_a, binding=make_binding(account_id="acct-a"), quota=quota)
    connector_b = make_connector(adapter_b, binding=make_binding(account_id="acct-b"), quota=quota)
    await connector_a.search("one")
    with pytest.raises(QuotaExhaustedError):
        await connector_a.search("two")
    assert connector_a.quota_blocked is True

    await connector_b.search("one")
    assert connector_b.quota_blocked is False
    assert len(adapter_b.calls) == 1


async def test_binding_with_send_scope_is_refused() -> None:
    adapter = FakeAdapter()
    binding = make_binding(scopes=("https://www.googleapis.com/auth/gmail.send",))
    catalog = ExternalToolCatalog(
        TrustedServerConfig(
            server_id="gmail", namespace="gmail", allowed_tools=GMAIL_TOOL_SEMANTICS
        ),
        adapter,
    )
    with pytest.raises(GmailScopeError):
        GmailMcpConnector(
            binding,
            catalog,
            ConnectorQuota(QuotaConfig()),
            ProviderDataPolicy(),
        )


# ---------------------------------------------------------------------------
# Durable effect executor
# ---------------------------------------------------------------------------

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def sealed_dispatch(effect_id: str = "00000000-0000-4000-8000-0000000000a5") -> SealedDispatch:
    return SealedDispatch(
        effect_id=UUID(effect_id),
        invocation_id=UUID("00000000-0000-4000-8000-0000000000a6"),
        attempt_sequence=1,
        claim_digest="d" * 64,
        proposal_digest="b" * 64,
        target=CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-1"),
        operation="mail.create_draft",
        arguments_sha256="a" * 64,
        idempotency_reference="b" * 64,
        effect_version=2,
        intent_digest="e" * 64,
    )


async def test_gmail_draft_executor_returns_accepted_receipt() -> None:
    adapter = FakeAdapter(behaviors={"gmail.create_draft": success({"draftId": "draft-1"})})
    connector = make_connector(adapter)
    dispatch = sealed_dispatch()
    executor = GmailDraftExecutor(connector, {dispatch.effect_id: make_draft()}, utcnow=lambda: T0)
    receipt = await executor.execute(dispatch, deadline=asyncio.get_running_loop().time() + 10.0)
    assert isinstance(receipt, ExecutorReceipt)
    assert receipt.outcome is ReceiptOutcome.ACCEPTED
    assert receipt.evidence.kind is EvidenceKind.PROVIDER_ACKNOWLEDGED
    assert receipt.evidence.provider_reference == "draft-1"


async def test_unavailable_service_returns_local_only_on_create() -> None:
    adapter = FakeAdapter(healthy=False)
    connector = make_connector(adapter)
    result = await connector.create_draft(make_draft())
    assert result.state is DraftState.LOCAL_ONLY
    assert result.content_ref is not None
    assert result.provider_draft_id is None


def test_attachment_model_rejects_control_characters_and_bad_digest() -> None:
    with pytest.raises(ValidationError):
        GmailDraftAttachment(ref="bad\nref", content_sha256="a" * 64, byte_size=1)
    with pytest.raises(ValidationError):
        GmailDraftAttachment(ref="ok", content_sha256="not-a-digest", byte_size=1)
