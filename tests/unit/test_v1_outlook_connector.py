"""Red-first tests for the Microsoft Graph Outlook mail connector (§19)."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from yantra.integrations.accounts.bindings import AccountBinding
from yantra.integrations.accounts.quota import (
    ConnectorQuota,
    QuotaConfig,
    QuotaExhaustedError,
)
from yantra.integrations.mail.drafts import (
    DraftKind,
    DraftState,
    MailDraftInput,
    MailDraftResult,
)
from yantra.integrations.mail.outlook import (
    OutlookDraftExecutor,
    OutlookForbiddenOperationError,
    OutlookMailConnector,
    OutlookPaginationError,
    OutlookScopeError,
    html_to_text,
)
from yantra.runtime.durable_effects import (
    DurableEffectCoordinator,
    DurableEffectStatus,
    SealedDispatch,
)
from yantra.storage.effect_contract import (
    ApprovalConsumption,
    ApprovalState,
    AttemptState,
    AuthorizeAttemptReceipt,
    AuthorizeAttemptRequest,
    DispatchClaim,
    DispatchClaimState,
    EffectAttempt,
    EffectBinding,
    EffectState,
    EvidenceKind,
    LeaseFence,
    LogicalEffect,
    OutboundIntent,
    ReceiptOutcome,
    RedeemClaimReceipt,
    RedeemClaimRequest,
    SettleAttemptReceipt,
    SettleAttemptRequest,
    UncertaintyReason,
)
from yantra.tools.policy import (
    CanonicalResource,
    EffectClass,
    ExactPolicyDecision,
    GrantProposal,
    PolicyEffect,
    PolicyReason,
    ResourceKind,
    proposal_digest,
)

READ_WRITE = "https://graph.microsoft.com/Mail.ReadWrite"
READ = "https://graph.microsoft.com/Mail.Read"
BASE = 1_700_006_400.0
ACCOUNT_ID = "acct-1"


class FakeClock:
    def __init__(self, now: float = BASE) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_binding(
    *,
    account_id: str = ACCOUNT_ID,
    scopes: tuple[str, ...] = (READ_WRITE, READ),
    provider: str = "microsoft",
) -> AccountBinding:
    return AccountBinding(
        account_id=account_id,
        owner_id="owner-1",
        provider=cast(Any, provider),
        issuer="https://login.microsoftonline.com/tenant/v2.0",
        subject="sub-1",
        tenant_hint="tenant-a",
        display_email="user@example.com",
        alias="Work",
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


def json_response(
    status: int, payload: object, headers: dict[str, str] | None = None
) -> httpx.Response:
    return httpx.Response(status_code=status, json=payload, headers=headers)


class Setup:
    def __init__(
        self,
        handler: Callable[[httpx.Request], httpx.Response],
        *,
        binding: AccountBinding | None = None,
        quota: ConnectorQuota | None = None,
    ) -> None:
        self.requests: list[httpx.Request] = []
        self.token_calls: list[str] = []
        self.binding = binding or make_binding()
        self.quota = quota or ConnectorQuota(QuotaConfig())

        def wrapped(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        self.client = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
        self.connector = OutlookMailConnector(
            self.binding,
            self._token,
            self.client,
            self.quota,
        )

    async def _token(self, account_id: str) -> SecretStr:
        self.token_calls.append(account_id)
        return SecretStr("test-access-token")

    async def __aenter__(self) -> Setup:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.client.aclose()


# ---------------------------------------------------------------------------
# Guard: delivery and unrelated mutations are refused before any request
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/me/sendMail"),
        ("POST", "/me/messages/msg-1/send"),
        ("POST", "/me/messages/msg-1/reply"),
        ("POST", "/me/messages/msg-1/replyAll"),
        ("POST", "/me/messages/msg-1/forward"),
        ("POST", "/me/messages/msg-1/move"),
        ("POST", "/me/messages/msg-1/copy"),
        ("DELETE", "/me/messages/msg-1"),
        ("PUT", "/me/messages/msg-1"),
    ],
)
async def test_delivery_and_mutation_routes_refused_before_any_http(method: str, path: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"transport must not be reached: {request.url}")

    async with Setup(handler) as env:
        with pytest.raises(OutlookForbiddenOperationError):
            await env.connector._request(method, path)
        assert env.requests == []
        assert env.token_calls == []


async def test_foreign_absolute_url_refused_before_any_http() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("transport must not be reached")

    async with Setup(handler) as env:
        with pytest.raises(OutlookForbiddenOperationError):
            await env.connector._request(
                "GET", "https://evil.example/v1.0/me/messages?$skiptoken=x"
            )
        assert env.requests == []


def test_binding_with_mail_send_scope_is_refused() -> None:
    quota = ConnectorQuota(QuotaConfig())
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: json_response(200, {}))
    )

    async def token_provider(account_id: str) -> SecretStr:
        del account_id
        return SecretStr("token")

    with pytest.raises(OutlookScopeError):
        OutlookMailConnector(
            make_binding(scopes=("https://graph.microsoft.com/Mail.Send",)),
            token_provider,
            client,
            quota,
        )
    with pytest.raises(OutlookScopeError):
        OutlookMailConnector(
            make_binding(scopes=("Mail.Send",)),
            token_provider,
            client,
            quota,
        )


# ---------------------------------------------------------------------------
# Search and pagination
# ---------------------------------------------------------------------------


async def test_search_pagination_with_same_origin_next_link() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "$skiptoken=page2" in str(request.url):
            return json_response(
                200,
                {
                    "value": [
                        {"id": "msg-2", "subject": "Second", "isDraft": False},
                    ]
                },
            )
        return json_response(
            200,
            {
                "value": [
                    {
                        "id": "msg-1",
                        "subject": "First",
                        "isDraft": False,
                        "from": {"emailAddress": {"address": "sender@example.com"}},
                    }
                ],
                "@odata.nextLink": (
                    "https://graph.microsoft.com/v1.0/me/messages?$skiptoken=page2"
                ),
            },
        )

    async with Setup(handler) as env:
        page = await env.connector.search("invoice", page_size=10)
        assert [message.id for message in page.messages] == ["msg-1"]
        assert page.messages[0].sender == "sender@example.com"
        assert page.next_cursor is not None
        first = env.requests[0]
        assert first.url.path == "/v1.0/me/messages"
        assert first.url.params["$top"] == "10"
        assert first.url.params["$search"] == '"invoice"'
        assert "$select" in first.url.params

        second = await env.connector.search("invoice", page_size=10, cursor=page.next_cursor)
        assert [message.id for message in second.messages] == ["msg-2"]
        assert second.next_cursor is None
        assert len(env.requests) == 2
        assert "$skiptoken=page2" in str(env.requests[1].url)


async def test_search_rejects_foreign_next_link_without_second_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return json_response(
            200,
            {
                "value": [{"id": "msg-1", "subject": "First", "isDraft": False}],
                "@odata.nextLink": "https://evil.example/v1.0/me/messages?$skiptoken=x",
            },
        )

    async with Setup(handler) as env:
        with pytest.raises(OutlookPaginationError):
            await env.connector.search("invoice")
        assert len(env.requests) == 1


async def test_cursor_is_bound_to_the_account_binding() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return json_response(200, {"value": []})

    async with Setup(handler, binding=make_binding(account_id=ACCOUNT_ID)) as env:
        page = await env.connector.search("q")
        assert page.next_cursor is None
        cursor_payload = (
            base64.urlsafe_b64encode(
                json.dumps(
                    {
                        "account": ACCOUNT_ID,
                        "url": "https://graph.microsoft.com/v1.0/me/messages?$skiptoken=p2",
                    }
                ).encode()
            )
            .decode()
            .rstrip("=")
        )

    async with Setup(handler, binding=make_binding(account_id="acct-2")) as other:
        with pytest.raises(OutlookPaginationError):
            await other.connector.search("q", cursor=cursor_payload)
        assert other.requests == []


async def test_folder_search_uses_folder_route() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return json_response(200, {"value": []})

    async with Setup(handler) as env:
        await env.connector.search("hello", folder="inbox-folder-1")
        assert env.requests[0].url.path == "/v1.0/me/mailFolders/inbox-folder-1/messages"


# ---------------------------------------------------------------------------
# Read, untrusted HTML and message fetch
# ---------------------------------------------------------------------------


def test_html_to_text_drops_scripts_and_markup() -> None:
    html = (
        "<html><head><title>Hidden</title><style>.x{color:red}</style></head>"
        "<body><p>Hello&nbsp;<b>world</b></p><script>alert(1)</script>"
        "<img src='https://tracker.example/pixel.png'><a href='https://evil.example'>link</a></body></html>"
    )
    text = html_to_text(html)
    assert "Hello" in text
    assert "world" in text
    assert "alert" not in text
    assert "color:red" not in text
    assert "Hidden" not in text
    assert "tracker.example" not in text


async def test_get_message_strips_html_and_validates_web_link() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return json_response(
            200,
            {
                "id": "msg-1",
                "subject": "Report",
                "isDraft": False,
                "body": {
                    "contentType": "html",
                    "content": "<p>Body &amp; text</p><script>x</script>",
                },
                "from": {"emailAddress": {"address": "sender@example.com"}},
                "toRecipients": [{"emailAddress": {"address": "recipient@example.com"}}],
                "webLink": "https://evil.example/mail/msg-1",
                "changeKey": "ck-1",
            },
        )

    async with Setup(handler) as env:
        message = await env.connector.get_message("msg-1")
        assert message.text == "Body & text"
        assert message.web_link is None
        assert message.to == ("recipient@example.com",)
        assert env.requests[0].url.path == "/v1.0/me/messages/msg-1"


# ---------------------------------------------------------------------------
# Draft creation, reply/forward and update conflicts
# ---------------------------------------------------------------------------


async def test_create_new_draft_validates_is_draft_and_id() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1.0/me/messages"
        body = json.loads(request.content)
        assert body["subject"] == "Draft subject"
        assert body["toRecipients"] == [{"emailAddress": {"address": "recipient@example.com"}}]
        assert body["body"] == {"contentType": "Text", "content": "Hello"}
        return json_response(
            201,
            {
                "id": "draft-1",
                "isDraft": True,
                "conversationId": "conv-1",
                "webLink": "https://outlook.office.com/mail/drafts/id/draft-1",
            },
        )

    async with Setup(handler) as env:
        result = await env.connector.create_draft(make_draft())
        assert result.state is DraftState.SAVED
        assert result.provider_draft_id == "draft-1"
        assert result.thread_id == "conv-1"
        assert result.view_url == "https://outlook.office.com/mail/drafts/id/draft-1"
        assert result.receipt == "graph-draft:draft-1"
        assert len(env.requests) == 1
        assert env.requests[0].headers["Authorization"] == "Bearer test-access-token"


async def test_create_draft_rejects_response_that_is_not_a_draft() -> None:
    def not_draft(request: httpx.Request) -> httpx.Response:
        del request
        return json_response(201, {"id": "msg-1", "isDraft": False})

    async with Setup(not_draft) as env:
        result = await env.connector.create_draft(make_draft())
        assert result.state is DraftState.FAILED
        assert result.provider_draft_id is None


async def test_create_draft_missing_id_is_unknown() -> None:
    def missing_id(request: httpx.Request) -> httpx.Response:
        del request
        return json_response(201, {"isDraft": True})

    async with Setup(missing_id) as env:
        result = await env.connector.create_draft(make_draft())
        assert result.state is DraftState.UNKNOWN


@pytest.mark.parametrize(
    ("kind", "action"),
    [(DraftKind.REPLY, "createReply"), (DraftKind.FORWARD, "createForward")],
)
async def test_reply_and_forward_create_then_patch_draft(kind: DraftKind, action: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.url.path == f"/v1.0/me/messages/source-1/{action}"
            return json_response(201, {"id": "draft-2", "isDraft": True})
        if request.method == "PATCH":
            assert request.url.path == "/v1.0/me/messages/draft-2"
            body = json.loads(request.content)
            assert body["subject"] == "Draft subject"
            assert body["body"] == {"contentType": "Text", "content": "Hello"}
            assert body["toRecipients"] == [{"emailAddress": {"address": "recipient@example.com"}}]
            assert body["ccRecipients"] == []
            assert body["bccRecipients"] == []
            return json_response(
                200,
                {
                    "id": "draft-2",
                    "isDraft": True,
                    "conversationId": "conv-2",
                    "webLink": "https://outlook.office.com/mail/drafts/id/draft-2",
                },
            )
        raise AssertionError(f"unexpected method {request.method}")

    draft = make_draft(kind=kind, source_message_id="source-1")
    async with Setup(handler) as env:
        result = await env.connector.create_draft(draft)
        assert result.state is DraftState.SAVED
        assert result.provider_draft_id == "draft-2"
        assert len(env.requests) == 2
        assert [request.method for request in env.requests] == ["POST", "PATCH"]


async def test_update_with_stale_change_key_conflicts_without_patch() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/v1.0/me/messages/draft-1"
        return json_response(200, {"id": "draft-1", "isDraft": True, "changeKey": "ck-new"})

    draft = make_draft(draft_id="draft-1", expected_version="ck-old")
    async with Setup(handler) as env:
        result = await env.connector.update_draft(draft)
        assert result.state is DraftState.CONFLICT
        assert result.provider_draft_id == "draft-1"
        assert [request.method for request in env.requests] == ["GET"]


async def test_update_with_matching_version_patches_with_if_match() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return json_response(200, {"id": "draft-1", "isDraft": True, "changeKey": "ck-current"})
        assert request.method == "PATCH"
        assert request.headers["If-Match"] == "ck-current"
        return json_response(
            200,
            {
                "id": "draft-1",
                "isDraft": True,
                "conversationId": "conv-1",
                "webLink": "https://outlook.office.com/mail/drafts/id/draft-1",
            },
        )

    draft = make_draft(draft_id="draft-1", expected_version="ck-current", text="Updated")
    async with Setup(handler) as env:
        result = await env.connector.update_draft(draft)
        assert result.state is DraftState.UPDATED
        assert result.provider_draft_id == "draft-1"
        assert [request.method for request in env.requests] == ["GET", "PATCH"]


async def test_update_refuses_non_draft_message() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return json_response(200, {"id": "msg-1", "isDraft": False, "changeKey": "ck-1"})

    draft = make_draft(draft_id="msg-1", expected_version="ck-1")
    async with Setup(handler) as env:
        result = await env.connector.update_draft(draft)
        assert result.state is DraftState.FAILED
        assert [request.method for request in env.requests] == ["GET"]


async def test_draft_requires_mail_read_write_scope() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"transport must not be reached: {request.url}")

    async with Setup(handler, binding=make_binding(scopes=(READ,))) as env:
        result = await env.connector.create_draft(make_draft())
        assert result.state is DraftState.DENIED
        assert env.requests == []


async def test_attachment_refs_are_unsupported_without_http() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"transport must not be reached: {request.url}")

    draft = make_draft(attachment_refs=("att-1",))
    async with Setup(handler) as env:
        result = await env.connector.create_draft(draft)
        assert result.state is DraftState.UNSUPPORTED
        assert env.requests == []


# ---------------------------------------------------------------------------
# Ambiguity, availability fallback, reconciliation and quota
# ---------------------------------------------------------------------------


async def test_ambiguous_create_timeout_is_unknown() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out after dispatch", request=request)

    async with Setup(handler) as env:
        result = await env.connector.create_draft(make_draft())
        assert result.state is DraftState.UNKNOWN
        assert result.provider_draft_id is None
        assert len(env.requests) == 1


async def test_graph_503_returns_local_only_without_persistence_claim() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return json_response(503, {"error": {"code": "ServiceUnavailable"}})

    draft = make_draft()
    async with Setup(handler) as env:
        result = await env.connector.create_draft(draft)
        assert result.state is DraftState.LOCAL_ONLY
        assert result.provider_draft_id is None
        assert result.receipt is None
        assert result.content_ref is not None
        assert result.content_ref.startswith("local-draft:")
        assert len(env.requests) == 1


async def test_reconcile_requires_exact_recipients_subject_and_body_digest() -> None:
    matching = {
        "id": "draft-exact",
        "subject": "Draft subject",
        "isDraft": True,
        "createdDateTime": "2026-01-01T12:00:00Z",
        "toRecipients": [{"emailAddress": {"address": "recipient@example.com"}}],
        "ccRecipients": [],
        "bccRecipients": [],
        "body": {"contentType": "Text", "content": "Hello"},
    }
    subject_only = {
        **matching,
        "id": "draft-subject-only",
        "body": {"contentType": "Text", "content": "Different body"},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1.0/me/mailFolders/drafts/messages"
        return json_response(200, {"value": [subject_only]})

    async with Setup(handler) as env:
        result = await env.connector.reconcile(
            make_draft(), datetime(2026, 1, 1, 11, 0, tzinfo=UTC)
        )
        assert result.state is DraftState.UNKNOWN
        assert result.provider_draft_id is None

    def exact_handler(request: httpx.Request) -> httpx.Response:
        del request
        return json_response(200, {"value": [subject_only, matching]})

    async with Setup(exact_handler) as env:
        result = await env.connector.reconcile(
            make_draft(), datetime(2026, 1, 1, 11, 0, tzinfo=UTC)
        )
        assert result.state is DraftState.SAVED
        assert result.provider_draft_id == "draft-exact"


async def test_reconcile_multiple_exact_matches_is_unknown() -> None:
    match = {
        "id": "draft-a",
        "subject": "Draft subject",
        "isDraft": True,
        "createdDateTime": "2026-01-01T12:00:00Z",
        "toRecipients": [{"emailAddress": {"address": "recipient@example.com"}}],
        "ccRecipients": [],
        "bccRecipients": [],
        "body": {"contentType": "Text", "content": "Hello"},
    }
    duplicate = {**match, "id": "draft-b"}

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return json_response(200, {"value": [match, duplicate]})

    async with Setup(handler) as env:
        result = await env.connector.reconcile(
            make_draft(), datetime(2026, 1, 1, 11, 0, tzinfo=UTC)
        )
        assert result.state is DraftState.UNKNOWN


async def test_429_retry_after_blocks_account_through_quota() -> None:
    clock = FakeClock()
    quota = ConnectorQuota(QuotaConfig(), clock=clock)

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return json_response(429, {"error": {"code": "TooManyRequests"}}, {"Retry-After": "120"})

    async with Setup(handler, quota=quota) as env:
        result = await env.connector.create_draft(make_draft())
        assert result.state is DraftState.FAILED
        with pytest.raises(QuotaExhaustedError) as blocked:
            await quota.acquire(env.binding.account_key, "get_message")
        assert blocked.value.reset_at == BASE + 120

        clock.advance(120)
        permit = await quota.acquire(env.binding.account_key, "get_message")
        permit.release()


# ---------------------------------------------------------------------------
# Durable effect coordinator integration with a fake journal
# ---------------------------------------------------------------------------

OWNER = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT = UUID("00000000-0000-4000-8000-0000000000a2")
RUN = UUID("00000000-0000-4000-8000-0000000000a3")
TASK = UUID("00000000-0000-4000-8000-0000000000a4")
EFFECT = UUID("00000000-0000-4000-8000-0000000000a5")
INVOCATION = UUID("00000000-0000-4000-8000-0000000000a6")
CLAIM_ID = UUID("00000000-0000-4000-8000-0000000000a7")
HOLDER = UUID("00000000-0000-4000-8000-0000000000a8")
APPROVAL = UUID("00000000-0000-4000-8000-0000000000a9")
POLICY = "v1"
ACCOUNT = "synthetic-account"
SCOPE = "mail.draft.create"
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
T_EXPIRES = datetime(2026, 1, 1, 12, 5, tzinfo=UTC)
T_LATER = datetime(2026, 1, 1, 12, 10, tzinfo=UTC)
RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0001")
BOUND_DIGEST = proposal_digest(
    GrantProposal(
        tool_name="mail.create_draft",
        tool_version=1,
        effect_class=EffectClass.EXTERNAL_WRITE,
        required_scopes=frozenset({SCOPE}),
        resource=RESOURCE,
        account=ACCOUNT,
        arguments_sha256=DIGEST_A,
    ),
    POLICY,
)


def effect_binding() -> EffectBinding:
    return EffectBinding(
        owner_id=OWNER,
        tenant_id=TENANT,
        run_id=RUN,
        task_id=TASK,
        account=ACCOUNT,
        policy_version=POLICY,
        authority_epoch=3,
    )


def authorize_request() -> AuthorizeAttemptRequest:
    return AuthorizeAttemptRequest(
        principal_id=OWNER,
        effect=LogicalEffect(
            effect_id=EFFECT,
            binding=effect_binding(),
            effect_class=EffectClass.EXTERNAL_WRITE,
            target=RESOURCE,
            operation="mail.create_draft",
            proposal_digest=BOUND_DIGEST,
            idempotency_reference=DIGEST_B,
            state=EffectState.PROPOSED,
            current_attempt_sequence=0,
        ),
        proposal=GrantProposal(
            tool_name="mail.create_draft",
            tool_version=1,
            effect_class=EffectClass.EXTERNAL_WRITE,
            required_scopes=frozenset({SCOPE}),
            resource=RESOURCE,
            account=ACCOUNT,
            arguments_sha256=DIGEST_A,
        ),
        decision=ExactPolicyDecision(
            effect=PolicyEffect.ALLOW,
            reason=PolicyReason.ALLOWED,
            policy_version=POLICY,
            effective_scopes=frozenset({SCOPE}),
            proposal_digest=BOUND_DIGEST,
            conditions=frozenset(),
        ),
        approval=ApprovalConsumption(
            approval_id=APPROVAL,
            version=1,
            expires_at=T_EXPIRES,
            state=ApprovalState.GRANTED,
        ),
        lease_fence=LeaseFence(holder_id=HOLDER, fence=7, expires_at=T_LATER),
        expected_version=0,
        authorized_at=T0,
    )


def dispatch_claim() -> DispatchClaim:
    return DispatchClaim(
        claim_id=CLAIM_ID,
        effect_id=EFFECT,
        invocation_id=INVOCATION,
        attempt_sequence=1,
        binding=effect_binding(),
        proposal_digest=BOUND_DIGEST,
        lease_fence=LeaseFence(holder_id=HOLDER, fence=7, expires_at=T_LATER),
        issued_at=T0,
        expires_at=T_EXPIRES,
    )


class FakeJournal:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.claim = dispatch_claim()

    async def authorize_effect_attempt(
        self,
        request: AuthorizeAttemptRequest,
        *,
        invocation_id: UUID,
        claim_id: UUID,
        original_retry_grant: object | None = None,
    ) -> AuthorizeAttemptReceipt:
        del request, invocation_id, claim_id, original_retry_grant
        self.calls.append("authorize")
        return AuthorizeAttemptReceipt(
            committed_version=1,
            effect_state=EffectState.AUTHORIZED,
            attempt=EffectAttempt(
                invocation_id=self.claim.invocation_id,
                effect_id=EFFECT,
                sequence=1,
                state=AttemptState.CLAIMED,
                claim_digest=self.claim.digest(),
                recorded_at=T0,
                updated_at=T0,
            ),
            claim=self.claim,
            event_sequence=1,
        )

    async def redeem_effect_claim(self, request: RedeemClaimRequest) -> RedeemClaimReceipt:
        del request
        self.calls.append("redeem")
        return RedeemClaimReceipt(
            committed_version=2,
            effect_state=EffectState.IN_PROGRESS,
            claim_digest=self.claim.digest(),
            claim_state=DispatchClaimState.REDEEMED,
            attempt_state=AttemptState.REDEEMED,
            outbound_intent=OutboundIntent(
                effect_id=EFFECT,
                invocation_id=INVOCATION,
                attempt_sequence=1,
                claim_digest=self.claim.digest(),
                target=RESOURCE,
                operation="mail.create_draft",
                idempotency_reference=DIGEST_B,
                created_at=T0,
            ),
        )

    async def settle_effect_attempt(self, request: SettleAttemptRequest) -> SettleAttemptReceipt:
        self.calls.append("settle")
        return SettleAttemptReceipt(
            committed_version=request.expected_version + 1,
            receipt=request.receipt,
            event_sequence=3,
            cursor=0,
        )

    async def record_pre_dispatch_failure(self, request: object) -> object:
        del request
        raise AssertionError("pre-dispatch failure is not expected in this test")


def sealed_dispatch() -> SealedDispatch:
    return SealedDispatch(
        effect_id=EFFECT,
        invocation_id=INVOCATION,
        attempt_sequence=1,
        claim_digest="d" * 64,
        proposal_digest=BOUND_DIGEST,
        target=RESOURCE,
        operation="mail.create_draft",
        arguments_sha256=DIGEST_A,
        idempotency_reference=DIGEST_B,
        effect_version=2,
        intent_digest="e" * 64,
    )


async def test_durable_coordinator_happy_path_with_outlook_executor() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1.0/me/messages"
        return json_response(201, {"id": "draft-9", "isDraft": True})

    async with Setup(handler) as env:
        executor = OutlookDraftExecutor(env.connector, {EFFECT: make_draft()}, utcnow=lambda: T0)
        journal = FakeJournal()
        coordinator = DurableEffectCoordinator(journal, executor, utcnow=lambda: T0)
        result = await coordinator.execute(
            authorize_request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            deadline=asyncio.get_running_loop().time() + 10.0,
        )
        assert result.status is DurableEffectStatus.SETTLED
        assert journal.calls == ["authorize", "redeem", "settle"]
        assert result.settlement is not None
        receipt = result.settlement.receipt
        assert receipt.outcome is ReceiptOutcome.ACCEPTED
        assert receipt.evidence.kind is EvidenceKind.PROVIDER_ACKNOWLEDGED
        assert receipt.evidence.provider_reference == "draft-9"
        assert len(env.requests) == 1


async def test_durable_coordinator_records_unknown_for_ambiguous_outlook_create() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout after dispatch", request=request)

    async with Setup(handler) as env:
        executor = OutlookDraftExecutor(env.connector, {EFFECT: make_draft()}, utcnow=lambda: T0)
        journal = FakeJournal()
        coordinator = DurableEffectCoordinator(journal, executor, utcnow=lambda: T0)
        result = await coordinator.execute(
            authorize_request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            deadline=asyncio.get_running_loop().time() + 10.0,
        )
        assert result.status is DurableEffectStatus.UNKNOWN
        assert result.uncertainty_reason is UncertaintyReason.OUTBOUND_ACCEPTANCE_UNKNOWN
        assert result.uncertainty_recorded is True
        assert len(env.requests) == 1


def test_sealed_dispatch_builder_is_bounded() -> None:
    dispatch = sealed_dispatch()
    assert dispatch.effect_id == EFFECT
    assert dispatch.operation == "mail.create_draft"
    assert isinstance(MailDraftResult(state=DraftState.LOCAL_ONLY), MailDraftResult)
    with pytest.raises(ValidationError):
        make_draft(subject="bad\r\nsubject")
