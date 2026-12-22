"""Scenario B: phone email and calendar assistant across real modules.

Offline composition of Telegram/remote ingress, independent local owner
approval, the calendar contract preview, the SQLite durable effect journal and
coordinator, the draft-only mail boundary, Gmail connector over a fake MCP
adapter and the offline relay router. No live account, provider or network is
used.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

from yantra.core.events import RunCreatedEvent
from yantra.core.identity import Principal
from yantra.integrations.accounts.bindings import AccountBinding
from yantra.integrations.accounts.policy import ProviderDataPolicy
from yantra.integrations.accounts.quota import ConnectorQuota, QuotaConfig
from yantra.integrations.calendar.contract import (
    CalendarBinding,
    CalendarEvent,
    EventMutation,
    EventResult,
    EventState,
    build_event_preview,
)
from yantra.integrations.calendar.effects import CalendarEffectExecutor
from yantra.integrations.mail.drafts import DraftKind, DraftState, MailDraftInput
from yantra.integrations.mail.gmail import GMAIL_TOOL_SEMANTICS, GmailMcpConnector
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
from yantra.remote.approval import (
    LocalApprovalBroker,
    LocalOwnerSession,
)
from yantra.remote.contracts import (
    BindingState,
    DecisionOutcome,
    DeliveryState,
    RelayBinding,
    RemoteChannel,
    RemoteCommand,
    RemoteEnvelope,
    RemoteResult,
    RemoteScope,
    ResultStatus,
)
from yantra.remote.ingress import (
    RemoteIngress,
    RemoteScopePolicy,
    ReplayLedger,
)
from yantra.remote.relay_core import (
    RelayEvent,
    RelayOutcome,
    RelayOwnerSettings,
    RelayRouter,
)
from yantra.runtime.durable_effects import (
    DurableEffectCoordinator,
    DurableEffectStatus,
)
from yantra.storage.base import SessionRecord
from yantra.storage.disk_reserve import (
    DEFAULT_RESERVE_FILENAME,
    DiskReservePolicy,
    SpaceSample,
)
from yantra.storage.effect_contract import (
    ApprovalConsumption,
    ApprovalState,
    AuthorizeAttemptRequest,
    EffectBinding,
    EffectState,
    LeaseFence,
    LogicalEffect,
    ReceiptOutcome,
)
from yantra.storage.effect_sql import (
    LeaseProvisioningRequest,
    TrustedAuthority,
)
from yantra.storage.sqlite import SQLiteReserveConfig, SQLiteStorage
from yantra.tools.approvals import (
    ApprovalPreview,
    ApprovalPreviewArgument,
    ApprovalRequest,
    ApprovalStatus,
    InMemoryApprovalStore,
    approval_preview_digest,
)
from yantra.tools.draft_policy import (
    MailAuthorizationContext,
    MailAuthorizationReason,
    MailDraftGrant,
    MailDraftOperation,
    MailOperation,
    MailOperationKind,
    authorize_mail_operation,
)
from yantra.tools.execution import ExactDispatchBinding
from yantra.tools.policy import (
    CanonicalResource,
    EffectClass,
    ExactPolicyDecision,
    GrantProposal,
    PolicyEffect,
    PolicyReason,
    ResourceKind,
    ToolRiskLevel,
    proposal_digest,
)

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
T_EXPIRES = NOW + timedelta(minutes=5)
T_LATER = NOW + timedelta(minutes=10)
POLICY = "v1"
AUTHORITY_EPOCH = 3
OWNER_REF = "owner-1"
CHANNEL = RemoteChannel.TELEGRAM
ALL_REMOTE_SCOPES = frozenset(RemoteScope)

TASK_ID = UUID("00000000-0000-4000-8000-0000000000a4")
EFFECT_ID = UUID("00000000-0000-4000-8000-0000000000a5")
INVOCATION_ID = UUID("00000000-0000-4000-8000-0000000000a6")
CLAIM_ID = UUID("00000000-0000-4000-8000-0000000000a7")
HOLDER_ID = UUID("00000000-0000-4000-8000-0000000000a8")
APPROVAL_ID = UUID("00000000-0000-4000-8000-0000000000a9")
SESSION_ID = UUID("00000000-0000-4000-8000-0000000000c2")
HOST_ID = "macbook-host"

MIB = 1024 * 1024
RESERVE = 1 * MIB
MARGIN = 1 * MIB
CHUNK = 64 * 1024
MAX_DEMAND = 4 * MIB
ORDINARY_DEMAND = 1 * MIB
CRITICAL_DEMAND = 1 * MIB

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64

CAL_ACCOUNT = "acct-cal-1"
CAL_ID = "cal-1"
MAIL_ACCOUNT = "acct-gmail-1"
MAIL_RECIPIENT = "recipient@example.com"
CAL_SCOPE = "calendar.write"


class FixedClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FixedAuthority:
    """Host-owned trusted clock, policy and epoch source for the journal."""

    def sample(self) -> TrustedAuthority:
        return TrustedAuthority(now=NOW, policy_version=POLICY, authority_epoch=AUTHORITY_EPOCH)


class VolumeModelProbe:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def __call__(self, path: str) -> SpaceSample:
        del path
        present = (self.directory / DEFAULT_RESERVE_FILENAME).exists()
        available = 8 * MIB - (RESERVE if present else 0)
        return SpaceSample(
            available_bytes=max(0, available),
            device=int(os.stat(self.directory).st_dev),
        )


def _reserve_config(directory: Path) -> SQLiteReserveConfig:
    return SQLiteReserveConfig(
        directory=directory,
        policy=DiskReservePolicy(
            reserve_bytes=RESERVE,
            safety_margin_bytes=MARGIN,
            write_chunk_bytes=CHUNK,
            max_demand_bytes=MAX_DEMAND,
        ),
        probe=VolumeModelProbe(directory),
        ordinary_demand_bytes=ORDINARY_DEMAND,
        critical_demand_bytes=CRITICAL_DEMAND,
    )


class FakeAuthenticator:
    def __init__(self) -> None:
        self.available = True
        self.valid_sessions: set[UUID] = set()

    def issue(self, *, owner_id: UUID, host_id: str) -> LocalOwnerSession:
        session = LocalOwnerSession(session_id=uuid4(), owner_id=owner_id, host_id=host_id)
        self.valid_sessions.add(session.session_id)
        return session

    def verify(self, session: LocalOwnerSession) -> bool:
        return session.session_id in self.valid_sessions


class RemoteHarness:
    def __init__(self, clock: FixedClock) -> None:
        self.clock = clock
        self.binding = RelayBinding(
            binding_id="binding-1",
            instance_id="instance-1",
            owner_ref=OWNER_REF,
            channel=CHANNEL,
            user_id="user-1",
            allowed_chat_id="chat-1",
            granted_remote_scopes=ALL_REMOTE_SCOPES,
            state=BindingState.ACTIVE,
            created_at=NOW,
        )
        self.ledger = ReplayLedger(clock)
        self.ingress = RemoteIngress(
            "instance-1",
            {self.binding.binding_id: self.binding},
            RemoteScopePolicy(),
            self.ledger,
            clock,
        )
        self.counter = 0

    def envelope(
        self, body: bytes = b"schedule meeting and prepare reply"
    ) -> tuple[RemoteEnvelope, bytes]:
        self.counter += 1
        index = self.counter
        envelope = RemoteEnvelope(
            schema_version=1,
            envelope_id=f"env-{index}",
            channel=CHANNEL,
            platform_event_id=f"event-{index}",
            platform_user_id=self.binding.user_id,
            chat_id=self.binding.allowed_chat_id,
            binding_id=self.binding.binding_id,
            instance_id="instance-1",
            command=RemoteCommand.START,
            issued_at=self.clock.now,
            expires_at=self.clock.now + timedelta(minutes=5),
            correlation_id=f"corr-{index}",
            nonce=f"nonce-{index}",
            sequence=self.counter,
            body_digest=hashlib.sha256(body).hexdigest(),
        )
        return envelope, body


def _calendar_binding() -> CalendarBinding:
    return CalendarBinding(
        account_id=CAL_ACCOUNT,
        calendar_id=CAL_ID,
        display_name="Work",
        timezone="Europe/Berlin",
        access_role="owner",
    )


def _calendar_mutation(binding: CalendarBinding) -> EventMutation:
    return EventMutation(
        operation="create",
        account_id=CAL_ACCOUNT,
        calendar_id=CAL_ID,
        event_fields=CalendarEvent(
            account_id=CAL_ACCOUNT,
            calendar_id=CAL_ID,
            title="Planning meeting",
            start=datetime(2026, 12, 23, 9, 0),
            end=datetime(2026, 12, 23, 10, 0),
            timezone="Europe/Berlin",
            all_day=False,
            attendees=("alice@example.com", "bob@example.com"),
            notification_policy="all",
        ),
        occurrence_scope="single",
        notify_attendees=True,
    )


class FakeCalendarBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[CalendarBinding, EventMutation, UUID | None]] = []

    async def apply_mutation(
        self,
        binding: CalendarBinding,
        mutation: EventMutation,
        *,
        effect_id: UUID | None = None,
    ) -> EventResult:
        self.calls.append((binding, mutation, effect_id))
        return EventResult(
            state=EventState.CONFIRMED,
            provider_event_id="evt-1",
            version="v1",
            receipt="calendar:evt-1",
        )


def _calendar_proposal() -> GrantProposal:
    return GrantProposal(
        tool_name="calendar.events.create",
        tool_version=1,
        effect_class=EffectClass.EXTERNAL_WRITE,
        required_scopes=frozenset({CAL_SCOPE}),
        resource=CanonicalResource(kind=ResourceKind.CALENDAR, identifier=CAL_ID),
        account=CAL_ACCOUNT,
        arguments_sha256=DIGEST_A,
    )


def _calendar_policy_decision(proposal: GrantProposal) -> ExactPolicyDecision:
    return ExactPolicyDecision(
        effect=PolicyEffect.ALLOW,
        reason=PolicyReason.ALLOWED,
        policy_version=POLICY,
        effective_scopes=frozenset({CAL_SCOPE}),
        proposal_digest=proposal_digest(proposal, POLICY),
        conditions=frozenset(),
    )


def _calendar_approval_request(
    principal: Principal,
    *,
    run_id: UUID,
    calendar_preview: Any,
) -> tuple[ApprovalRequest, ApprovalPreview]:
    proposal = _calendar_proposal()
    preview = ApprovalPreview(
        tool_name=proposal.tool_name,
        tool_version=proposal.tool_version,
        effect_class=proposal.effect_class,
        resource_kind=proposal.resource.kind,
        resource=proposal.resource.identifier,
        account=proposal.account,
        policy_version=POLICY,
        authority_epoch=AUTHORITY_EPOCH,
        required_scopes=proposal.required_scopes,
        arguments=(
            ApprovalPreviewArgument(name="timezone", value=calendar_preview.timezone),
            ApprovalPreviewArgument(name="attendees", value=", ".join(calendar_preview.attendees)),
            ApprovalPreviewArgument(
                name="notifications",
                value="notify_attendees=true" if calendar_preview.notify_attendees else "none",
            ),
        ),
        consequences=calendar_preview.notification_consequence,
        execution_id=INVOCATION_ID,
        arguments_sha256=proposal.arguments_sha256,
        proposal_digest=proposal_digest(proposal, POLICY),
        expires_at=T_EXPIRES,
    )
    request = ApprovalRequest(
        request_id=APPROVAL_ID,
        run_id=run_id,
        session_id=SESSION_ID,
        invocation_id=INVOCATION_ID,
        tool_name=proposal.tool_name,
        definition_identity=1,
        required_scopes=proposal.required_scopes,
        risk_level=ToolRiskLevel.HIGH,
        policy_effect=PolicyEffect.APPROVAL_REQUIRED,
        policy_reason=PolicyReason.APPROVAL_REQUIRED,
        arguments_sha256=proposal.arguments_sha256,
        authorization_sha256=DIGEST_B,
        exact_binding=ExactDispatchBinding(
            principal_id=principal.owner_id,
            policy_version=POLICY,
            authority_epoch=AUTHORITY_EPOCH,
            proposal=proposal,
            decision=_calendar_policy_decision(proposal),
        ),
        expires_at=T_EXPIRES,
        owner_id=principal.owner_id,
        tenant_id=principal.tenant_id,
        instance_id=principal.instance_id,
        preview=preview,
    )
    return request, preview


async def test_phone_calendar_effect_requires_local_approval_preview_and_is_journaled(
    tmp_path: Path,
) -> None:
    clock = FixedClock()
    remote = RemoteHarness(clock)
    envelope, body = remote.envelope()
    decision = remote.ingress.accept(envelope, body)
    assert decision.outcome is DecisionOutcome.ACCEPTED
    assert decision.principal is not None
    principal = decision.principal

    calendar_binding = _calendar_binding()
    mutation = _calendar_mutation(calendar_binding)
    calendar_preview = build_event_preview(calendar_binding, mutation)
    assert calendar_preview.timezone == "Europe/Berlin"
    assert calendar_preview.attendees == ("alice@example.com", "bob@example.com")
    assert calendar_preview.notify_attendees is True
    assert "notification" in calendar_preview.notification_consequence.lower()

    run_id = uuid4()
    request, preview = _calendar_approval_request(
        principal, run_id=run_id, calendar_preview=calendar_preview
    )
    store = InMemoryApprovalStore()
    authenticator = FakeAuthenticator()
    broker = LocalApprovalBroker(
        host_id=HOST_ID,
        store=store,
        authenticator=authenticator,
        clock=clock,
        rng=random.Random(1234),
    )
    challenge, hint = broker.prepare(
        request,
        preview,
        owner_id=principal.owner_id,
        policy_version=POLICY,
        grant_version=1,
        ttl=timedelta(minutes=5),
    )
    assert "Europe/Berlin" not in hint
    assert "alice@example.com" not in hint
    assert str(challenge.challenge_id) in hint

    # Remote hints cannot approve or mutate state; the agent action is impossible
    # without the independently authenticated local owner session and challenge.
    remote_hint = broker.remote_hint(str(challenge.challenge_id), {"approve": True})
    assert "cannot approve" in remote_hint.message.lower()
    local_session = authenticator.issue(owner_id=principal.owner_id, host_id=HOST_ID)
    approval = broker.decide(
        challenge.challenge_id,
        "allow",
        local_session=local_session,
        presented_nonce=challenge.nonce,
        presented_action_digest=challenge.action_digest,
    )
    assert approval.status is ApprovalStatus.APPROVED
    assert approval.preview_sha256 == approval_preview_digest(preview)

    # Calendar effect is journaled through the real SQLite durable effect journal
    # and coordinator before dispatch, with the exact approved preview mutation.
    db_path = tmp_path / "scenario-b.db"
    storage = await SQLiteStorage.open(
        db_path,
        principal=principal,
        emergency_reserve=_reserve_config(tmp_path),
        effect_authority=FixedAuthority(),
    )
    try:
        await storage.create_session(SessionRecord(session_id=SESSION_ID))
        await storage.append_event(
            RunCreatedEvent(session_id=SESSION_ID, run_id=run_id, sequence=1, agent_id="scenario.b")
        )
        journal = storage.effect_journal
        binding = EffectBinding(
            owner_id=principal.owner_id,
            tenant_id=principal.tenant_id,
            run_id=run_id,
            task_id=TASK_ID,
            account=CAL_ACCOUNT,
            policy_version=POLICY,
            authority_epoch=AUTHORITY_EPOCH,
        )
        lease: LeaseFence = await journal.provision_lease_fence(
            LeaseProvisioningRequest(
                binding=binding,
                holder_id=HOLDER_ID,
                expected_fence=0,
                expires_at=T_LATER,
            )
        )
        await journal.persist_trusted_approval(request, approval, binding=binding)

        approved_mutation = mutation.model_copy(
            update={"approved_digest": calendar_preview.preview_digest}
        )
        backend = FakeCalendarBackend()
        executor = CalendarEffectExecutor(
            backend, {EFFECT_ID: (calendar_binding, approved_mutation)}, utcnow=lambda: NOW
        )
        coordinator = DurableEffectCoordinator(journal, executor, utcnow=lambda: NOW)
        proposal = _calendar_proposal()
        authorize_request = AuthorizeAttemptRequest(
            principal_id=principal.owner_id,
            effect=LogicalEffect(
                effect_id=EFFECT_ID,
                binding=binding,
                effect_class=EffectClass.EXTERNAL_WRITE,
                target=proposal.resource,
                operation=proposal.tool_name,
                proposal_digest=proposal_digest(proposal, POLICY),
                idempotency_reference=DIGEST_C,
                state=EffectState.PROPOSED,
                current_attempt_sequence=0,
            ),
            proposal=proposal,
            decision=_calendar_policy_decision(proposal),
            approval=ApprovalConsumption(
                approval_id=APPROVAL_ID,
                version=1,
                expires_at=T_EXPIRES,
                state=ApprovalState.GRANTED,
            ),
            lease_fence=lease,
            expected_version=0,
            authorized_at=NOW,
            retry_authority=None,
        )
        result = await coordinator.execute(
            authorize_request,
            invocation_id=INVOCATION_ID,
            claim_id=CLAIM_ID,
            deadline=asyncio.get_running_loop().time() + 10.0,
        )
        assert result.status is DurableEffectStatus.SETTLED
        assert len(backend.calls) == 1
        assert backend.calls[0][2] == EFFECT_ID
        assert result.settlement is not None
        assert result.settlement.receipt.outcome is ReceiptOutcome.ACCEPTED
        assert result.settlement.receipt.evidence.provider_reference == "evt-1"
    finally:
        await storage.close()

    connection = sqlite3.connect(db_path)
    try:
        effect_row = connection.execute(
            "SELECT state FROM effect_journal_effect WHERE effect_id = ?",
            (str(EFFECT_ID),),
        ).fetchone()
        settlement_rows = connection.execute(
            "SELECT outcome FROM effect_journal_settlement WHERE effect_id = ?",
            (str(EFFECT_ID),),
        ).fetchall()
    finally:
        connection.close()
    assert effect_row is not None
    assert str(effect_row[0]) in {"accepted", "confirmed"}
    assert [str(row[0]) for row in settlement_rows] == ["accepted"]


class _GmailAdapter:
    """Fake external MCP adapter for the pinned Gmail draft-only operations."""

    def __init__(self) -> None:
        self.calls: list[AuthorizedExternalCall] = []

    async def discover(self, limit: int, cursor: str | None) -> ToolDefinitionPage:
        del limit, cursor
        descriptors: list[ExternalToolDescriptor] = []
        for name in GMAIL_TOOL_SEMANTICS:
            if name == "create_draft":
                properties: dict[str, object] = {
                    "to": {"type": "array"},
                    "cc": {"type": "array"},
                    "bcc": {"type": "array"},
                    "subject": {"type": "string"},
                    "body": {"type": "string"},
                    "replyToMessageId": {"type": "string"},
                    "attachments": {"type": "array"},
                }
            else:
                properties = {"id": {"type": "string"}}
            descriptors.append(
                ExternalToolDescriptor(
                    name=name,
                    description="",
                    input_schema={"type": "object", "properties": cast(Any, properties)},
                )
            )
        return ToolDefinitionPage(tools=tuple(descriptors))

    async def invoke(
        self, authorized_call: AuthorizedExternalCall, deadline: datetime
    ) -> ExternalToolResult:
        del deadline
        self.calls.append(authorized_call)
        if authorized_call.tool == "gmail.create_draft":
            return ExternalToolResult(
                status=ExternalToolStatus.SUCCEEDED,
                content=cast(
                    Any,
                    {
                        "draftId": "draft-7",
                        "threadId": "thread-7",
                        "viewUrl": "https://mail.google.com/mail/u/0/#drafts/draft-7",
                        "body": "PROVIDER SHOULD NEVER SEE DELIVERY",
                    },
                ),
            )
        return ExternalToolResult(status=ExternalToolStatus.SUCCEEDED, content=None)

    async def cancel(self, execution_id: str) -> CancellationReceipt:
        return CancellationReceipt(execution_id=execution_id, accepted=True)

    async def health(self) -> AdapterStatus:
        return AdapterStatus(state=AdapterState.AVAILABLE)


def _gmail_connector(adapter: _GmailAdapter) -> GmailMcpConnector:
    binding = AccountBinding(
        account_id=MAIL_ACCOUNT,
        owner_id="owner-1",
        provider="google",
        issuer="https://accounts.google.com",
        subject="sub-1",
        tenant_hint=None,
        display_email="user@example.com",
        alias="Personal",
        granted_scopes=(
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.drafts.create",
        ),
        credential_ref=f"keyring://yantra-accounts/{MAIL_ACCOUNT}",
    )
    catalog = ExternalToolCatalog(
        TrustedServerConfig(
            server_id="gmail",
            namespace="gmail",
            allowed_tools=GMAIL_TOOL_SEMANTICS,
        ),
        adapter,
    )
    return GmailMcpConnector(binding, catalog, ConnectorQuota(QuotaConfig()), ProviderDataPolicy())


async def test_reply_draft_saved_under_grant_returns_only_ref_and_send_denied() -> None:
    grant = MailDraftGrant(
        grant_id=uuid4(),
        version=1,
        account=MAIL_ACCOUNT,
        purpose="meeting_reply",
        operations=frozenset({MailDraftOperation.CREATE_DRAFT}),
        recipients=frozenset({MAIL_RECIPIENT}),
        attachment_sha256=frozenset(),
        max_attachment_bytes=0,
        issued_at=NOW,
        expires_at=NOW + timedelta(hours=1),
        policy_version=POLICY,
        epoch=AUTHORITY_EPOCH,
        max_occurrences=2,
        occurrences_used=0,
    )
    context = MailAuthorizationContext(
        account=MAIL_ACCOUNT,
        policy_version=POLICY,
        grant_epoch=AUTHORITY_EPOCH,
        now=NOW,
    )
    operation = MailOperation(
        kind=MailOperationKind.CREATE_DRAFT,
        account=MAIL_ACCOUNT,
        purpose="meeting_reply",
        recipients=frozenset({MAIL_RECIPIENT}),
        grant_version=1,
    )
    authorized = authorize_mail_operation(operation, context, grant)
    assert authorized.effect is PolicyEffect.ALLOW
    assert authorized.reason is MailAuthorizationReason.ADMITTED
    assert authorized.grant_id == grant.grant_id

    adapter = _GmailAdapter()
    connector = _gmail_connector(adapter)
    draft = MailDraftInput(
        account_id=MAIL_ACCOUNT,
        kind=DraftKind.REPLY,
        to=(MAIL_RECIPIENT,),
        subject="Re: Planning meeting",
        text="SECRET REPLY BODY THAT MUST NOT BE RETURNED",
        source_message_id="msg-1",
        disclosure_policy="local_only",
    )
    result = await connector.create_draft(draft)
    assert result.state is DraftState.SAVED
    assert result.provider_draft_id == "draft-7"
    assert result.receipt == "gmail-draft:draft-7"
    assert adapter.calls and adapter.calls[0].tool == "gmail.create_draft"

    # Only the draft reference is returned to the remote caller request outcome.
    returned = {"draft_ref": result.provider_draft_id, "state": result.state.value}
    rendered = json.dumps(returned)
    assert "SECRET REPLY BODY" not in rendered
    assert "That MUST NOT" not in rendered
    assert rendered == '{"draft_ref": "draft-7", "state": "SAVED"}'

    # No send is possible: delivery is structurally denied despite a valid grant,
    # the draft states and pinned connector semantics contain no send operation.
    deliver = MailOperation(kind=MailOperationKind.DELIVER, account=MAIL_ACCOUNT)
    denied = authorize_mail_operation(deliver, context, grant)
    assert denied.effect is PolicyEffect.DENY
    assert denied.reason is MailAuthorizationReason.DENIED_DELIVERY
    assert {state.value for state in DraftState} == {
        "LOCAL_ONLY",
        "SAVED",
        "UPDATED",
        "CONFLICT",
        "UNSUPPORTED",
        "DENIED",
        "FAILED",
        "UNKNOWN",
    }
    assert not any(
        "send" in name.lower() or "deliver" in name.lower() for name in GMAIL_TOOL_SEMANTICS
    )


class _FakeConnections:
    def __init__(self) -> None:
        self.online: set[str] = set()
        self.envelopes: list[tuple[str, RemoteEnvelope]] = []

    def is_online(self, instance_id: str) -> bool:
        return instance_id in self.online

    def deliver(self, instance_id: str, envelope: RemoteEnvelope) -> RemoteResult:
        self.envelopes.append((instance_id, envelope))
        return RemoteResult(
            correlation_id=envelope.correlation_id,
            status=ResultStatus.ACCEPTED,
            safe_text="Remote command accepted.",
            delivery_state=DeliveryState.PROVIDER_ACCEPTED,
        )

    def deliver_pairing_claim(self, instance_id: str, notice: Any) -> RemoteResult:
        del instance_id, notice
        raise AssertionError("pairing claim is not expected in this scenario")


def _relay_binding() -> RelayBinding:
    return RelayBinding(
        binding_id="binding-1",
        instance_id="instance-1",
        owner_ref=OWNER_REF,
        channel=CHANNEL,
        user_id="user-1",
        allowed_chat_id="chat-1",
        granted_remote_scopes=ALL_REMOTE_SCOPES,
        state=BindingState.ACTIVE,
        created_at=NOW,
    )


def test_host_offline_means_relay_cannot_settle_or_deliver_the_task() -> None:
    event = RelayEvent(
        channel=CHANNEL,
        platform_event_id="event-offline-1",
        platform_user_id="user-1",
        chat_id="chat-1",
        command=RemoteCommand.START,
        payload="schedule meeting and prepare reply",
    )
    connections = _FakeConnections()
    clock = FixedClock()
    router = RelayRouter(connections, clock)
    router.register_binding(_relay_binding())
    router.select_instance(OWNER_REF, "instance-1")
    dispatch = router.dispatch(event)
    assert dispatch.outcome is RelayOutcome.UNAVAILABLE
    assert dispatch.reason == "instance_offline"
    assert dispatch.result.status is ResultStatus.UNAVAILABLE
    assert dispatch.result.delivery_state is DeliveryState.FAILED
    assert connections.envelopes == []

    # Even with bounded offline queueing the relay cannot settle the task: the
    # envelope is only pending until the host reconnects, never accepted/read.
    queued_router = RelayRouter(
        connections,
        clock,
        owner_settings={OWNER_REF: RelayOwnerSettings(queue_ttl_seconds=60.0)},
    )
    queued_router.register_binding(_relay_binding())
    queued_router.select_instance(OWNER_REF, "instance-1")
    queued = queued_router.dispatch(event)
    assert queued.outcome is RelayOutcome.QUEUED
    assert queued.result.status is ResultStatus.UNAVAILABLE
    assert queued.result.delivery_state is DeliveryState.PENDING
    assert connections.envelopes == []
    assert queued_router.queue_size("instance-1") == 1
