"""Red-first SQLite transaction C (receipt settlement) fixtures for the effect journal."""

from __future__ import annotations

import sqlite3
import threading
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
    BatchContinuation,
    DispatchClaim,
    EffectBinding,
    EffectEvidence,
    EffectState,
    EvidenceKind,
    LeaseFence,
    LogicalEffect,
    ReceiptOutcome,
    RedeemClaimRequest,
    SettleAttemptReceipt,
    SettleAttemptRequest,
    SettlementReceipt,
    UncertaintyReason,
)
from yantra.storage.effect_sql import (
    EffectJournalConflict,
    EffectJournalDenied,
    TrustedAuthority,
    authorize_effect_attempt,
    ensure_effect_journal_schema,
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
OTHER_TASK = UUID("00000000-0000-4000-8000-0000000000b4")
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
DIGEST_C = "c" * 64
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
T_EXPIRES = datetime(2026, 1, 1, 12, 5, tzinfo=UTC)
T_LATER = datetime(2026, 1, 1, 12, 10, tzinfo=UTC)

RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0001")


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


def trusted(*, now: datetime = T0, policy: str = POLICY, epoch: int = 3) -> TrustedAuthority:
    return TrustedAuthority(now=now, policy_version=policy, authority_epoch=epoch)


def binding(**overrides: object) -> EffectBinding:
    values: dict[str, object] = {
        "owner_id": OWNER,
        "tenant_id": TENANT,
        "run_id": RUN,
        "task_id": TASK,
        "account": ACCOUNT,
        "policy_version": POLICY,
        "authority_epoch": 3,
    }
    values.update(overrides)
    return EffectBinding.model_validate(values)


def proposal(**overrides: object) -> GrantProposal:
    values: dict[str, object] = {
        "tool_name": "mail.create_draft",
        "tool_version": 1,
        "effect_class": EffectClass.EXTERNAL_WRITE,
        "required_scopes": frozenset({SCOPE}),
        "resource": RESOURCE,
        "account": ACCOUNT,
        "arguments_sha256": DIGEST_A,
    }
    values.update(overrides)
    return GrantProposal.model_validate(values)


def decision(candidate: GrantProposal) -> ExactPolicyDecision:
    return ExactPolicyDecision(
        effect=PolicyEffect.ALLOW,
        reason=PolicyReason.ALLOWED,
        policy_version=POLICY,
        effective_scopes=frozenset({SCOPE}),
        proposal_digest=proposal_digest(candidate, POLICY),
        conditions=frozenset(),
    )


# Immutable canonical proposal digest the persisted effect and attempt both carry.
EFFECT_PROPOSAL = proposal_digest(proposal(), POLICY)


def fence(**overrides: object) -> LeaseFence:
    values: dict[str, object] = {"holder_id": HOLDER, "fence": 7, "expires_at": T_LATER}
    values.update(overrides)
    return LeaseFence.model_validate(values)


def effect() -> LogicalEffect:
    candidate = proposal()
    return LogicalEffect(
        effect_id=EFFECT,
        binding=binding(),
        effect_class=EffectClass.EXTERNAL_WRITE,
        target=RESOURCE,
        operation="mail.create_draft",
        proposal_digest=proposal_digest(candidate, POLICY),
        idempotency_reference=DIGEST_B,
        state=EffectState.PROPOSED,
        current_attempt_sequence=0,
    )


def authorize_request() -> AuthorizeAttemptRequest:
    candidate = proposal()
    return AuthorizeAttemptRequest(
        principal_id=OWNER,
        effect=effect(),
        proposal=candidate,
        decision=decision(candidate),
        approval=ApprovalConsumption(
            approval_id=APPROVAL,
            version=1,
            expires_at=T_EXPIRES,
            state=ApprovalState.GRANTED,
        ),
        lease_fence=fence(),
        expected_version=0,
        authorized_at=T0,
        retry_authority=None,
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
            proposal_digest(proposal(), POLICY),
            POLICY,
            3,
        ),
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
        sample_authority=lambda: trusted(now=T0),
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
        sample_authority=trusted,
    )


