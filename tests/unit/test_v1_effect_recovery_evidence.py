"""Read-only recovery evidence snapshots over the SQLite effect journal.

Covers dream_build.md 13.1/13.4 recovery evidence: a complete bounded
owner/tenant/run snapshot, conservative classification of every crash
boundary, and the refusal to infer an empty scope from an unreadable one.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.storage.effect_contract import (
    ApprovalConsumption,
    ApprovalState,
    AttemptState,
    AuthorizeAttemptReceipt,
    AuthorizeAttemptRequest,
    DispatchClaimState,
    EffectBinding,
    EffectEvidence,
    EffectState,
    EvidenceKind,
    LeaseFence,
    LogicalEffect,
    OutboundIntent,
    ReceiptOutcome,
    RedeemClaimRequest,
    RetryAuthority,
    SettleAttemptRequest,
    SettlementReceipt,
    UncertaintyReason,
)
from yantra.storage.effect_sql import (
    EffectJournalDenied,
    EffectJournalRecoveryError,
    PreDispatchFailureRequest,
    RecoveryAttemptEvidenceClass,
    RecoveryEffectScope,
    RecoveryJournalSnapshot,
    TrustedAuthority,
    authorize_effect_attempt,
    ensure_effect_journal_schema,
    read_effect_recovery_evidence,
    record_pre_dispatch_failure,
    redeem_effect_claim,
    settle_effect_attempt,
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

OWNER = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT = UUID("00000000-0000-4000-8000-0000000000a2")
OTHER_OWNER = UUID("00000000-0000-4000-8000-0000000000b1")
OTHER_TENANT = UUID("00000000-0000-4000-8000-0000000000b2")
RUN = UUID("00000000-0000-4000-8000-0000000000a3")
TASK = UUID("00000000-0000-4000-8000-0000000000a4")
EFFECT = UUID("00000000-0000-4000-8000-0000000000a5")
INVOCATION = UUID("00000000-0000-4000-8000-0000000000a6")
CLAIM_ID = UUID("00000000-0000-4000-8000-0000000000a7")
HOLDER = UUID("00000000-0000-4000-8000-0000000000a8")
APPROVAL = UUID("00000000-0000-4000-8000-0000000000a9")
SECOND_INVOCATION = UUID("00000000-0000-4000-8000-0000000000d6")
SECOND_CLAIM_ID = UUID("00000000-0000-4000-8000-0000000000d7")

POLICY = "v1"
ACCOUNT = "synthetic-account"
SCOPE = "mail.draft.create"
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
T_EXPIRES = datetime(2026, 1, 1, 12, 5, tzinfo=UTC)
T_LATER = datetime(2026, 1, 1, 12, 10, tzinfo=UTC)

RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0001")

JOURNAL_TABLES = (
    "effect_journal_effect",
    "effect_journal_lease",
    "effect_journal_approval",
    "effect_journal_retry_authority",
    "effect_journal_attempt",
    "effect_journal_outbound_intent",
    "effect_journal_event",
    "effect_journal_settlement",
    "effect_journal_observation",
    "effect_journal_predispatch_evidence",
    "effect_journal_batch_continuation",
)


def connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


def principal(*, owner: UUID = OWNER, tenant: UUID = TENANT) -> Principal:
    return Principal(
        owner_id=owner,
        tenant_id=tenant,
        instance_id=UUID("00000000-0000-4000-8000-0000000000c1"),
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def scope(*, owner: UUID = OWNER, tenant: UUID = TENANT, run: UUID = RUN) -> RecoveryEffectScope:
    return RecoveryEffectScope(owner_id=owner, tenant_id=tenant, run_id=run)


def binding(owner: UUID = OWNER, tenant: UUID = TENANT) -> EffectBinding:
    return EffectBinding(
        owner_id=owner,
        tenant_id=tenant,
        run_id=RUN,
        task_id=TASK,
        account=ACCOUNT,
        policy_version=POLICY,
        authority_epoch=3,
    )


def proposal() -> GrantProposal:
    return GrantProposal(
        tool_name="mail.create_draft",
        tool_version=1,
        effect_class=EffectClass.EXTERNAL_WRITE,
        required_scopes=frozenset({SCOPE}),
        resource=RESOURCE,
        account=ACCOUNT,
        arguments_sha256=DIGEST_A,
    )


def decision(candidate: GrantProposal) -> ExactPolicyDecision:
    return ExactPolicyDecision(
        effect=PolicyEffect.ALLOW,
        reason=PolicyReason.ALLOWED,
        policy_version=POLICY,
        effective_scopes=frozenset({SCOPE}),
        proposal_digest=proposal_digest(candidate, POLICY),
        conditions=frozenset(),
    )


EFFECT_PROPOSAL = proposal_digest(proposal(), POLICY)


def fence() -> LeaseFence:
    return LeaseFence(holder_id=HOLDER, fence=7, expires_at=T_LATER)


def effect_model(
    effect_id: UUID = EFFECT,
    *,
    state: EffectState = EffectState.PROPOSED,
    sequence: int = 0,
) -> LogicalEffect:
    return LogicalEffect(
        effect_id=effect_id,
        binding=binding(),
        effect_class=EffectClass.EXTERNAL_WRITE,
        target=RESOURCE,
        operation="mail.create_draft",
        proposal_digest=EFFECT_PROPOSAL,
        idempotency_reference=DIGEST_B,
        state=state,
        current_attempt_sequence=sequence,
    )


def authorize_request(
    *,
    effect: LogicalEffect | None = None,
    expected_version: int = 0,
    retry: RetryAuthority | None = None,
) -> AuthorizeAttemptRequest:
    candidate = proposal()
    return AuthorizeAttemptRequest(
        principal_id=OWNER,
        effect=effect or effect_model(),
        proposal=candidate,
        decision=decision(candidate),
        approval=ApprovalConsumption(
            approval_id=APPROVAL,
            version=1,
            expires_at=T_EXPIRES,
            state=ApprovalState.GRANTED,
        ),
        lease_fence=fence(),
        expected_version=expected_version,
        authorized_at=T0,
        retry_authority=retry,
    )


def retry_authority() -> RetryAuthority:
    return RetryAuthority(
        proposal_digest=EFFECT_PROPOSAL,
        policy_version=POLICY,
        max_attempts=4,
        expires_at=T_LATER,
    )


def seed_lease(connection: sqlite3.Connection) -> None:
    connection.execute(
        "INSERT INTO effect_journal_lease"
        " (owner_id, tenant_id, run_id, holder_id, fence, expires_at,"
        " policy_version, authority_epoch)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (str(OWNER), str(TENANT), str(RUN), str(HOLDER), 7, T_LATER.isoformat(), POLICY, 3),
    )


def seed_approval(connection: sqlite3.Connection) -> None:
    connection.execute(
        "INSERT INTO effect_journal_approval"
        " (owner_id, tenant_id, approval_id, version, state, expires_at,"
        " run_id, task_id, proposal_digest, policy_version, authority_epoch,"
        " invocation_id, provisioned_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(OWNER),
            str(TENANT),
            str(APPROVAL),
            1,
            "granted",
            T_EXPIRES.isoformat(),
            str(RUN),
            str(TASK),
            EFFECT_PROPOSAL,
            POLICY,
            3,
            str(INVOCATION),
            T0.isoformat(),
        ),
    )


def seed_retry_authority(connection: sqlite3.Connection) -> None:
    connection.execute(
        "INSERT INTO effect_journal_retry_authority"
        " (owner_id, tenant_id, effect_id, proposal_digest, policy_version,"
        " max_attempts, expires_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (str(OWNER), str(TENANT), str(EFFECT), EFFECT_PROPOSAL, POLICY, 4, T_LATER.isoformat()),
    )


def authorize(connection: sqlite3.Connection) -> AuthorizeAttemptReceipt:
    seed_lease(connection)
    seed_approval(connection)
    return authorize_effect_attempt(
        connection,
        principal=principal(),
        request=authorize_request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=lambda: TrustedAuthority(now=T0, policy_version=POLICY, authority_epoch=3),
    )


def redeem(connection: sqlite3.Connection, authorized: AuthorizeAttemptReceipt) -> None:
    redeem_effect_claim(
        connection,
        principal=principal(),
        request=RedeemClaimRequest(
            effect_id=authorized.claim.effect_id,
            invocation_id=authorized.claim.invocation_id,
            attempt_sequence=authorized.claim.attempt_sequence,
            claim=authorized.claim,
            lease_fence=authorized.claim.lease_fence,
            expected_policy_version=POLICY,
            redeemed_at=T0,
        ),
        sample_authority=lambda: TrustedAuthority(now=T0, policy_version=POLICY, authority_epoch=3),
    )


def predispatch(connection: sqlite3.Connection, authorized: AuthorizeAttemptReceipt) -> None:
    record_pre_dispatch_failure(
        connection,
        principal=principal(),
        request=PreDispatchFailureRequest(
            binding=authorized.claim.binding,
            effect_id=authorized.claim.effect_id,
            invocation_id=authorized.claim.invocation_id,
            attempt_sequence=authorized.claim.attempt_sequence,
            claim_digest=authorized.claim.digest(),
            expected_version=1,
            lease_fence=authorized.claim.lease_fence,
            evidence=EffectEvidence(
                kind=EvidenceKind.PRE_DISPATCH_FAILED,
                evidence_digest=DIGEST_C,
                observed_at=T0,
                trusted_executor=True,
            ),
        ),
        sample_authority=lambda: TrustedAuthority(
            now=T0 + timedelta(seconds=2), policy_version=POLICY, authority_epoch=3
        ),
    )


def settle_evidence(outcome: ReceiptOutcome) -> EffectEvidence:
    if outcome is ReceiptOutcome.FAILED:
        return EffectEvidence(
            kind=EvidenceKind.PRE_DISPATCH_FAILED,
            evidence_digest=DIGEST_B,
            observed_at=T0,
            provider_reference=None,
            trusted_executor=True,
        )
    kind = {
        ReceiptOutcome.ACCEPTED: EvidenceKind.PROVIDER_ACKNOWLEDGED,
        ReceiptOutcome.CONFIRMED: EvidenceKind.PROVIDER_CONFIRMED,
        ReceiptOutcome.PARTIAL: EvidenceKind.PROVIDER_ACKNOWLEDGED,
        ReceiptOutcome.UNKNOWN: EvidenceKind.DISPATCH_UNCERTAIN,
    }[outcome]
    return EffectEvidence(
        kind=kind,
        evidence_digest=DIGEST_C,
        observed_at=T0,
        provider_reference="provider-message-1",
        trusted_executor=False,
    )


def settle(
    connection: sqlite3.Connection,
    authorized: AuthorizeAttemptReceipt,
    outcome: ReceiptOutcome = ReceiptOutcome.ACCEPTED,
) -> None:
    claim = authorized.claim
    settle_effect_attempt(
        connection,
        principal=principal(),
        request=SettleAttemptRequest(
            binding=claim.binding,
            effect_id=claim.effect_id,
            invocation_id=claim.invocation_id,
            attempt_sequence=claim.attempt_sequence,
            claim_digest=claim.digest(),
            expected_attempt_state=AttemptState.REDEEMED,
            receipt=SettlementReceipt(
                effect_id=claim.effect_id,
                invocation_id=claim.invocation_id,
                attempt_sequence=claim.attempt_sequence,
                claim_digest=claim.digest(),
                outcome=outcome,
                evidence=settle_evidence(outcome),
                uncertainty_reason=(
                    UncertaintyReason.RECEIPT_NOT_RECORDED
                    if outcome is ReceiptOutcome.UNKNOWN
                    else None
                ),
                settled_at=T0,
            ),
            expected_version=2,
            continuation=None,
        ),
        sample_authority=lambda: TrustedAuthority(now=T0, policy_version=POLICY, authority_epoch=3),
    )


def read(
    connection: sqlite3.Connection,
    *,
    candidate: RecoveryEffectScope | None = None,
) -> RecoveryJournalSnapshot:
    """Read the recovery snapshot for the fixture principal and scope."""
    return read_effect_recovery_evidence(
        connection,
        principal=principal(),
        scope=candidate or scope(),
    )


def rows(connection: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    connection.row_factory = sqlite3.Row
    return list(connection.execute(f"SELECT * FROM {table}").fetchall())


def journal_dump(connection: sqlite3.Connection) -> dict[str, list[tuple[object, ...]]]:
    return {
        table: [tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid")]
        for table in JOURNAL_TABLES
    }


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "effect-journal.sqlite3"


@pytest.fixture()
def connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = connect(db_path)
    ensure_effect_journal_schema(connection)
    yield connection
    connection.close()


def test_authorized_claim_is_unresolved_before_revocation_proof(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)

    snapshot = read(connection)

    assert snapshot.scope == scope()
    assert len(snapshot.effects) == 1
    effect_snapshot = snapshot.effects[0]
    assert effect_snapshot.effect_id == EFFECT
    assert effect_snapshot.effect_state is EffectState.AUTHORIZED
    assert effect_snapshot.version == 1
    assert effect_snapshot.current_attempt_sequence == 1
    assert effect_snapshot.binding == binding()
    assert effect_snapshot.proposal_digest == EFFECT_PROPOSAL

    (attempt,) = effect_snapshot.attempts
    assert attempt.classification is RecoveryAttemptEvidenceClass.CLAIM_UNRESOLVED
    assert attempt.classification.is_resolved is False
    assert attempt.classification.requires_reconciliation is False
    assert attempt.attempt_state is AttemptState.CLAIMED
    assert attempt.claim_state is DispatchClaimState.ISSUED
    assert attempt.claim_digest == authorized.claim.digest()
    assert attempt.outbound_intent is None
    assert attempt.settlement is None
    assert attempt.predispatch_evidence is None
    assert attempt.completion_confirmed is False
    assert attempt.expires_at == authorized.claim.expires_at

    assert snapshot.attempts == (attempt,)
    assert snapshot.unresolved_attempts == (attempt,)
    assert snapshot.requires_reconciliation is False
    assert snapshot.awaiting_dispatch == ()

    (grant,) = snapshot.grants
    assert grant.approval_id == APPROVAL
    assert grant.state is ApprovalState.CONSUMED
    assert grant.consumed_at is not None
    assert grant.awaits_dispatch is False
    assert grant.proposal_digest == EFFECT_PROPOSAL

    assert snapshot.lease is not None
    assert snapshot.lease.fence == 7
    assert snapshot.lease.holder_id == HOLDER
    assert snapshot.lease.expires_at == T_LATER


def test_pre_dispatch_proof_is_the_only_proven_non_dispatch(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    predispatch(connection, authorized)

    snapshot = read(connection)

    (attempt,) = snapshot.attempts
    assert attempt.classification is RecoveryAttemptEvidenceClass.NO_EXTERNAL_REQUEST
    assert attempt.classification.is_resolved is True
    assert attempt.classification.requires_reconciliation is False
    assert attempt.attempt_state is AttemptState.PRE_DISPATCH_FAILED
    assert attempt.claim_state is DispatchClaimState.REVOKED
    assert attempt.outbound_intent is None
    assert attempt.settlement is None
    assert attempt.predispatch_evidence is not None
    assert attempt.predispatch_evidence.kind is EvidenceKind.PRE_DISPATCH_FAILED
    assert attempt.predispatch_evidence.trusted_executor is True
    assert attempt.predispatch_evidence.evidence_digest == DIGEST_C

    assert snapshot.unresolved_attempts == ()
    assert snapshot.requires_reconciliation is False
    assert snapshot.effects[0].effect_state is EffectState.AUTHORIZED
    assert snapshot.effects[0].version == 2


def test_bounded_retry_keeps_proof_and_new_claim_unresolved(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    predispatch(connection, authorized)
    seed_retry_authority(connection)
    authorize_effect_attempt(
        connection,
        principal=principal(),
        request=authorize_request(
            effect=effect_model(state=EffectState.AUTHORIZED, sequence=1),
            expected_version=2,
            retry=retry_authority(),
        ),
        invocation_id=SECOND_INVOCATION,
        claim_id=SECOND_CLAIM_ID,
        sample_authority=lambda: TrustedAuthority(
            now=T0 + timedelta(seconds=2), policy_version=POLICY, authority_epoch=3
        ),
    )

    snapshot = read(connection)

    effect_snapshot = snapshot.effects[0]
    assert effect_snapshot.current_attempt_sequence == 2
    assert effect_snapshot.effect_state is EffectState.AUTHORIZED
    assert effect_snapshot.version == 3
    assert [attempt.attempt_sequence for attempt in snapshot.attempts] == [1, 2]
    assert [attempt.classification for attempt in snapshot.attempts] == [
        RecoveryAttemptEvidenceClass.NO_EXTERNAL_REQUEST,
        RecoveryAttemptEvidenceClass.CLAIM_UNRESOLVED,
    ]
    assert [attempt.invocation_id for attempt in snapshot.attempts] == [
        INVOCATION,
        SECOND_INVOCATION,
    ]
    assert snapshot.unresolved_attempts == (snapshot.attempts[1],)
    assert [(grant.state, grant.version) for grant in snapshot.grants] == [
        (ApprovalState.CONSUMED, 2)
    ]


def test_redeemed_attempt_without_receipt_stays_unknown(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)

    snapshot = read(connection)

    (attempt,) = snapshot.attempts
    assert attempt.classification is RecoveryAttemptEvidenceClass.DISPATCH_UNSETTLED
    assert attempt.classification.is_resolved is False
    assert attempt.classification.requires_reconciliation is True
    assert attempt.attempt_state is AttemptState.REDEEMED
    assert attempt.claim_state is DispatchClaimState.REDEEMED
    assert attempt.outbound_intent is not None
    assert attempt.outbound_intent.claim_digest == authorized.claim.digest()
    assert attempt.outbound_intent.attempt_sequence == 1
    assert attempt.settlement is None
    assert attempt.completion_confirmed is False

    assert snapshot.requires_reconciliation is True
    assert snapshot.unresolved_attempts == (attempt,)
    assert snapshot.effects[0].effect_state is EffectState.IN_PROGRESS
    assert snapshot.effects[0].version == 2


def test_explicitly_unknown_attempt_is_unresolved(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    connection.execute("UPDATE effect_journal_attempt SET state = ?", (AttemptState.UNKNOWN.value,))

    snapshot = read(connection)

    (attempt,) = snapshot.attempts
    assert attempt.classification is RecoveryAttemptEvidenceClass.UNKNOWN
    assert attempt.classification.is_resolved is False
    assert attempt.classification.requires_reconciliation is True
    assert attempt.claim_state is DispatchClaimState.REDEEMED
    assert snapshot.requires_reconciliation is True


def test_granted_approval_without_attempt_is_the_before_a_boundary(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection)
    seed_approval(connection)

    snapshot = read(connection)

    assert snapshot.effects == ()
    assert snapshot.attempts == ()
    assert snapshot.unresolved_attempts == ()
    assert snapshot.requires_reconciliation is False
    (grant,) = snapshot.grants
    assert grant.state is ApprovalState.GRANTED
    assert grant.version == 1
    assert grant.consumed_at is None
    assert grant.awaits_dispatch is True
    assert grant.invocation_id == INVOCATION
    assert grant.effect_id is None
    assert grant.expires_at == T_EXPIRES
    assert snapshot.awaiting_dispatch == (grant,)
    assert snapshot.lease is not None


def test_accepted_receipt_requires_reconciliation_before_completion(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    settle(connection, authorized, ReceiptOutcome.ACCEPTED)

    snapshot = read(connection)

    (attempt,) = snapshot.attempts
    assert attempt.classification is RecoveryAttemptEvidenceClass.ACCEPTED
    assert attempt.classification.is_resolved is False
    assert attempt.classification.requires_reconciliation is True
    assert attempt.attempt_state is AttemptState.RECEIPT_RECORDED
    assert attempt.completion_confirmed is False
    assert attempt.settlement is not None
    assert attempt.settlement.outcome is ReceiptOutcome.ACCEPTED
    assert attempt.settlement.completion_confirmed is False
    assert snapshot.requires_reconciliation is True
    assert snapshot.effects[0].effect_state is EffectState.ACCEPTED


def test_confirmed_receipt_is_a_resolved_completion(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    settle(connection, authorized, ReceiptOutcome.CONFIRMED)

    snapshot = read(connection)

    (attempt,) = snapshot.attempts
    assert attempt.classification is RecoveryAttemptEvidenceClass.CONFIRMED
    assert attempt.classification.is_resolved is True
    assert attempt.completion_confirmed is True
    assert attempt.settlement is not None
    assert attempt.settlement.completion_confirmed is True
    assert snapshot.unresolved_attempts == ()
    assert snapshot.requires_reconciliation is False
    assert snapshot.effects[0].effect_state is EffectState.CONFIRMED


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (ReceiptOutcome.PARTIAL, RecoveryAttemptEvidenceClass.PARTIAL),
        (ReceiptOutcome.FAILED, RecoveryAttemptEvidenceClass.FAILED),
    ],
)
def test_partial_and_failed_receipts_are_resolved_but_never_completion(
    connection: sqlite3.Connection,
    outcome: ReceiptOutcome,
    expected: RecoveryAttemptEvidenceClass,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    settle(connection, authorized, outcome)

    snapshot = read(connection)

    (attempt,) = snapshot.attempts
    assert attempt.classification is expected
    assert attempt.classification.is_resolved is True
    assert attempt.completion_confirmed is False
    assert attempt.settlement is not None
    assert snapshot.requires_reconciliation is False
    assert snapshot.effects[0].effect_state is EffectState(outcome.value)


def seed_effect_row(
    connection: sqlite3.Connection, effect_id: UUID, *, created_at: datetime = T0
) -> None:
    model = effect_model(effect_id)
    connection.execute(
        "INSERT INTO effect_journal_effect ("
        " owner_id, tenant_id, effect_id, run_id, task_id, account, policy_version,"
        " authority_epoch, effect_class, target_kind, target_identifier, operation,"
        " proposal_digest, idempotency_reference, state, current_attempt_sequence,"
        " version, binding_digest, effect_digest, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(OWNER),
            str(TENANT),
            str(effect_id),
            str(RUN),
            str(TASK),
            ACCOUNT,
            POLICY,
            3,
            EffectClass.EXTERNAL_WRITE.value,
            RESOURCE.kind.value,
            RESOURCE.identifier,
            "mail.create_draft",
            EFFECT_PROPOSAL,
            DIGEST_B,
            EffectState.PROPOSED.value,
            0,
            1,
            model.binding.digest(),
            model.digest(),
            created_at.isoformat(),
            created_at.isoformat(),
        ),
    )


def test_owner_and_tenant_scope_are_authenticated_and_exact(
    connection: sqlite3.Connection,
) -> None:
    authorize(connection)

    with pytest.raises(EffectJournalDenied, match="recovery scope"):
        read_effect_recovery_evidence(
            connection,
            principal=principal(owner=OTHER_OWNER),
            scope=scope(),
        )
    with pytest.raises(EffectJournalDenied, match="recovery scope"):
        read_effect_recovery_evidence(
            connection,
            principal=principal(),
            scope=scope(owner=OTHER_OWNER),
        )

    other_tenant = read_effect_recovery_evidence(
        connection,
        principal=principal(tenant=OTHER_TENANT),
        scope=scope(tenant=OTHER_TENANT),
    )
    assert other_tenant.effects == ()
    assert other_tenant.grants == ()
    assert other_tenant.lease is None

    other_run = read(connection, candidate=scope(run=UUID(int=0x9999)))
    assert other_run.effects == ()
    assert other_run.grants == ()

    own = read(connection)
    assert len(own.effects) == 1


def test_effect_rows_are_returned_completely_in_creation_order(
    connection: sqlite3.Connection,
) -> None:
    first = UUID("00000000-0000-4000-8000-0000000000e1")
    second = UUID("00000000-0000-4000-8000-0000000000e2")
    third = UUID("00000000-0000-4000-8000-0000000000e3")
    seed_effect_row(connection, second, created_at=T0 + timedelta(seconds=2))
    seed_effect_row(connection, first, created_at=T0)
    seed_effect_row(connection, third, created_at=T0 + timedelta(seconds=1))

    snapshot = read(connection)

    assert [effect.effect_id for effect in snapshot.effects] == [first, third, second]
    assert all(effect.attempts == () for effect in snapshot.effects)
    assert snapshot.attempts == ()
    assert snapshot.grants == ()


def test_effect_limit_is_refused_instead_of_truncated(connection: sqlite3.Connection) -> None:
    for offset in range(257):
        seed_effect_row(connection, UUID(int=0x2000 + offset))

    with pytest.raises(EffectJournalRecoveryError, match="bounded effect limit"):
        read(connection)


def test_attempt_limit_is_refused_instead_of_truncated(
    connection: sqlite3.Connection,
) -> None:
    authorize(connection)
    for sequence in range(2, 10):
        connection.execute(
            "INSERT INTO effect_journal_attempt ("
            " owner_id, tenant_id, effect_id, sequence, invocation_id, state,"
            " claim_id, claim_digest, proposal_digest, claim_issued_at,"
            " claim_expires_at, fence_holder_id, fence_token, fence_expires_at,"
            " approval_id, approval_version, authorization_digest, recorded_at,"
            " updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(OWNER),
                str(TENANT),
                str(EFFECT),
                sequence,
                str(UUID(int=0x3000 + sequence)),
                "claimed",
                str(UUID(int=0x3100 + sequence)),
                DIGEST_A,
                EFFECT_PROPOSAL,
                T0.isoformat(),
                T_EXPIRES.isoformat(),
                str(HOLDER),
                7,
                T_LATER.isoformat(),
                str(APPROVAL),
                1,
                DIGEST_A,
                T0.isoformat(),
                T0.isoformat(),
            ),
        )

    with pytest.raises(EffectJournalRecoveryError, match="bounded attempt evidence limit"):
        read(connection)


def test_redeemed_attempt_without_outbound_intent_is_unavailable(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    connection.execute("DELETE FROM effect_journal_outbound_intent")

    with pytest.raises(EffectJournalRecoveryError, match="without committed intent"):
        read(connection)


def test_claimed_attempt_with_outbound_intent_is_unavailable(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    intent = OutboundIntent(
        effect_id=EFFECT,
        invocation_id=INVOCATION,
        attempt_sequence=1,
        claim_digest=authorized.claim.digest(),
        target=RESOURCE,
        operation="mail.create_draft",
        idempotency_reference=DIGEST_B,
        created_at=T0,
    )
    connection.execute(
        "INSERT INTO effect_journal_outbound_intent ("
        " owner_id, tenant_id, effect_id, invocation_id, attempt_sequence,"
        " claim_digest, target_kind, target_identifier, operation,"
        " idempotency_reference, intent_digest, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(OWNER),
            str(TENANT),
            str(EFFECT),
            str(INVOCATION),
            1,
            intent.claim_digest,
            intent.target.kind.value,
            intent.target.identifier,
            intent.operation,
            intent.idempotency_reference,
            intent.digest(),
            T0.isoformat(),
        ),
    )

    with pytest.raises(EffectJournalRecoveryError, match="claimed attempt carries later"):
        read(connection)


def test_revoked_attempt_without_proof_is_unavailable(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    predispatch(connection, authorized)
    connection.execute("DELETE FROM effect_journal_predispatch_evidence")

    with pytest.raises(EffectJournalRecoveryError, match="no trusted pre-dispatch proof"):
        read(connection)


def test_predispatch_proof_cannot_predate_the_persisted_claim(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    predispatch(connection, authorized)
    connection.execute(
        "UPDATE effect_journal_predispatch_evidence SET observed_at = ?",
        ((authorized.claim.issued_at - timedelta(seconds=1)).isoformat(),),
    )

    with pytest.raises(EffectJournalRecoveryError, match="proof predates the claim"):
        read(connection)


def test_missing_observation_makes_recovery_unavailable(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    settle(connection, authorized, ReceiptOutcome.ACCEPTED)
    connection.execute("DELETE FROM effect_journal_observation")

    with pytest.raises(EffectJournalRecoveryError, match="missing its observation"):
        read(connection)


def test_tampered_receipt_evidence_makes_recovery_unavailable(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    settle(connection, authorized, ReceiptOutcome.ACCEPTED)
    connection.execute("UPDATE effect_journal_observation SET evidence_digest = ?", ("e" * 64,))

    with pytest.raises(EffectJournalRecoveryError, match="receipt digest does not match"):
        read(connection)


def test_effect_state_contradicting_attempt_evidence_is_unavailable(
    connection: sqlite3.Connection,
) -> None:
    authorize(connection)
    connection.execute(
        "UPDATE effect_journal_effect SET state = ?", (EffectState.IN_PROGRESS.value,)
    )

    with pytest.raises(EffectJournalRecoveryError, match="effect state contradicts"):
        read(connection)


def test_incomplete_attempt_series_is_unavailable(connection: sqlite3.Connection) -> None:
    authorize(connection)
    connection.execute("UPDATE effect_journal_effect SET current_attempt_sequence = 2")

    with pytest.raises(EffectJournalRecoveryError, match="attempt evidence is incomplete"):
        read(connection)


def test_recovery_read_never_writes(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    settle(connection, authorized, ReceiptOutcome.ACCEPTED)
    before = journal_dump(connection)
    changes = connection.total_changes

    snapshot = read(connection)

    assert len(snapshot.attempts) == 1
    assert journal_dump(connection) == before
    assert connection.total_changes == changes
    assert connection.in_transaction is False


def test_recovery_read_requires_an_idle_connection(connection: sqlite3.Connection) -> None:
    authorize(connection)
    connection.execute("BEGIN")
    try:
        with pytest.raises(EffectJournalRecoveryError, match="idle connection"):
            read(connection)
    finally:
        connection.execute("ROLLBACK")

    assert len(read(connection).effects) == 1


def test_unreadable_scope_is_not_reported_as_empty(connection: sqlite3.Connection) -> None:
    empty = read(connection)
    assert empty.effects == ()
    assert empty.grants == ()
    assert empty.lease is None

    authorize(connection)
    connection.execute("DROP TABLE effect_journal_settlement")

    with pytest.raises(EffectJournalRecoveryError, match="unavailable"):
        read(connection)
