"""Replay, stale approval/digest/epoch and single-use dispatch claim controls."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from yantra.config import ConfigError, ConfigLayer, ConfigRegistry
from yantra.core.identity import Principal, TrustLevel
from yantra.storage.effect_contract import (
    ApprovalConsumption,
    ApprovalState,
    AttemptState,
    AuthorizeAttemptReceipt,
    AuthorizeAttemptRequest,
    DispatchClaim,
    EffectBinding,
    EffectState,
    LeaseFence,
    LogicalEffect,
    RedeemClaimRequest,
)
from yantra.storage.effect_sql import (
    EffectJournalConflict,
    EffectJournalDenied,
    TrustedAuthority,
    authorize_effect_attempt,
    ensure_effect_journal_schema,
    redeem_effect_claim,
)
from yantra.tools.approvals import (
    ApprovalDecision,
    ApprovalPreview,
    ApprovalRequest,
    ApprovalStatus,
    InMemoryApprovalStore,
    approval_preview_digest,
)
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

# ---------------------------------------------------------------------------
# Trusted one-time approval store
# ---------------------------------------------------------------------------

NOW = datetime.now(UTC)
EXPIRES = NOW + timedelta(minutes=5)
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64


def _preview(execution_id: UUID, expires_at: datetime = EXPIRES) -> ApprovalPreview:
    return ApprovalPreview(
        tool_name="secure.overwrite",
        tool_version=3,
        required_scopes=frozenset({"filesystem.write"}),
        arguments=(),
        consequences="The run policy requires trusted approval for this tool call.",
        execution_id=execution_id,
        arguments_sha256=DIGEST_A,
        expires_at=expires_at,
    )


def _approval_request(
    *,
    expires_at: datetime = EXPIRES,
    with_preview: bool = True,
) -> ApprovalRequest:
    invocation = uuid4()
    return ApprovalRequest(
        request_id=uuid4(),
        run_id=uuid4(),
        session_id=uuid4(),
        invocation_id=invocation,
        tool_name="secure.overwrite",
        definition_identity=1,
        required_scopes=frozenset({"filesystem.write"}),
        risk_level=ToolRiskLevel.HIGH,
        policy_effect=PolicyEffect.APPROVAL_REQUIRED,
        policy_reason=PolicyReason.APPROVAL_REQUIRED,
        arguments_sha256=DIGEST_A,
        authorization_sha256=DIGEST_B,
        expires_at=expires_at,
        preview=_preview(invocation, expires_at) if with_preview else None,
    )


def _decision(
    request: ApprovalRequest,
    *,
    status: ApprovalStatus = ApprovalStatus.APPROVED,
    authorization_sha256: str = DIGEST_B,
    execution_id: UUID | None = None,
    preview_sha256: str | None = None,
) -> ApprovalDecision:
    return ApprovalDecision(
        request_id=request.request_id,
        status=status,
        authorization_sha256=authorization_sha256,
        execution_id=execution_id,
        preview_sha256=preview_sha256,
    )


def test_one_time_approval_cannot_be_replayed() -> None:
    store = InMemoryApprovalStore()
    request = _approval_request()
    definition = object()
    store.register(request, definition)
    assert request.preview is not None
    decision = _decision(
        request,
        execution_id=request.invocation_id,
        preview_sha256=approval_preview_digest(request.preview),
    )
    assert store.consume(request, definition, decision) is True
    assert store.consume(request, definition, decision) is False


def test_revoked_or_denied_approval_is_not_consumable() -> None:
    store = InMemoryApprovalStore()
    request = _approval_request()
    definition = object()
    store.register(request, definition)
    store.revoke(request.request_id)
    assert store.consume(request, definition, _decision(request)) is False

    other = _approval_request()
    store.register(other, definition)
    denied = _decision(other, status=ApprovalStatus.DENIED)
    assert store.consume(other, definition, denied) is False
    assert store.consume(other, definition, _decision(other)) is True


def test_stale_approval_expiry_and_preview_digest_are_refused() -> None:
    store = InMemoryApprovalStore()
    expired = _approval_request(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    expired_definition = object()
    store.register(expired, expired_definition)
    assert store.consume(expired, expired_definition, _decision(expired)) is False

    request = _approval_request()
    definition = object()
    store.register(request, definition)
    stale_digest = _decision(request, preview_sha256="0" * 64)
    assert store.consume(request, definition, stale_digest) is False
    # A rejected stale attempt does not consume the single-use record.
    assert request.preview is not None
    fresh = _decision(
        request,
        execution_id=request.invocation_id,
        preview_sha256=approval_preview_digest(request.preview),
    )
    assert store.consume(request, definition, fresh) is True
    assert store.consume(request, definition, fresh) is False


# ---------------------------------------------------------------------------
# Durable dispatch claim journal
# ---------------------------------------------------------------------------

OWNER = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT = UUID("00000000-0000-4000-8000-0000000000a2")
OTHER_OWNER = UUID("00000000-0000-4000-8000-0000000000b1")
RUN = UUID("00000000-0000-4000-8000-0000000000a3")
TASK = UUID("00000000-0000-4000-8000-0000000000a4")
EFFECT = UUID("00000000-0000-4000-8000-0000000000a5")
INVOCATION = UUID("00000000-0000-4000-8000-0000000000a6")
CLAIM_ID = UUID("00000000-0000-4000-8000-0000000000a7")
HOLDER = UUID("00000000-0000-4000-8000-0000000000a8")
APPROVAL = UUID("00000000-0000-4000-8000-0000000000a9")
INSTANCE = UUID("00000000-0000-4000-8000-0000000000c1")

POLICY = "v1"
ACCOUNT = "synthetic-account"
SCOPE = "mail.draft.create"
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
T_EXPIRES = datetime(2026, 1, 1, 12, 5, tzinfo=UTC)
T_LATER = datetime(2026, 1, 1, 12, 10, tzinfo=UTC)
RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0001")


def _principal(*, owner: UUID = OWNER) -> Principal:
    return Principal(
        owner_id=owner,
        tenant_id=TENANT,
        instance_id=INSTANCE,
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def _trusted(*, now: datetime = T0, policy: str = POLICY, epoch: int = 3) -> TrustedAuthority:
    return TrustedAuthority(now=now, policy_version=policy, authority_epoch=epoch)


def _binding() -> EffectBinding:
    return EffectBinding(
        owner_id=OWNER,
        tenant_id=TENANT,
        run_id=RUN,
        task_id=TASK,
        account=ACCOUNT,
        policy_version=POLICY,
        authority_epoch=3,
    )


def _proposal() -> GrantProposal:
    return GrantProposal(
        tool_name="mail.create_draft",
        tool_version=1,
        effect_class=EffectClass.EXTERNAL_WRITE,
        required_scopes=frozenset({SCOPE}),
        resource=RESOURCE,
        account=ACCOUNT,
        arguments_sha256=DIGEST_A,
    )


def _decision_exact() -> ExactPolicyDecision:
    return ExactPolicyDecision(
        effect=PolicyEffect.ALLOW,
        reason=PolicyReason.ALLOWED,
        policy_version=POLICY,
        effective_scopes=frozenset({SCOPE}),
        proposal_digest=proposal_digest(_proposal(), POLICY),
        conditions=frozenset(),
    )


def _fence() -> LeaseFence:
    return LeaseFence(holder_id=HOLDER, fence=7, expires_at=T_LATER)


def _effect() -> LogicalEffect:
    return LogicalEffect(
        effect_id=EFFECT,
        binding=_binding(),
        effect_class=EffectClass.EXTERNAL_WRITE,
        target=RESOURCE,
        operation="mail.create_draft",
        proposal_digest=proposal_digest(_proposal(), POLICY),
        idempotency_reference=DIGEST_B,
        state=EffectState.PROPOSED,
        current_attempt_sequence=0,
    )


def _authorize_request() -> AuthorizeAttemptRequest:
    candidate = _proposal()
    return AuthorizeAttemptRequest(
        principal_id=OWNER,
        effect=_effect(),
        proposal=candidate,
        decision=_decision_exact(),
        approval=ApprovalConsumption(
            approval_id=APPROVAL,
            version=1,
            expires_at=T_EXPIRES,
            state=ApprovalState.GRANTED,
        ),
        lease_fence=_fence(),
        expected_version=0,
        authorized_at=T0,
        retry_authority=None,
    )


def _connection(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    ensure_effect_journal_schema(connection)
    return connection


def _authorize(connection: sqlite3.Connection) -> AuthorizeAttemptReceipt:
    connection.execute(
        "INSERT INTO effect_journal_lease"
        " (owner_id, tenant_id, run_id, holder_id, fence, expires_at,"
        " policy_version, authority_epoch)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (str(OWNER), str(TENANT), str(RUN), str(HOLDER), 7, T_LATER.isoformat(), POLICY, 3),
    )
    connection.execute(
        "INSERT INTO effect_journal_approval"
        " (owner_id, tenant_id, approval_id, version, state, expires_at,"
        " run_id, task_id, proposal_digest, policy_version, authority_epoch)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(OWNER),
            str(TENANT),
            str(APPROVAL),
            1,
            "granted",
            T_EXPIRES.isoformat(),
            str(RUN),
            str(TASK),
            proposal_digest(_proposal(), POLICY),
            POLICY,
            3,
        ),
    )
    return authorize_effect_attempt(
        connection,
        principal=_principal(),
        request=_authorize_request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=_trusted,
    )


def _redeem_request(claim: DispatchClaim) -> RedeemClaimRequest:
    return RedeemClaimRequest(
        effect_id=claim.effect_id,
        invocation_id=claim.invocation_id,
        attempt_sequence=claim.attempt_sequence,
        claim=claim,
        lease_fence=claim.lease_fence,
        expected_policy_version=POLICY,
        redeemed_at=T0,
    )


def _rows(connection: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    connection.row_factory = sqlite3.Row
    return list(connection.execute(f"SELECT * FROM {table}").fetchall())


def test_dispatch_claim_replay_never_mints_a_second_permit(tmp_path: Path) -> None:
    connection = _connection(tmp_path / "journal.sqlite3")
    try:
        authorized = _authorize(connection)
        request = _redeem_request(authorized.claim)
        receipt = redeem_effect_claim(
            connection,
            principal=_principal(),
            request=request,
            sample_authority=_trusted,
        )
        assert receipt.attempt_state is AttemptState.REDEEMED
        with pytest.raises(EffectJournalConflict, match="already been redeemed"):
            redeem_effect_claim(
                connection,
                principal=_principal(),
                request=request,
                sample_authority=_trusted,
            )
        assert len(_rows(connection, "effect_journal_outbound_intent")) == 1
        approval = _rows(connection, "effect_journal_approval")[0]
        assert approval["state"] == "consumed"
    finally:
        connection.close()


def test_stale_digest_and_epoch_deny_dispatch_without_writes(tmp_path: Path) -> None:
    connection = _connection(tmp_path / "journal.sqlite3")
    try:
        authorized = _authorize(connection)
        changed = authorized.claim.model_copy(update={"claim_id": uuid4()})
        with pytest.raises(EffectJournalConflict, match="persisted claim"):
            redeem_effect_claim(
                connection,
                principal=_principal(),
                request=_redeem_request(changed),
                sample_authority=_trusted,
            )
        with pytest.raises(EffectJournalDenied, match="authority epoch is stale"):
            redeem_effect_claim(
                connection,
                principal=_principal(),
                request=_redeem_request(authorized.claim),
                sample_authority=lambda: _trusted(epoch=4),
            )
        with pytest.raises(EffectJournalDenied, match="policy version is stale"):
            redeem_effect_claim(
                connection,
                principal=_principal(),
                request=_redeem_request(authorized.claim),
                sample_authority=lambda: _trusted(policy="v2"),
            )
        assert _rows(connection, "effect_journal_outbound_intent") == []
        assert _rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"
        # Cross-owner redemption of the same claim is denied as well.
        with pytest.raises(EffectJournalDenied, match="principal"):
            redeem_effect_claim(
                connection,
                principal=_principal(owner=OTHER_OWNER),
                request=_redeem_request(authorized.claim),
                sample_authority=_trusted,
            )
        assert _rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"
    finally:
        connection.close()


def test_invalid_config_reload_preserves_epoch_and_constraints() -> None:
    registry = ConfigRegistry(
        layers={ConfigLayer.OWNER: {"runtime": {"max_parallel_tasks": 4}}},
        host_detector=lambda: {},
    )
    first = registry.current()
    assert first.epoch == 1
    with pytest.raises(ConfigError):
        registry.reload(layers={ConfigLayer.OWNER: {"runtime": {"max_parallel_tasks": 0}}})
    assert registry.epoch == 1
    assert registry.current() is first