def evidence(
    outcome: ReceiptOutcome,
    *,
    observed_at: datetime = T0,
    provider_reference: str | None = "provider-message-1",
) -> EffectEvidence:
    if outcome is ReceiptOutcome.FAILED:
        return EffectEvidence(
            kind=EvidenceKind.PRE_DISPATCH_FAILED,
            evidence_digest=DIGEST_B,
            observed_at=observed_at,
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
        observed_at=observed_at,
        provider_reference=provider_reference,
        trusted_executor=False,
    )


def receipt(
    outcome: ReceiptOutcome = ReceiptOutcome.ACCEPTED,
    claim: DispatchClaim | None = None,
    *,
    observed_at: datetime = T0,
    settled_at: datetime = T0,
    provider_reference: str | None = "provider-message-1",
    claim_digest: str | None = None,
) -> SettlementReceipt:
    return SettlementReceipt(
        effect_id=EFFECT,
        invocation_id=INVOCATION,
        attempt_sequence=1,
        claim_digest=claim_digest or (claim or authorize_claim()).digest(),
        outcome=outcome,
        evidence=evidence(outcome, observed_at=observed_at, provider_reference=provider_reference),
        uncertainty_reason=(
            UncertaintyReason.RECEIPT_NOT_RECORDED if outcome is ReceiptOutcome.UNKNOWN else None
        ),
        settled_at=settled_at,
    )


def authorize_claim() -> DispatchClaim:
    # Claim shape reused only to derive a stable claim digest before redemption.
    return DispatchClaim(
        claim_id=CLAIM_ID,
        effect_id=EFFECT,
        invocation_id=INVOCATION,
        attempt_sequence=1,
        binding=binding(),
        proposal_digest=proposal_digest(proposal(), POLICY),
        lease_fence=fence(),
        issued_at=T0,
        expires_at=T0 + timedelta(seconds=30),
    )


def continuation(
    *,
    next_position: int = 1,
    proposal_digests: tuple[str, ...] | None = None,
) -> BatchContinuation:
    return BatchContinuation(
        run_id=RUN,
        response_digest=DIGEST_A,
        proposal_digests=proposal_digests or (EFFECT_PROPOSAL, DIGEST_B, DIGEST_C),
        next_position=next_position,
        pending_approval_id=None,
    )


def settle_request(
    outcome: ReceiptOutcome = ReceiptOutcome.ACCEPTED,
    *,
    candidates: BatchContinuation | None = None,
    expected_version: int = 2,
    expected_attempt_state: AttemptState = AttemptState.REDEEMED,
    effect_id: UUID = EFFECT,
    claim_digest: str | None = None,
    request_binding: EffectBinding | None = None,
    settled_at: datetime = T0,
    observed_at: datetime = T0,
) -> SettleAttemptRequest:
    candidate = receipt(outcome, settled_at=settled_at, observed_at=observed_at)
    return SettleAttemptRequest(
        binding=request_binding or binding(),
        effect_id=effect_id,
        invocation_id=INVOCATION,
        attempt_sequence=1,
        claim_digest=claim_digest or candidate.claim_digest,
        expected_attempt_state=expected_attempt_state,
        receipt=candidate,
        expected_version=expected_version,
        continuation=candidates,
    )


