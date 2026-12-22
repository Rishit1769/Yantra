"""Tests for independent local approval of remote-originated actions (spec §22.4)."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from yantra.remote.approval import (
    LocalApprovalBroker,
    LocalApprovalChallenge,
    LocalApprovalDenied,
    LocalOwnerAuthenticator,
    LocalOwnerSession,
    UnavailableAuthenticator,
)
from yantra.tools.approvals import (
    ApprovalDecision,
    ApprovalPreview,
    ApprovalPreviewArgument,
    ApprovalRequest,
    ApprovalStatus,
    InMemoryApprovalStore,
    approval_preview_digest,
)
from yantra.tools.policy import (
    EffectClass,
    PolicyEffect,
    PolicyReason,
    ResourceKind,
    ToolRiskLevel,
)


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeAuthenticator:
    def __init__(self, *, available: bool = True) -> None:
        self.available = available
        self.valid_sessions: set[UUID] = set()

    def issue(self, *, owner_id: UUID, host_id: str) -> LocalOwnerSession:
        session = LocalOwnerSession(session_id=uuid4(), owner_id=owner_id, host_id=host_id)
        self.valid_sessions.add(session.session_id)
        return session

    def verify(self, session: LocalOwnerSession) -> bool:
        return session.session_id in self.valid_sessions


OWNER = uuid4()
HOST = "macbook-host"
CHANNEL_SECRET_TEXT = "SECRET-MESSAGE-BODY-123"


def make_preview(
    request_id: UUID | None = None,
    *,
    now: datetime,
    with_exact: bool = True,
) -> tuple[ApprovalRequest, ApprovalPreview, UUID]:
    owner = OWNER
    invocation_id = uuid4()
    expires = now + timedelta(minutes=2)
    if with_exact:
        preview = ApprovalPreview(
            tool_name="mail.send",
            tool_version=1,
            effect_class=EffectClass.EXTERNAL_WRITE,
            resource_kind=ResourceKind.MAILBOX,
            resource="primary-account",
            account="user@example.test",
            policy_version="pol-v1",
            authority_epoch=1,
            required_scopes=frozenset({"mail.send"}),
            arguments=(ApprovalPreviewArgument(name="body", value=CHANNEL_SECRET_TEXT),),
            consequences="Sends an email from the selected account.",
            execution_id=invocation_id,
            arguments_sha256="a" * 64,
            proposal_digest="c" * 64,
            expires_at=expires,
        )
    else:
        preview = ApprovalPreview(
            tool_name="mail.send",
            tool_version=1,
            required_scopes=frozenset({"mail.send"}),
            arguments=(ApprovalPreviewArgument(name="body", value=CHANNEL_SECRET_TEXT),),
            consequences="The run policy requires trusted approval for this tool call.",
            execution_id=invocation_id,
            arguments_sha256="a" * 64,
            expires_at=expires,
        )
    request = ApprovalRequest(
        request_id=request_id or uuid4(),
        run_id=uuid4(),
        session_id=uuid4(),
        invocation_id=invocation_id,
        tool_name="mail.send",
        definition_identity=1,
        required_scopes=frozenset({"mail.send"}),
        risk_level=ToolRiskLevel.HIGH,
        policy_effect=PolicyEffect.APPROVAL_REQUIRED,
        policy_reason=PolicyReason.APPROVAL_REQUIRED,
        arguments_sha256="a" * 64,
        authorization_sha256="b" * 64,
        expires_at=expires,
        owner_id=owner,
        tenant_id=uuid4(),
        instance_id=uuid4(),
        preview=preview if with_exact else None,
    )
    return request, preview, invocation_id


def setup(
    *,
    authenticator: LocalOwnerAuthenticator | None = None,
    local_only_required: bool = True,
    exact: bool = True,
) -> tuple[
    LocalApprovalBroker,
    InMemoryApprovalStore,
    FakeClock,
    FakeAuthenticator,
    ApprovalRequest,
    ApprovalPreview,
    LocalApprovalChallenge,
    str,
]:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    clock = FakeClock(now)
    store = InMemoryApprovalStore()
    auth: FakeAuthenticator = (
        authenticator if isinstance(authenticator, FakeAuthenticator) else FakeAuthenticator()
    )
    broker = LocalApprovalBroker(
        host_id=HOST,
        store=store,
        authenticator=auth if authenticator is None else authenticator,
        clock=clock,
        rng=random.Random(1234),
        local_only_required=local_only_required,
    )
    request, preview, _ = make_preview(now=now, with_exact=exact)
    challenge, hint = broker.prepare(
        request,
        preview,
        owner_id=OWNER,
        policy_version="pol-v1",
        grant_version=1,
        ttl=timedelta(minutes=5),
    )
    return broker, store, clock, auth, request, preview, challenge, hint


def test_prepare_hint_is_generic_and_contains_no_preview_content() -> None:
    _, _, _, _, _, preview, challenge, hint = setup()
    assert CHANNEL_SECRET_TEXT not in hint
    assert "user@example.test" not in hint
    assert "Sends an email" not in hint
    assert preview.tool_name not in hint
    assert challenge.nonce.hex() not in hint
    assert challenge.action_digest not in hint
    assert str(challenge.challenge_id) in hint
    assert HOST in hint
    assert "Local confirmation required on" in hint
    assert len(challenge.nonce) == 32


def test_remote_hint_never_approves_and_does_not_mutate_state() -> None:
    broker, store, _, _, request, preview, _, _ = setup()
    hint = broker.remote_hint(str(request.request_id), {"approve": True, "text": "yes"})
    assert hint.approval_ref == str(request.request_id)
    assert "yes" not in hint.message.lower()
    assert "cannot approve" in hint.message.lower()
    assert broker.local_only_required is True
    # Store still holds the unconsumed request: a forged chat yes changed nothing.
    decision = ApprovalDecision(
        request_id=request.request_id,
        status=ApprovalStatus.APPROVED,
        authorization_sha256=request.authorization_sha256,
    )
    assert store.consume(request, preview, decision) is True


def test_decide_without_authenticated_session_is_denied() -> None:
    broker, _, _, auth, _, _, challenge, _ = setup()
    bad = LocalOwnerSession(session_id=uuid4(), owner_id=OWNER, host_id=HOST)
    with pytest.raises(LocalApprovalDenied):
        broker.decide(
            challenge.challenge_id,
            "allow",
            local_session=bad,
            presented_nonce=challenge.nonce,
            presented_action_digest=challenge.action_digest,
        )
    # Challenge is burned after a failed attempt.
    good = auth.issue(owner_id=OWNER, host_id=HOST)
    with pytest.raises(LocalApprovalDenied):
        broker.decide(
            challenge.challenge_id,
            "allow",
            local_session=good,
            presented_nonce=challenge.nonce,
            presented_action_digest=challenge.action_digest,
        )


def test_unavailable_authenticator_prepares_but_denies() -> None:
    broker, _, _, _, _, _, challenge, _ = setup(authenticator=UnavailableAuthenticator())
    assert isinstance(broker, LocalApprovalBroker)
    session = LocalOwnerSession(session_id=uuid4(), owner_id=OWNER, host_id=HOST)
    with pytest.raises(LocalApprovalDenied):
        broker.decide(
            challenge.challenge_id,
            "allow",
            local_session=session,
            presented_nonce=challenge.nonce,
            presented_action_digest=challenge.action_digest,
        )


def test_modified_preview_digest_mismatch_is_denied() -> None:
    broker, _, _, auth, _, _, challenge, _ = setup()
    session = auth.issue(owner_id=OWNER, host_id=HOST)
    with pytest.raises(LocalApprovalDenied):
        broker.decide(
            challenge.challenge_id,
            "allow",
            local_session=session,
            presented_nonce=challenge.nonce,
            presented_action_digest="f" * 64,
        )


def test_wrong_nonce_is_denied() -> None:
    broker, _, _, auth, _, _, challenge, _ = setup()
    session = auth.issue(owner_id=OWNER, host_id=HOST)
    with pytest.raises(LocalApprovalDenied):
        broker.decide(
            challenge.challenge_id,
            "allow",
            local_session=session,
            presented_nonce=b"\x00" * 32,
            presented_action_digest=challenge.action_digest,
        )


def test_wrong_owner_and_host_are_denied() -> None:
    broker, _, _, auth, _, _, challenge, _ = setup()
    other_owner = auth.issue(owner_id=uuid4(), host_id=HOST)
    with pytest.raises(LocalApprovalDenied):
        broker.decide(
            challenge.challenge_id,
            "allow",
            local_session=other_owner,
            presented_nonce=challenge.nonce,
            presented_action_digest=challenge.action_digest,
        )
    broker2, _, _, auth2, _, _, challenge2, _ = setup()
    other_host = auth2.issue(owner_id=OWNER, host_id="other-host")
    with pytest.raises(LocalApprovalDenied):
        broker2.decide(
            challenge2.challenge_id,
            "allow",
            local_session=other_host,
            presented_nonce=challenge2.nonce,
            presented_action_digest=challenge2.action_digest,
        )


def test_changed_policy_or_grant_version_is_denied() -> None:
    broker, _, _, auth, _, _, challenge, _ = setup()
    session = auth.issue(owner_id=OWNER, host_id=HOST)
    broker.update_versions(OWNER, policy_version="pol-v2", grant_version=1)
    with pytest.raises(LocalApprovalDenied):
        broker.decide(
            challenge.challenge_id,
            "allow",
            local_session=session,
            presented_nonce=challenge.nonce,
            presented_action_digest=challenge.action_digest,
        )
    broker2, _, _, auth2, _, _, challenge2, _ = setup()
    broker2.update_versions(OWNER, policy_version="pol-v1", grant_version=2)
    session2 = auth2.issue(owner_id=OWNER, host_id=HOST)
    with pytest.raises(LocalApprovalDenied):
        broker2.decide(
            challenge2.challenge_id,
            "allow",
            local_session=session2,
            presented_nonce=challenge2.nonce,
            presented_action_digest=challenge2.action_digest,
        )


def test_expired_challenge_is_denied() -> None:
    broker, _, clock, auth, _, _, challenge, _ = setup()
    session = auth.issue(owner_id=OWNER, host_id=HOST)
    clock.now = challenge.expires_at
    with pytest.raises(LocalApprovalDenied):
        broker.decide(
            challenge.challenge_id,
            "allow",
            local_session=session,
            presented_nonce=challenge.nonce,
            presented_action_digest=challenge.action_digest,
        )


def test_valid_local_decision_records_exactly_one_approval_and_blocks_replay() -> None:
    broker, store, _, auth, request, preview, challenge, _ = setup()
    session = auth.issue(owner_id=OWNER, host_id=HOST)
    decision = broker.decide(
        challenge.challenge_id,
        "allow",
        local_session=session,
        presented_nonce=challenge.nonce,
        presented_action_digest=challenge.action_digest,
    )
    assert decision.status is ApprovalStatus.APPROVED
    assert decision.request_id == request.request_id
    assert decision.authorization_sha256 == request.authorization_sha256
    assert decision.execution_id == request.invocation_id
    assert decision.preview_sha256 == approval_preview_digest(preview)
    assert decision.approver_principal_id == request.owner_id
    # Consumed exactly once by the store.
    with pytest.raises(LocalApprovalDenied):
        broker.decide(
            challenge.challenge_id,
            "allow",
            local_session=session,
            presented_nonce=challenge.nonce,
            presented_action_digest=challenge.action_digest,
        )
    assert (
        store.consume(
            request,
            preview,
            ApprovalDecision(
                request_id=request.request_id,
                status=ApprovalStatus.APPROVED,
                authorization_sha256=request.authorization_sha256,
            ),
        )
        is False
    )


def test_explicit_deny_returns_denied_and_revokes() -> None:
    broker, store, _, auth, request, preview, challenge, _ = setup()
    session = auth.issue(owner_id=OWNER, host_id=HOST)
    decision = broker.decide(
        challenge.challenge_id,
        "deny",
        local_session=session,
        presented_nonce=challenge.nonce,
        presented_action_digest=challenge.action_digest,
    )
    assert decision.status is ApprovalStatus.DENIED
    assert (
        store.consume(
            request,
            preview,
            ApprovalDecision(
                request_id=request.request_id,
                status=ApprovalStatus.APPROVED,
                authorization_sha256=request.authorization_sha256,
            ),
        )
        is False
    )


def test_invalidate_makes_challenge_unusable() -> None:
    broker, _, _, auth, request, _, challenge, _ = setup()
    broker.invalidate(request.request_id)
    session = auth.issue(owner_id=OWNER, host_id=HOST)
    with pytest.raises(LocalApprovalDenied):
        broker.decide(
            challenge.challenge_id,
            "allow",
            local_session=session,
            presented_nonce=challenge.nonce,
            presented_action_digest=challenge.action_digest,
        )


def test_invalidate_for_binding_makes_challenge_unusable() -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    clock = FakeClock(now)
    store = InMemoryApprovalStore()
    auth = FakeAuthenticator()
    broker = LocalApprovalBroker(
        host_id=HOST,
        store=store,
        authenticator=auth,
        clock=clock,
        rng=random.Random(7),
    )
    request, preview, _ = make_preview(now=now)
    binding_id = uuid4()
    challenge, _ = broker.prepare(
        request,
        preview,
        owner_id=OWNER,
        policy_version="pol-v1",
        grant_version=1,
        ttl=timedelta(minutes=1),
        binding_id=binding_id,
    )
    broker.invalidate_for_binding(binding_id)
    session = auth.issue(owner_id=OWNER, host_id=HOST)
    with pytest.raises(LocalApprovalDenied):
        broker.decide(
            challenge.challenge_id,
            "allow",
            local_session=session,
            presented_nonce=challenge.nonce,
            presented_action_digest=challenge.action_digest,
        )


def test_prepare_rejects_overlong_ttl_and_mismatched_preview() -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    store = InMemoryApprovalStore()
    broker = LocalApprovalBroker(
        host_id=HOST,
        store=store,
        authenticator=FakeAuthenticator(),
        clock=FakeClock(now),
        rng=random.Random(1),
    )
    request, preview, _ = make_preview(now=now)
    with pytest.raises(ValueError):
        broker.prepare(
            request,
            preview,
            owner_id=OWNER,
            policy_version="pol-v1",
            grant_version=1,
            ttl=timedelta(minutes=6),
        )
    with pytest.raises(ValueError):
        broker.prepare(
            request,
            preview,
            owner_id=uuid4(),
            policy_version="pol-v1",
            grant_version=1,
            ttl=timedelta(minutes=1),
        )
    modified = preview.model_copy(update={"tool_name": "other.tool"})
    with pytest.raises(ValueError):
        broker.prepare(
            request,
            modified,
            owner_id=OWNER,
            policy_version="pol-v1",
            grant_version=1,
            ttl=timedelta(minutes=1),
        )


def test_challenge_rejects_short_nonce() -> None:
    with pytest.raises(ValidationError):
        LocalApprovalChallenge(
            challenge_id=uuid4(),
            owner_id=OWNER,
            host_id=HOST,
            approval_id=uuid4(),
            action_digest="a" * 64,
            policy_version="pol-v1",
            grant_version=1,
            expires_at=datetime.now(UTC),
            nonce=b"short",
        )
