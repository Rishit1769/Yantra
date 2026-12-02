"""Red-first SQLite pre-dispatch failure proof (after A, before B) fixtures.

These tests cover the only path that may revoke a dispatch claim: the provable
after-A/before-B boundary where the attempt is still ``CLAIMED`` and no
outbound intent exists. Everything at or after redemption must stay unknown.
"""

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
    DispatchClaim,
    DispatchClaimState,
    EffectBinding,
    EffectEvidence,
    EffectState,
    EvidenceKind,
    LeaseFence,
    LogicalEffect,
    RedeemClaimReceipt,
    RedeemClaimRequest,
    RetryAuthority,
)
from yantra.storage.effect_sql import (
    EffectJournalConflict,
    EffectJournalDenied,
    PreDispatchFailureReceipt,
    PreDispatchFailureRequest,
    TrustedAuthority,
    authorize_effect_attempt,
    ensure_effect_journal_schema,
    record_pre_dispatch_failure,
    redeem_effect_claim,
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
SECOND_INVOCATION = UUID("00000000-0000-4000-8000-0000000000b6")
SECOND_CLAIM_ID = UUID("00000000-0000-4000-8000-0000000000b7")
HOLDER = UUID("00000000-0000-4000-8000-0000000000a8")
OTHER_HOLDER = UUID("00000000-0000-4000-8000-0000000000b8")
APPROVAL = UUID("00000000-0000-4000-8000-0000000000a9")

POLICY = "v1"
ACCOUNT = "synthetic-account"
SCOPE = "mail.draft.create"
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
T_OBSERVED = T0 + timedelta(seconds=1)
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


def fence(**overrides: object) -> LeaseFence:
    values: dict[str, object] = {
        "holder_id": HOLDER,
        "fence": 7,
        "expires_at": T_LATER,
    }
    values.update(overrides)
    return LeaseFence.model_validate(values)


def effect(*, state: EffectState = EffectState.PROPOSED, sequence: int = 0) -> LogicalEffect:
    candidate = proposal()
    return LogicalEffect(
        effect_id=EFFECT,
        binding=binding(),
        effect_class=EffectClass.EXTERNAL_WRITE,
        target=RESOURCE,
        operation="mail.create_draft",
        proposal_digest=proposal_digest(candidate, POLICY),
        idempotency_reference=DIGEST_B,
        state=state,
        current_attempt_sequence=sequence,
    )


def retry_authority(*, max_attempts: int = 4) -> RetryAuthority:
    return RetryAuthority(
        proposal_digest=proposal_digest(proposal(), POLICY),
        policy_version=POLICY,
        max_attempts=max_attempts,
        expires_at=T_LATER,
    )


def authorize_request(
    *,
    effect_model: LogicalEffect | None = None,
    expected_version: int = 0,
    retry: RetryAuthority | None = None,
    authorized_at: datetime = T0,
) -> AuthorizeAttemptRequest:
    candidate = proposal()
    return AuthorizeAttemptRequest(
        principal_id=OWNER,
        effect=effect_model or effect(),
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
        authorized_at=authorized_at,
        retry_authority=retry,
    )


def evidence(*, observed_at: datetime = T_OBSERVED) -> EffectEvidence:
    return EffectEvidence(
        kind=EvidenceKind.PRE_DISPATCH_FAILED,
        evidence_digest=DIGEST_C,
        observed_at=observed_at,
        trusted_executor=True,
    )


def predispatch_request(
    claim: DispatchClaim,
    *,
    expected_version: int = 1,
    claim_digest: str | None = None,
    binding_model: EffectBinding | None = None,
    lease_fence: LeaseFence | None = None,
    invocation_id: UUID | None = None,
    attempt_sequence: int | None = None,
    observed_at: datetime = T_OBSERVED,
) -> PreDispatchFailureRequest:
    return PreDispatchFailureRequest(
        binding=binding_model or claim.binding,
        effect_id=claim.effect_id,
        invocation_id=invocation_id or claim.invocation_id,
        attempt_sequence=attempt_sequence or claim.attempt_sequence,
        claim_digest=claim_digest or claim.digest(),
        expected_version=expected_version,
        lease_fence=lease_fence or claim.lease_fence,
        evidence=evidence(observed_at=observed_at),
    )


def redeem_request(claim: DispatchClaim, *, redeemed_at: datetime = T0) -> RedeemClaimRequest:
    return RedeemClaimRequest(
        effect_id=claim.effect_id,
        invocation_id=claim.invocation_id,
        attempt_sequence=claim.attempt_sequence,
        claim=claim,
        lease_fence=claim.lease_fence,
        expected_policy_version=POLICY,
        redeemed_at=redeemed_at,
    )


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "effect-journal.sqlite3"


@pytest.fixture()
def connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = connect(db_path)
    ensure_effect_journal_schema(connection)
    yield connection
    connection.close()


def seed_lease(connection: sqlite3.Connection, *, expires_at: datetime = T_LATER) -> None:
    connection.execute(
        "INSERT INTO effect_journal_lease"
        " (owner_id, tenant_id, run_id, holder_id, fence, expires_at,"
        " policy_version, authority_epoch)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (str(OWNER), str(TENANT), str(RUN), str(HOLDER), 7, expires_at.isoformat(), POLICY, 3),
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


def seed_retry_authority(connection: sqlite3.Connection, *, max_attempts: int = 4) -> None:
    connection.execute(
        "INSERT INTO effect_journal_retry_authority"
        " (owner_id, tenant_id, effect_id, proposal_digest, policy_version,"
        " max_attempts, expires_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            str(OWNER),
            str(TENANT),
            str(EFFECT),
            proposal_digest(proposal(), POLICY),
            POLICY,
            max_attempts,
            T_LATER.isoformat(),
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
        sample_authority=trusted,
    )


def rows(connection: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    connection.row_factory = sqlite3.Row
    return list(connection.execute(f"SELECT * FROM {table}").fetchall())


def test_proven_non_dispatch_commits_durable_proof(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    request = predispatch_request(authorized.claim)

    receipt = record_pre_dispatch_failure(
        connection,
        principal=principal(),
        request=request,
        sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
    )

    assert isinstance(receipt, PreDispatchFailureReceipt)
    assert receipt.committed_version == 2
    assert receipt.claim_digest == authorized.claim.digest()
    assert receipt.event_sequence == 2
    assert receipt.effect_state is EffectState.AUTHORIZED
    assert receipt.attempt_state is AttemptState.PRE_DISPATCH_FAILED
    assert receipt.claim_state is DispatchClaimState.REVOKED
    assert receipt.evidence == evidence()

    attempt_row = rows(connection, "effect_journal_attempt")[0]
    assert attempt_row["state"] == "pre_dispatch_failed"
    assert attempt_row["evidence_kind"] == "pre_dispatch_failed"
    assert attempt_row["evidence_digest"] == DIGEST_C

    effect_row = rows(connection, "effect_journal_effect")[0]
    assert effect_row["state"] == "authorized"
    assert effect_row["current_attempt_sequence"] == 1
    assert effect_row["version"] == 2

    proof_row = rows(connection, "effect_journal_predispatch_evidence")[0]
    assert proof_row["attempt_sequence"] == 1
    assert proof_row["claim_digest"] == authorized.claim.digest()
    assert proof_row["evidence_kind"] == "pre_dispatch_failed"
    assert proof_row["evidence_digest"] == DIGEST_C
    assert datetime.fromisoformat(proof_row["observed_at"]) == T_OBSERVED
    assert proof_row["trusted_executor"] == 1
    assert proof_row["request_digest"] == request.digest()

    event_rows = rows(connection, "effect_journal_event")
    assert [row["kind"] for row in event_rows] == [
        "effect.authorized",
        "effect.pre_dispatch_failed",
    ]
    assert [row["sequence"] for row in event_rows] == [1, 2]
    assert event_rows[1]["evidence_digest"] == request.digest()

    assert rows(connection, "effect_journal_outbound_intent") == []
    # Revocation never mints retry authority: the host owns that grant.
    assert rows(connection, "effect_journal_retry_authority") == []


def test_authority_is_sampled_under_the_write_lock(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    def sample() -> TrustedAuthority:
        assert connection.in_transaction
        return trusted(now=T0 + timedelta(seconds=2))

    receipt = record_pre_dispatch_failure(
        connection,
        principal=principal(),
        request=predispatch_request(authorized.claim),
        sample_authority=sample,
    )
    assert receipt.committed_version == 2


def test_repeat_proof_conflicts(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    request = predispatch_request(authorized.claim)
    record_pre_dispatch_failure(
        connection,
        principal=principal(),
        request=request,
        sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
    )

    with pytest.raises(EffectJournalConflict, match="not revocable"):
        record_pre_dispatch_failure(
            connection,
            principal=principal(),
            request=predispatch_request(authorized.claim, expected_version=2),
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
        )

    assert len(rows(connection, "effect_journal_predispatch_evidence")) == 1
    assert len(rows(connection, "effect_journal_event")) == 2
    assert rows(connection, "effect_journal_effect")[0]["version"] == 2


def test_redeemed_claim_cannot_be_declared_non_dispatched(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem_effect_claim(
        connection,
        principal=principal(),
        request=redeem_request(authorized.claim),
        sample_authority=trusted,
    )

    with pytest.raises(EffectJournalConflict, match="non-dispatch cannot be proven"):
        record_pre_dispatch_failure(
            connection,
            principal=principal(),
            request=predispatch_request(authorized.claim, expected_version=2),
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
        )

    assert rows(connection, "effect_journal_predispatch_evidence") == []
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "redeemed"
    assert rows(connection, "effect_journal_effect")[0]["state"] == "in_progress"
    assert [row["kind"] for row in rows(connection, "effect_journal_event")] == [
        "effect.authorized",
        "effect.redeemed",
    ]


def test_redemption_after_proven_failure_is_refused(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    record_pre_dispatch_failure(
        connection,
        principal=principal(),
        request=predispatch_request(authorized.claim),
        sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
    )

    with pytest.raises(EffectJournalConflict, match="not redeemable"):
        redeem_effect_claim(
            connection,
            principal=principal(),
            request=redeem_request(authorized.claim),
            sample_authority=trusted,
        )

    assert rows(connection, "effect_journal_outbound_intent") == []
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "pre_dispatch_failed"


def test_racing_redemption_and_proof_have_one_winner(db_path: Path) -> None:
    setup = connect(db_path)
    ensure_effect_journal_schema(setup)
    authorized = authorize(setup)
    setup.close()

    proof = predispatch_request(authorized.claim)
    redeem = redeem_request(authorized.claim)
    barrier = threading.Barrier(2)
    results: list[object] = []
    lock = threading.Lock()

    def prove() -> None:
        connection = connect(db_path)
        try:
            barrier.wait(timeout=5)
            try:
                outcome: object = record_pre_dispatch_failure(
                    connection,
                    principal=principal(),
                    request=proof,
                    sample_authority=trusted,
                )
            except (EffectJournalConflict, EffectJournalDenied) as error:
                outcome = error
            with lock:
                results.append(outcome)
        finally:
            connection.close()

    def redeem_claim() -> None:
        connection = connect(db_path)
        try:
            barrier.wait(timeout=5)
            try:
                outcome: object = redeem_effect_claim(
                    connection,
                    principal=principal(),
                    request=redeem,
                    sample_authority=trusted,
                )
            except (EffectJournalConflict, EffectJournalDenied) as error:
                outcome = error
            with lock:
                results.append(outcome)
        finally:
            connection.close()

    threads = [threading.Thread(target=prove), threading.Thread(target=redeem_claim)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    receipts = [item for item in results if isinstance(item, RedeemClaimReceipt)]
    proofs = [item for item in results if isinstance(item, PreDispatchFailureReceipt)]
    failures = [item for item in results if isinstance(item, Exception)]
    assert len(receipts) + len(proofs) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], (EffectJournalConflict, EffectJournalDenied))

    check = connect(db_path)
    try:
        attempts = rows(check, "effect_journal_attempt")
        intents = rows(check, "effect_journal_outbound_intent")
        evidence_rows = rows(check, "effect_journal_predispatch_evidence")
        effects = rows(check, "effect_journal_effect")
        if receipts:
            assert attempts[0]["state"] == "redeemed"
            assert len(intents) == 1
            assert evidence_rows == []
            assert effects[0]["state"] == "in_progress"
            assert effects[0]["version"] == 2
        else:
            assert attempts[0]["state"] == "pre_dispatch_failed"
            assert intents == []
            assert len(evidence_rows) == 1
            assert effects[0]["state"] == "authorized"
            assert effects[0]["version"] == 2
        assert len(attempts) == 1
        assert len(effects) == 1
    finally:
        check.close()


def test_rollback_after_partial_writes_restores_state(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    request = predispatch_request(authorized.claim)
    connection.execute(
        "CREATE TRIGGER fail_predispatch_evidence"
        " BEFORE INSERT ON effect_journal_predispatch_evidence"
        " BEGIN SELECT RAISE(ABORT, 'injected evidence failure'); END"
    )

    with pytest.raises(EffectJournalConflict):
        record_pre_dispatch_failure(
            connection,
            principal=principal(),
            request=request,
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
        )

    attempt_row = rows(connection, "effect_journal_attempt")[0]
    assert attempt_row["state"] == "claimed"
    assert attempt_row["evidence_kind"] is None
    assert attempt_row["evidence_digest"] is None
    effect_row = rows(connection, "effect_journal_effect")[0]
    assert effect_row["state"] == "authorized"
    assert effect_row["version"] == 1
    assert rows(connection, "effect_journal_predispatch_evidence") == []
    assert [row["kind"] for row in rows(connection, "effect_journal_event")] == [
        "effect.authorized"
    ]

    connection.execute("DROP TRIGGER fail_predispatch_evidence")
    receipt = record_pre_dispatch_failure(
        connection,
        principal=principal(),
        request=request,
        sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
    )
    assert receipt.attempt_state is AttemptState.PRE_DISPATCH_FAILED
    assert len(rows(connection, "effect_journal_predispatch_evidence")) == 1


@pytest.mark.parametrize(
    ("owner", "tenant"),
    [(OTHER_OWNER, TENANT), (OWNER, OTHER_TENANT)],
)
def test_foreign_principal_is_denied_without_writes(
    connection: sqlite3.Connection, owner: UUID, tenant: UUID
) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalDenied, match="principal"):
        record_pre_dispatch_failure(
            connection,
            principal=principal(owner=owner, tenant=tenant),
            request=predispatch_request(authorized.claim),
            sample_authority=trusted,
        )

    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"
    assert rows(connection, "effect_journal_predispatch_evidence") == []


def test_changed_claim_is_refused(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalConflict, match="persisted claim"):
        record_pre_dispatch_failure(
            connection,
            principal=principal(),
            request=predispatch_request(authorized.claim, claim_digest=DIGEST_A),
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
        )

    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"


def test_changed_binding_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalDenied, match="does not match the recorded effect"):
        record_pre_dispatch_failure(
            connection,
            principal=principal(),
            request=predispatch_request(
                authorized.claim, binding_model=binding(account="other-account")
            ),
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
        )

    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"


def test_replaced_lease_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    connection.execute(
        "UPDATE effect_journal_lease SET holder_id = ?, fence = ? WHERE owner_id = ?",
        (str(OTHER_HOLDER), 9, str(OWNER)),
    )

    with pytest.raises(EffectJournalDenied, match="lease"):
        record_pre_dispatch_failure(
            connection,
            principal=principal(),
            request=predispatch_request(authorized.claim),
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
        )

    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"


def test_stale_effect_version_conflicts(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalConflict, match="version"):
        record_pre_dispatch_failure(
            connection,
            principal=principal(),
            request=predispatch_request(authorized.claim, expected_version=2),
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
        )

    assert rows(connection, "effect_journal_effect")[0]["version"] == 1
    assert rows(connection, "effect_journal_predispatch_evidence") == []


def test_unrecorded_attempt_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalDenied, match="attempt is not recorded"):
        record_pre_dispatch_failure(
            connection,
            principal=principal(),
            request=predispatch_request(authorized.claim, attempt_sequence=2),
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
        )

    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"


def test_changed_invocation_is_refused(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalConflict, match="invocation"):
        record_pre_dispatch_failure(
            connection,
            principal=principal(),
            request=predispatch_request(authorized.claim, invocation_id=SECOND_INVOCATION),
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
        )

    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"


def test_stale_policy_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalDenied, match="policy version is stale"):
        record_pre_dispatch_failure(
            connection,
            principal=principal(),
            request=predispatch_request(authorized.claim),
            sample_authority=lambda: trusted(policy="v2"),
        )

    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"


def test_stale_authority_epoch_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalDenied, match="authority epoch is stale"):
        record_pre_dispatch_failure(
            connection,
            principal=principal(),
            request=predispatch_request(authorized.claim),
            sample_authority=lambda: trusted(epoch=4),
        )

    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"


def test_future_evidence_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalDenied, match="ahead of the trusted clock"):
        record_pre_dispatch_failure(
            connection,
            principal=principal(),
            request=predispatch_request(authorized.claim, observed_at=T0 + timedelta(minutes=1)),
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
        )

    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"


def test_evidence_before_the_claim_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalDenied, match="predates the dispatch claim"):
        record_pre_dispatch_failure(
            connection,
            principal=principal(),
            request=predispatch_request(authorized.claim, observed_at=T0 - timedelta(seconds=1)),
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
        )

    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"


def test_bounded_retry_requires_persisted_original_authorization(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    record_pre_dispatch_failure(
        connection,
        principal=principal(),
        request=predispatch_request(authorized.claim),
        sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
    )

    retry = authorize_request(
        effect_model=effect(state=EffectState.AUTHORIZED, sequence=1),
        expected_version=2,
        retry=retry_authority(),
    )
    with pytest.raises(EffectJournalDenied, match="persisted original retry authority"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=retry,
            invocation_id=SECOND_INVOCATION,
            claim_id=SECOND_CLAIM_ID,
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
        )
    assert len(rows(connection, "effect_journal_attempt")) == 1

    seed_retry_authority(connection)
    second = authorize_effect_attempt(
        connection,
        principal=principal(),
        request=retry,
        invocation_id=SECOND_INVOCATION,
        claim_id=SECOND_CLAIM_ID,
        sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
    )

    assert second.attempt.sequence == 2
    assert second.committed_version == 3
    assert second.event_sequence == 3
    assert second.claim.digest() != authorized.claim.digest()

    attempt_rows = rows(connection, "effect_journal_attempt")
    assert [row["state"] for row in attempt_rows] == ["pre_dispatch_failed", "claimed"]
    effect_row = rows(connection, "effect_journal_effect")[0]
    assert effect_row["state"] == "authorized"
    assert effect_row["current_attempt_sequence"] == 2
    assert effect_row["version"] == 3
    approval_row = rows(connection, "effect_journal_approval")[0]
    assert approval_row["state"] == "consumed"
    assert approval_row["version"] == 2
    assert approval_row["invocation_id"] == str(INVOCATION)
    assert rows(connection, "effect_journal_outbound_intent") == []

    # The revoked attempt stays final: it is never re-revoked or re-admitted.
    with pytest.raises(EffectJournalConflict, match="not revocable"):
        record_pre_dispatch_failure(
            connection,
            principal=principal(),
            request=predispatch_request(authorized.claim, expected_version=3),
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
        )
    assert len(rows(connection, "effect_journal_predispatch_evidence")) == 1


def test_request_requires_bounded_trusted_evidence() -> None:
    with pytest.raises(ValueError):
        EffectEvidence(
            kind=EvidenceKind.PRE_DISPATCH_FAILED,
            evidence_digest=DIGEST_C,
            observed_at=T_OBSERVED,
            trusted_executor=False,
        )
    with pytest.raises(ValueError, match="pre-dispatch evidence"):
        PreDispatchFailureRequest(
            binding=binding(),
            effect_id=EFFECT,
            invocation_id=INVOCATION,
            attempt_sequence=1,
            claim_digest=DIGEST_A,
            expected_version=1,
            lease_fence=fence(),
            evidence=EffectEvidence(
                kind=EvidenceKind.DISPATCH_UNCERTAIN,
                evidence_digest=DIGEST_C,
                observed_at=T_OBSERVED,
            ),
        )
    with pytest.raises(ValueError, match="sha256"):
        PreDispatchFailureRequest(
            binding=binding(),
            effect_id=EFFECT,
            invocation_id=INVOCATION,
            attempt_sequence=1,
            claim_digest="not-a-digest",
            expected_version=1,
            lease_fence=fence(),
            evidence=evidence(),
        )
    with pytest.raises(ValueError, match="committed authorization version"):
        PreDispatchFailureRequest(
            binding=binding(),
            effect_id=EFFECT,
            invocation_id=INVOCATION,
            attempt_sequence=1,
            claim_digest=DIGEST_A,
            expected_version=0,
            lease_fence=fence(),
            evidence=evidence(),
        )


def test_restart_persists_the_proof(db_path: Path) -> None:
    first = connect(db_path)
    ensure_effect_journal_schema(first)
    authorized = authorize(first)
    request = predispatch_request(authorized.claim)
    receipt = record_pre_dispatch_failure(
        first,
        principal=principal(),
        request=request,
        sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
    )
    first.close()

    reopened = connect(db_path)
    try:
        ensure_effect_journal_schema(reopened)
        proof_rows = rows(reopened, "effect_journal_predispatch_evidence")
        assert len(proof_rows) == 1
        assert proof_rows[0]["request_digest"] == request.digest()
        assert proof_rows[0]["claim_digest"] == receipt.claim_digest
        assert rows(reopened, "effect_journal_attempt")[0]["state"] == "pre_dispatch_failed"
        assert rows(reopened, "effect_journal_effect")[0]["version"] == 2
        assert [row["kind"] for row in rows(reopened, "effect_journal_event")] == [
            "effect.authorized",
            "effect.pre_dispatch_failed",
        ]
    finally:
        reopened.close()