def rows(connection: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    connection.row_factory = sqlite3.Row
    return list(connection.execute(f"SELECT * FROM {table}").fetchall())


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "effect-journal.sqlite3"


@pytest.fixture()
def connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = connect(db_path)
    ensure_effect_journal_schema(connection)
    yield connection
    connection.close()


def test_accepted_settlement_commits_receipt_observation_event_and_state(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)

    result = settle_effect_attempt(
        connection,
        principal=principal(),
        request=settle_request(),
        sample_authority=trusted,
    )

    assert isinstance(result, SettleAttemptReceipt)
    assert result.committed_version == 3
    assert result.attempt_state is AttemptState.RECEIPT_RECORDED
    assert result.event_sequence == 3
    assert result.cursor == 0
    assert result.receipt.outcome is ReceiptOutcome.ACCEPTED
    assert result.receipt.completion_confirmed is False
    assert result.effect_state is EffectState.ACCEPTED

    attempt_row = rows(connection, "effect_journal_attempt")[0]
    assert attempt_row["state"] == "receipt_recorded"
    assert attempt_row["evidence_kind"] == "provider_acknowledged"

    effect_row = rows(connection, "effect_journal_effect")[0]
    assert effect_row["state"] == "accepted"
    assert effect_row["version"] == 3

    settlement_row = rows(connection, "effect_journal_settlement")[0]
    assert settlement_row["outcome"] == "accepted"
    assert settlement_row["receipt_digest"] == result.receipt.digest()
    assert settlement_row["request_digest"]
    assert settlement_row["committed_version"] == 3
    assert settlement_row["event_sequence"] == 3
    assert settlement_row["cursor"] == 0

    observation_row = rows(connection, "effect_journal_observation")[0]
    assert observation_row["evidence_kind"] == "provider_acknowledged"
    assert observation_row["trusted_executor"] == 0
    assert observation_row["uncertainty_reason"] is None

    event_rows = rows(connection, "effect_journal_event")
    assert [row["kind"] for row in event_rows] == [
        "effect.authorized",
        "effect.redeemed",
        "effect.settled",
    ]
    assert [row["sequence"] for row in event_rows] == [1, 2, 3]
    assert rows(connection, "effect_journal_batch_continuation") == []


def test_confirmed_settlement_is_distinct_from_acceptance(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)

    result = settle_effect_attempt(
        connection,
        principal=principal(),
        request=settle_request(ReceiptOutcome.CONFIRMED),
        sample_authority=trusted,
    )

    assert result.receipt.completion_confirmed is True
    assert result.effect_state is EffectState.CONFIRMED
    assert rows(connection, "effect_journal_effect")[0]["state"] == "confirmed"
    assert (
        rows(connection, "effect_journal_observation")[0]["evidence_kind"] == "provider_confirmed"
    )


def test_unknown_settlement_preserves_uncertainty_without_advancing(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)

    result = settle_effect_attempt(
        connection,
        principal=principal(),
        request=settle_request(ReceiptOutcome.UNKNOWN),
        sample_authority=trusted,
    )

    assert result.receipt.needs_reconciliation is True
    assert result.receipt.completion_confirmed is False
    assert result.effect_state is EffectState.UNKNOWN
    assert result.cursor == 0
    observation_row = rows(connection, "effect_journal_observation")[0]
    assert observation_row["evidence_kind"] == "dispatch_uncertain"
    assert observation_row["uncertainty_reason"] == "receipt_not_recorded"
    assert rows(connection, "effect_journal_effect")[0]["state"] == "unknown"


@pytest.mark.parametrize(
    "outcome", [ReceiptOutcome.UNKNOWN, ReceiptOutcome.PARTIAL, ReceiptOutcome.FAILED]
)
def test_unconfirmed_results_commit_evidence_without_advancing_the_batch(
    connection: sqlite3.Connection, outcome: ReceiptOutcome
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)

    result = settle_effect_attempt(
        connection,
        principal=principal(),
        request=settle_request(outcome, candidates=continuation(next_position=1)),
        sample_authority=trusted,
    )

    assert result.receipt.outcome is outcome
    assert result.cursor == 0
    assert len(rows(connection, "effect_journal_observation")) == 1
    assert len(rows(connection, "effect_journal_settlement")) == 1
    assert rows(connection, "effect_journal_batch_continuation") == []
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "receipt_recorded"
    assert rows(connection, "effect_journal_effect")[0]["state"] == outcome.value


def test_first_settlement_consumes_slot_zero(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)

    result = settle_effect_attempt(
        connection,
        principal=principal(),
        request=settle_request(candidates=continuation(next_position=1)),
        sample_authority=trusted,
    )

    assert result.cursor == 1
    batch_row = rows(connection, "effect_journal_batch_continuation")[0]
    assert batch_row["next_position"] == 1
    assert batch_row["version"] == 1
    assert batch_row["response_digest"] == DIGEST_A
    assert batch_row["proposal_digests"] == (f'["{EFFECT_PROPOSAL}","{DIGEST_B}","{DIGEST_C}"]')
    assert rows(connection, "effect_journal_settlement")[0]["cursor"] == 1


def test_cursor_cannot_skip_a_slot(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)

    with pytest.raises(EffectJournalConflict, match="exactly one slot"):
        settle_effect_attempt(
            connection,
            principal=principal(),
            request=settle_request(candidates=continuation(next_position=2)),
            sample_authority=trusted,
        )

    assert rows(connection, "effect_journal_batch_continuation") == []
    assert rows(connection, "effect_journal_settlement") == []
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "redeemed"


def test_cursor_cannot_repeat_a_committed_position(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    connection.execute(
        "INSERT INTO effect_journal_batch_continuation"
        " (owner_id, tenant_id, run_id, response_digest, proposal_digests,"
        " next_position, pending_approval_id, version, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(OWNER),
            str(TENANT),
            str(RUN),
            DIGEST_A,
            f'["{EFFECT_PROPOSAL}","{DIGEST_B}","{DIGEST_C}"]',
            2,
            None,
            4,
            T0.isoformat(),
        ),
    )

    with pytest.raises(EffectJournalConflict, match="exactly one slot"):
        settle_effect_attempt(
            connection,
            principal=principal(),
            request=settle_request(candidates=continuation(next_position=2)),
            sample_authority=trusted,
        )

    assert rows(connection, "effect_journal_settlement") == []
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "redeemed"
    assert rows(connection, "effect_journal_batch_continuation")[0]["next_position"] == 2
    assert rows(connection, "effect_journal_batch_continuation")[0]["version"] == 4


def test_cursor_slot_must_match_the_settled_effect(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    connection.execute(
        "INSERT INTO effect_journal_batch_continuation"
        " (owner_id, tenant_id, run_id, response_digest, proposal_digests,"
        " next_position, pending_approval_id, version, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(OWNER),
            str(TENANT),
            str(RUN),
            DIGEST_A,
            f'["{EFFECT_PROPOSAL}","{DIGEST_B}","{DIGEST_C}"]',
            1,
            None,
            1,
            T0.isoformat(),
        ),
    )

    with pytest.raises(EffectJournalConflict, match="batch slot does not match"):
        settle_effect_attempt(
            connection,
            principal=principal(),
            request=settle_request(candidates=continuation(next_position=2)),
            sample_authority=trusted,
        )

    assert rows(connection, "effect_journal_settlement") == []
    assert rows(connection, "effect_journal_batch_continuation")[0]["next_position"] == 1


def test_changed_batch_continuation_is_refused(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    changed = BatchContinuation(
        run_id=RUN,
        response_digest=DIGEST_B,
        proposal_digests=(DIGEST_B, DIGEST_C),
        next_position=1,
    )
    connection.execute(
        "INSERT INTO effect_journal_batch_continuation"
        " (owner_id, tenant_id, run_id, response_digest, proposal_digests,"
        " next_position, pending_approval_id, version, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(OWNER),
            str(TENANT),
            str(RUN),
            DIGEST_A,
            f'["{DIGEST_B}","{DIGEST_C}"]',
            0,
            None,
            1,
            T0.isoformat(),
        ),
    )

    with pytest.raises(EffectJournalConflict, match="does not match the recorded batch"):
        settle_effect_attempt(
            connection,
            principal=principal(),
            request=settle_request(candidates=changed),
            sample_authority=trusted,
        )

    assert rows(connection, "effect_journal_attempt")[0]["state"] == "redeemed"


def test_identical_replay_returns_the_committed_result_without_a_second_write(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    request = settle_request()

    first = settle_effect_attempt(
        connection, principal=principal(), request=request, sample_authority=trusted
    )
    second = settle_effect_attempt(
        connection, principal=principal(), request=request, sample_authority=trusted
    )

    assert second == first
    assert len(rows(connection, "effect_journal_settlement")) == 1
    assert len(rows(connection, "effect_journal_observation")) == 1
    assert [row["kind"] for row in rows(connection, "effect_journal_event")] == [
        "effect.authorized",
        "effect.redeemed",
        "effect.settled",
    ]
    assert rows(connection, "effect_journal_effect")[0]["version"] == 3


def test_identical_replay_after_reopen_matches_the_committed_result(db_path: Path) -> None:
    first = connect(db_path)
    ensure_effect_journal_schema(first)
    authorized = authorize(first)
    redeem(first, authorized)
    request = settle_request(candidates=continuation(next_position=1))
    committed = settle_effect_attempt(
        first, principal=principal(), request=request, sample_authority=trusted
    )
    first.close()

    reopened = connect(db_path)
    try:
        ensure_effect_journal_schema(reopened)
        replay = settle_effect_attempt(
            reopened, principal=principal(), request=request, sample_authority=trusted
        )
        assert replay == committed
        assert replay.receipt.digest() == committed.receipt.digest()
        assert rows(reopened, "effect_journal_settlement")[0]["receipt_digest"] == (
            committed.receipt.digest()
        )
        assert rows(reopened, "effect_journal_batch_continuation")[0]["version"] == 1
    finally:
        reopened.close()


def test_changed_receipt_replay_is_a_conflict(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    settle_effect_attempt(
        connection,
        principal=principal(),
        request=settle_request(),
        sample_authority=trusted,
    )

    with pytest.raises(EffectJournalConflict, match="different settlement"):
        settle_effect_attempt(
            connection,
            principal=principal(),
            request=settle_request(ReceiptOutcome.CONFIRMED),
            sample_authority=trusted,
        )

    assert len(rows(connection, "effect_journal_settlement")) == 1
    assert rows(connection, "effect_journal_effect")[0]["state"] == "accepted"
    assert len(rows(connection, "effect_journal_event")) == 3


def test_changed_claim_replay_is_a_conflict(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    settle_effect_attempt(
        connection,
        principal=principal(),
        request=settle_request(),
        sample_authority=trusted,
    )
    changed = settle_request().model_copy(
        update={
            "claim_digest": DIGEST_A,
            "receipt": receipt(claim_digest=DIGEST_A),
        }
    )

    with pytest.raises(EffectJournalConflict, match="claim"):
        settle_effect_attempt(
            connection,
            principal=principal(),
            request=changed,
            sample_authority=trusted,
        )

    assert len(rows(connection, "effect_journal_settlement")) == 1


def test_changed_continuation_replay_is_a_conflict(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    settle_effect_attempt(
        connection,
        principal=principal(),
        request=settle_request(candidates=continuation(next_position=1)),
        sample_authority=trusted,
    )

    with pytest.raises(EffectJournalConflict, match="different settlement"):
        settle_effect_attempt(
            connection,
            principal=principal(),
            request=settle_request(candidates=continuation(next_position=2)),
            sample_authority=trusted,
        )

    assert rows(connection, "effect_journal_batch_continuation")[0]["next_position"] == 1


def test_cross_owner_and_cross_tenant_are_denied_without_writes(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)

    for foreign in (principal(owner=OTHER_OWNER), principal(tenant=OTHER_TENANT)):
        with pytest.raises(EffectJournalDenied, match="principal"):
            settle_effect_attempt(
                connection,
                principal=foreign,
                request=settle_request(),
                sample_authority=trusted,
            )

    assert rows(connection, "effect_journal_attempt")[0]["state"] == "redeemed"
    assert rows(connection, "effect_journal_settlement") == []


def test_binding_mismatch_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)

    with pytest.raises(EffectJournalDenied, match="binding does not match"):
        settle_effect_attempt(
            connection,
            principal=principal(),
            request=settle_request(request_binding=binding(task_id=OTHER_TASK)),
            sample_authority=trusted,
        )

    assert rows(connection, "effect_journal_settlement") == []
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "redeemed"


@pytest.mark.parametrize("expected_version", [1, 3])
def test_stale_or_future_effect_version_is_refused(
    connection: sqlite3.Connection, expected_version: int
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)

    with pytest.raises(EffectJournalConflict, match="effect version conflict"):
        settle_effect_attempt(
            connection,
            principal=principal(),
            request=settle_request(expected_version=expected_version),
            sample_authority=trusted,
        )

    assert rows(connection, "effect_journal_settlement") == []
    assert rows(connection, "effect_journal_effect")[0]["version"] == 2


def test_stale_attempt_state_is_refused(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)

    with pytest.raises(EffectJournalConflict, match="attempt state conflict"):
        settle_effect_attempt(
            connection,
            principal=principal(),
            request=settle_request(expected_attempt_state=AttemptState.OUTBOUND_STARTED),
            sample_authority=trusted,
        )

    assert rows(connection, "effect_journal_settlement") == []


def test_settlement_time_ahead_of_the_trusted_clock_is_denied(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)

    with pytest.raises(EffectJournalDenied, match="ahead of the trusted clock"):
        settle_effect_attempt(
            connection,
            principal=principal(),
            request=settle_request(settled_at=T0 + timedelta(seconds=1)),
            sample_authority=trusted,
        )

    assert rows(connection, "effect_journal_settlement") == []


def test_evidence_observed_after_settlement_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    late_evidence = SettlementReceipt(
        effect_id=EFFECT,
        invocation_id=INVOCATION,
        attempt_sequence=1,
        claim_digest=authorized.claim.digest(),
        outcome=ReceiptOutcome.ACCEPTED,
        evidence=evidence(ReceiptOutcome.ACCEPTED, observed_at=T0 + timedelta(seconds=1)),
        settled_at=T0,
    )

    with pytest.raises(EffectJournalDenied, match="precede"):
        settle_effect_attempt(
            connection,
            principal=principal(),
            request=SettleAttemptRequest(
                binding=binding(),
                effect_id=EFFECT,
                invocation_id=INVOCATION,
                attempt_sequence=1,
                claim_digest=authorized.claim.digest(),
                expected_attempt_state=AttemptState.REDEEMED,
                receipt=late_evidence,
                expected_version=2,
                continuation=None,
            ),
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=1)),
        )

    assert rows(connection, "effect_journal_settlement") == []


def test_policy_revision_persists_evidence_and_freezes_the_cursor(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    connection.execute(
        "INSERT INTO effect_journal_batch_continuation"
        " (owner_id, tenant_id, run_id, response_digest, proposal_digests,"
        " next_position, pending_approval_id, version, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(OWNER),
            str(TENANT),
            str(RUN),
            DIGEST_A,
            f'["{EFFECT_PROPOSAL}","{DIGEST_B}","{DIGEST_C}"]',
            1,
            None,
            1,
            T0.isoformat(),
        ),
    )

    result = settle_effect_attempt(
        connection,
        principal=principal(),
        request=settle_request(candidates=continuation(next_position=2)),
        sample_authority=lambda: trusted(policy="v2"),
    )

    assert result.cursor == 1
    assert result.committed_version == 3
    assert result.effect_state is EffectState.ACCEPTED
    batch_row = rows(connection, "effect_journal_batch_continuation")[0]
    assert batch_row["next_position"] == 1
    assert batch_row["version"] == 1
    settlement_row = rows(connection, "effect_journal_settlement")[0]
    assert settlement_row["cursor"] == 1
    assert settlement_row["outcome"] == "accepted"
    assert rows(connection, "effect_journal_observation")[0]["evidence_kind"] == (
        "provider_acknowledged"
    )
    assert [row["kind"] for row in rows(connection, "effect_journal_event")][-1] == (
        "effect.settled"
    )


def test_epoch_revocation_freezes_the_first_cursor(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)

    result = settle_effect_attempt(
        connection,
        principal=principal(),
        request=settle_request(candidates=continuation(next_position=1)),
        sample_authority=lambda: trusted(epoch=4),
    )

    assert result.cursor == 0
    assert rows(connection, "effect_journal_batch_continuation") == []
    assert rows(connection, "effect_journal_settlement")[0]["cursor"] == 0
    assert rows(connection, "effect_journal_effect")[0]["state"] == "accepted"
    assert len(rows(connection, "effect_journal_observation")) == 1


def test_replay_after_authority_change_returns_the_committed_cursor(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    request = settle_request(candidates=continuation(next_position=1))
    committed = settle_effect_attempt(
        connection, principal=principal(), request=request, sample_authority=trusted
    )
    assert committed.cursor == 1

    replay = settle_effect_attempt(
        connection,
        principal=principal(),
        request=request,
        sample_authority=lambda: trusted(policy="v2", epoch=4),
    )

    assert replay == committed
    assert replay.cursor == 1
    batch_row = rows(connection, "effect_journal_batch_continuation")[0]
    assert batch_row["next_position"] == 1
    assert batch_row["version"] == 1
    assert len(rows(connection, "effect_journal_settlement")) == 1
    assert len(rows(connection, "effect_journal_observation")) == 1
    assert len(rows(connection, "effect_journal_event")) == 3


def test_evidence_before_committed_outbound_intent_is_denied(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)

    with pytest.raises(EffectJournalDenied, match="predates the committed outbound intent"):
        settle_effect_attempt(
            connection,
            principal=principal(),
            request=settle_request(observed_at=T0 - timedelta(seconds=1)),
            sample_authority=trusted,
        )

    assert rows(connection, "effect_journal_settlement") == []
    assert rows(connection, "effect_journal_observation") == []
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "redeemed"


def test_settlement_requires_a_committed_outbound_intent(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    connection.execute("DELETE FROM effect_journal_outbound_intent")

    with pytest.raises(EffectJournalConflict, match="requires a committed outbound intent"):
        settle_effect_attempt(
            connection,
            principal=principal(),
            request=settle_request(),
            sample_authority=trusted,
        )

    assert rows(connection, "effect_journal_settlement") == []
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "redeemed"


def test_authority_is_sampled_under_the_write_lock(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)

    def sample() -> TrustedAuthority:
        assert connection.in_transaction
        return trusted(now=T0)

    result = settle_effect_attempt(
        connection, principal=principal(), request=settle_request(), sample_authority=sample
    )
    assert result.committed_version == 3


def test_late_rollback_restores_state_and_a_retry_succeeds(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem(connection, authorized)
    request = settle_request(candidates=continuation(next_position=1))
    connection.execute(
        "CREATE TRIGGER fail_observation"
        " BEFORE INSERT ON effect_journal_observation"
        " BEGIN SELECT RAISE(ABORT, 'injected observation failure'); END"
    )

    with pytest.raises(EffectJournalConflict):
        settle_effect_attempt(
            connection, principal=principal(), request=request, sample_authority=trusted
        )

    assert rows(connection, "effect_journal_attempt")[0]["state"] == "redeemed"
    effect_row = rows(connection, "effect_journal_effect")[0]
    assert effect_row["state"] == "in_progress"
    assert effect_row["version"] == 2
    assert rows(connection, "effect_journal_settlement") == []
    assert rows(connection, "effect_journal_observation") == []
    assert rows(connection, "effect_journal_batch_continuation") == []
    assert [row["kind"] for row in rows(connection, "effect_journal_event")] == [
        "effect.authorized",
        "effect.redeemed",
    ]

    connection.execute("DROP TRIGGER fail_observation")
    result = settle_effect_attempt(
        connection, principal=principal(), request=request, sample_authority=trusted
    )
    assert result.committed_version == 3
    assert result.cursor == 1
    assert len(rows(connection, "effect_journal_settlement")) == 1
    assert rows(connection, "effect_journal_effect")[0]["version"] == 3


def test_duplicate_concurrent_writers_commit_once(db_path: Path) -> None:
    setup = connect(db_path)
    ensure_effect_journal_schema(setup)
    authorized = authorize(setup)
    redeem(setup, authorized)
    setup.close()

    request = settle_request()
    barrier = threading.Barrier(2)
    results: list[object] = []
    lock = threading.Lock()

    def worker() -> None:
        connection = connect(db_path)
        try:
            barrier.wait(timeout=5)
            try:
                outcome: object = settle_effect_attempt(
                    connection, principal=principal(), request=request, sample_authority=trusted
                )
            except (EffectJournalConflict, EffectJournalDenied) as error:
                outcome = error
            with lock:
                results.append(outcome)
        finally:
            connection.close()

    threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    receipts = [item for item in results if isinstance(item, SettleAttemptReceipt)]
    assert len(receipts) == 2
    assert receipts[0] == receipts[1]

    check = connect(db_path)
    try:
        assert len(rows(check, "effect_journal_settlement")) == 1
        assert len(rows(check, "effect_journal_observation")) == 1
        assert [row["kind"] for row in rows(check, "effect_journal_event")] == [
            "effect.authorized",
            "effect.redeemed",
            "effect.settled",
        ]
        effect_row = rows(check, "effect_journal_effect")[0]
        assert effect_row["state"] == "accepted"
        assert effect_row["version"] == 3
    finally:
        check.close()
