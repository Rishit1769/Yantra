"""Red-first SQLite transaction A fixtures for the durable effect journal."""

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
    EffectBinding,
    EffectState,
    LeaseFence,
    LogicalEffect,
    RetryAuthority,
)
from yantra.storage.effect_sql import (
    EffectJournalConflict,
    EffectJournalDenied,
    TrustedAuthority,
    authorize_effect_attempt,
    ensure_effect_journal_schema,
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
OTHER_RUN = UUID("00000000-0000-4000-8000-0000000000b3")
TASK = UUID("00000000-0000-4000-8000-0000000000a4")
EFFECT = UUID("00000000-0000-4000-8000-0000000000a5")
SECOND_EFFECT = UUID("00000000-0000-4000-8000-0000000000b5")
INVOCATION = UUID("00000000-0000-4000-8000-0000000000a6")
SECOND_INVOCATION = UUID("00000000-0000-4000-8000-0000000000b6")
CLAIM_ID = UUID("00000000-0000-4000-8000-0000000000a7")
SECOND_CLAIM_ID = UUID("00000000-0000-4000-8000-0000000000b7")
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
T_END = datetime(2026, 1, 1, 12, 30, tzinfo=UTC)

RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0001")
OTHER_RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0002")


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


def effect(
    *,
    effect_id: UUID = EFFECT,
    state: EffectState = EffectState.PROPOSED,
    sequence: int = 0,
    target: CanonicalResource = RESOURCE,
    operation: str = "mail.create_draft",
    binding_overrides: dict[str, object] | None = None,
) -> LogicalEffect:
    candidate = proposal()
    return LogicalEffect(
        effect_id=effect_id,
        binding=binding(**(binding_overrides or {})),
        effect_class=EffectClass.EXTERNAL_WRITE,
        target=target,
        operation=operation,
        proposal_digest=proposal_digest(candidate, POLICY),
        idempotency_reference=DIGEST_B,
        state=state,
        current_attempt_sequence=sequence,
    )


def retry_authority(*, max_attempts: int = 4, expires_at: datetime = T_LATER) -> RetryAuthority:
    return RetryAuthority(
        proposal_digest=proposal_digest(proposal(), POLICY),
        policy_version=POLICY,
        max_attempts=max_attempts,
        expires_at=expires_at,
    )


def request(
    *,
    effect_model: LogicalEffect | None = None,
    approval_version: int = 1,
    expected_version: int = 0,
    authorized_at: datetime = T0,
    retry: RetryAuthority | None = None,
) -> AuthorizeAttemptRequest:
    candidate = proposal()
    return AuthorizeAttemptRequest(
        principal_id=effect_model.binding.owner_id if effect_model else OWNER,
        effect=effect_model or effect(),
        proposal=candidate,
        decision=decision(candidate),
        approval=ApprovalConsumption(
            approval_id=APPROVAL,
            version=approval_version,
            expires_at=T_EXPIRES,
            state=ApprovalState.GRANTED,
        ),
        lease_fence=fence(),
        expected_version=expected_version,
        authorized_at=authorized_at,
        retry_authority=retry,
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


def seed_lease(
    connection: sqlite3.Connection,
    *,
    owner: UUID = OWNER,
    tenant: UUID = TENANT,
    fence_token: int = 7,
    expires_at: datetime = T_LATER,
    policy: str = POLICY,
    epoch: int = 3,
) -> None:
    connection.execute(
        "INSERT INTO effect_journal_lease"
        " (owner_id, tenant_id, run_id, holder_id, fence, expires_at,"
        " policy_version, authority_epoch)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(owner),
            str(tenant),
            str(RUN),
            str(HOLDER),
            fence_token,
            expires_at.isoformat(),
            policy,
            epoch,
        ),
    )


def seed_approval(
    connection: sqlite3.Connection,
    *,
    owner: UUID = OWNER,
    tenant: UUID = TENANT,
    approval_id: UUID = APPROVAL,
    version: int = 1,
    state: str = "granted",
    expires_at: datetime = T_EXPIRES,
    run_id: UUID = RUN,
    task_id: UUID = TASK,
    bound_digest: str = proposal_digest(proposal(), POLICY),
    policy: str = POLICY,
    epoch: int = 3,
) -> None:
    connection.execute(
        "INSERT INTO effect_journal_approval"
        " (owner_id, tenant_id, approval_id, version, state, expires_at,"
        " run_id, task_id, proposal_digest, policy_version, authority_epoch)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(owner),
            str(tenant),
            str(approval_id),
            version,
            state,
            expires_at.isoformat(),
            str(run_id),
            str(task_id),
            bound_digest,
            policy,
            epoch,
        ),
    )


def seed_retry_authority(
    connection: sqlite3.Connection,
    *,
    owner: UUID = OWNER,
    tenant: UUID = TENANT,
    effect_id: UUID = EFFECT,
    max_attempts: int = 4,
    expires_at: datetime = T_LATER,
    bound_digest: str = proposal_digest(proposal(), POLICY),
    policy: str = POLICY,
) -> None:
    connection.execute(
        "INSERT INTO effect_journal_retry_authority"
        " (owner_id, tenant_id, effect_id, proposal_digest, policy_version,"
        " max_attempts, expires_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            str(owner),
            str(tenant),
            str(effect_id),
            bound_digest,
            policy,
            max_attempts,
            expires_at.isoformat(),
        ),
    )


def settle_pre_dispatch_failure(
    connection: sqlite3.Connection,
    *,
    effect_id: UUID = EFFECT,
    sequence: int = 1,
    include_proof: bool = True,
) -> None:
    """Simulate the committed predecessor revocation and its proof row."""
    connection.execute(
        "UPDATE effect_journal_attempt"
        " SET state = ?, evidence_kind = ?, evidence_digest = ?"
        " WHERE owner_id = ? AND effect_id = ? AND sequence = ?",
        (
            AttemptState.PRE_DISPATCH_FAILED.value,
            "pre_dispatch_failed",
            DIGEST_C,
            str(OWNER),
            str(effect_id),
            sequence,
        ),
    )

    if include_proof:
        connection.execute(
            "INSERT INTO effect_journal_predispatch_evidence"
            " (owner_id, tenant_id, effect_id, attempt_sequence, claim_digest,"
            " evidence_kind, evidence_digest, observed_at, trusted_executor,"
            " request_digest, recorded_at)"
            " SELECT owner_id, tenant_id, effect_id, sequence, claim_digest,"
            " evidence_kind, evidence_digest, recorded_at, 1, ?, recorded_at"
            " FROM effect_journal_attempt WHERE owner_id = ? AND effect_id = ? AND sequence = ?",
            (DIGEST_A, str(OWNER), str(effect_id), sequence),
        )


def rows(connection: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    connection.row_factory = sqlite3.Row
    return list(connection.execute(f"SELECT * FROM {table}").fetchall())


def timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value)


def test_successful_authorization_persists_typed_metadata_only(
    connection: sqlite3.Connection, db_path: Path
) -> None:
    seed_lease(connection)
    seed_approval(connection)

    receipt = authorize_effect_attempt(
        connection,
        principal=principal(),
        request=request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
    )

    assert isinstance(receipt, AuthorizeAttemptReceipt)
    assert receipt.committed_version == 1
    assert receipt.effect_state is EffectState.AUTHORIZED
    assert receipt.attempt.state is AttemptState.CLAIMED
    assert receipt.attempt.sequence == 1
    assert receipt.attempt.claim_digest == receipt.claim.digest()
    assert receipt.claim.invocation_id == INVOCATION
    assert receipt.event_sequence == 1

    effect_rows = rows(connection, "effect_journal_effect")
    assert len(effect_rows) == 1
    assert effect_rows[0]["state"] == "authorized"
    assert effect_rows[0]["current_attempt_sequence"] == 1
    assert effect_rows[0]["version"] == 1
    assert effect_rows[0]["proposal_digest"] == proposal_digest(proposal(), POLICY)

    attempt_rows = rows(connection, "effect_journal_attempt")
    assert len(attempt_rows) == 1
    assert attempt_rows[0]["claim_digest"] == receipt.claim.digest()
    assert attempt_rows[0]["state"] == "claimed"

    approval_rows = rows(connection, "effect_journal_approval")
    assert approval_rows[0]["state"] == "consumed"
    assert approval_rows[0]["version"] == 2
    assert approval_rows[0]["effect_id"] == str(EFFECT)

    event_rows = rows(connection, "effect_journal_event")
    assert len(event_rows) == 1
    assert event_rows[0]["sequence"] == 1
    assert event_rows[0]["kind"] == "effect.authorized"
    assert event_rows[0]["evidence_digest"] == request().digest()

    persisted = db_path.read_bytes()
    assert receipt.claim.model_dump_json().encode() not in persisted
    assert b"arguments" not in persisted


def test_consumed_approval_records_the_actual_invocation(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection)
    seed_approval(connection)

    authorize_effect_attempt(
        connection,
        principal=principal(),
        request=request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
    )

    approval_row = rows(connection, "effect_journal_approval")[0]
    assert approval_row["invocation_id"] == str(INVOCATION)
    assert approval_row["invocation_id"] != str(APPROVAL)


def test_owner_mismatch_is_denied_without_writes(connection: sqlite3.Connection) -> None:
    seed_lease(connection)
    seed_approval(connection)

    with pytest.raises(EffectJournalDenied, match="principal"):
        authorize_effect_attempt(
            connection,
            principal=principal(owner=OTHER_OWNER),
            request=request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_effect") == []
    assert rows(connection, "effect_journal_approval")[0]["state"] == "granted"


def test_tenant_mismatch_is_denied_without_writes(connection: sqlite3.Connection) -> None:
    seed_lease(connection)
    seed_approval(connection)

    with pytest.raises(EffectJournalDenied, match="principal"):
        authorize_effect_attempt(
            connection,
            principal=principal(tenant=OTHER_TENANT),
            request=request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_attempt") == []
    assert rows(connection, "effect_journal_approval")[0]["state"] == "granted"


def test_stale_live_authority_epoch_is_denied(connection: sqlite3.Connection) -> None:
    seed_lease(connection)
    seed_approval(connection)

    with pytest.raises(EffectJournalDenied, match="authority epoch"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=lambda: trusted(epoch=4),
        )
    assert rows(connection, "effect_journal_effect") == []
    assert rows(connection, "effect_journal_approval")[0]["state"] == "granted"


def test_stale_authority_epoch_on_retry_is_denied(connection: sqlite3.Connection) -> None:
    seed_lease(connection)
    seed_approval(connection)
    authorize_effect_attempt(
        connection,
        principal=principal(),
        request=request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
    )
    settle_pre_dispatch_failure(connection)
    seed_retry_authority(connection)

    stale = effect(
        state=EffectState.AUTHORIZED,
        sequence=1,
        binding_overrides={"authority_epoch": 4},
    )
    with pytest.raises(EffectJournalDenied, match="authority epoch"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=request(effect_model=stale, expected_version=1, retry=retry_authority()),
            invocation_id=SECOND_INVOCATION,
            claim_id=SECOND_CLAIM_ID,
            sample_authority=trusted,
        )
    assert len(rows(connection, "effect_journal_attempt")) == 1


def test_authority_is_sampled_inside_the_write_transaction(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection, expires_at=T_END)
    seed_approval(connection)
    sampled_at = T0 + timedelta(seconds=1)

    def sample() -> TrustedAuthority:
        assert connection.in_transaction
        return trusted(now=sampled_at)

    candidate = request().model_copy(update={"lease_fence": fence(expires_at=T_END)})
    receipt = authorize_effect_attempt(
        connection,
        principal=principal(),
        request=candidate,
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=sample,
    )

    assert receipt.claim.issued_at == sampled_at
    assert receipt.attempt.recorded_at == sampled_at
    effect_row = rows(connection, "effect_journal_effect")[0]
    assert timestamp(effect_row["created_at"]) == sampled_at
    assert timestamp(effect_row["updated_at"]) == sampled_at
    attempt_row = rows(connection, "effect_journal_attempt")[0]
    assert timestamp(attempt_row["recorded_at"]) == sampled_at
    assert timestamp(attempt_row["claim_issued_at"]) == sampled_at
    event_row = rows(connection, "effect_journal_event")[0]
    assert timestamp(event_row["created_at"]) == sampled_at

    # The caller-authored request time stays inside the request digest for
    # audit, even though persisted timing comes from the sampled clock.
    assert candidate.authorized_at == T0
    assert attempt_row["authorization_digest"] == candidate.digest()
    assert event_row["evidence_digest"] == candidate.digest()


def test_caller_time_ahead_of_the_trusted_clock_is_denied(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection)
    seed_approval(connection)
    future = request().model_copy(update={"authorized_at": T_LATER})

    with pytest.raises(EffectJournalDenied, match="ahead of the trusted clock"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=future,
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_effect") == []
    assert rows(connection, "effect_journal_approval")[0]["state"] == "granted"


def test_backdated_request_cannot_revive_an_expired_approval(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection, expires_at=T_END)
    seed_approval(connection, expires_at=T_EXPIRES)
    backdated = request().model_copy(update={"lease_fence": fence(expires_at=T_END)})

    with pytest.raises(EffectJournalDenied, match="approval has expired"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=backdated,
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=lambda: trusted(now=T_LATER),
        )
    assert rows(connection, "effect_journal_effect") == []
    assert rows(connection, "effect_journal_attempt") == []
    approval_rows = rows(connection, "effect_journal_approval")
    assert approval_rows[0]["state"] == "granted"
    assert approval_rows[0]["version"] == 1


def test_backdated_request_cannot_revive_an_expired_lease(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection, expires_at=T_EXPIRES)
    seed_approval(connection)
    backdated = request().model_copy(update={"lease_fence": fence(expires_at=T_EXPIRES)})

    with pytest.raises(EffectJournalDenied, match="lease fence has expired"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=backdated,
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=lambda: trusted(now=T_LATER),
        )
    assert rows(connection, "effect_journal_effect") == []
    assert rows(connection, "effect_journal_approval")[0]["state"] == "granted"


def test_backdated_request_cannot_bypass_live_policy(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection)
    seed_approval(connection)

    with pytest.raises(EffectJournalDenied, match="policy version is stale"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=lambda: trusted(policy="v2"),
        )
    assert rows(connection, "effect_journal_effect") == []
    assert rows(connection, "effect_journal_approval")[0]["state"] == "granted"


def test_effect_target_must_match_the_approved_proposal_resource(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection)
    seed_approval(connection)
    tampered = request().model_copy(update={"effect": effect(target=OTHER_RESOURCE)})

    with pytest.raises(EffectJournalDenied, match="target does not match"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=tampered,
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_effect") == []
    assert rows(connection, "effect_journal_attempt") == []
    assert rows(connection, "effect_journal_approval")[0]["state"] == "granted"


def test_effect_operation_must_be_exactly_the_approved_tool_name(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection)
    seed_approval(connection)
    translated = request().model_copy(update={"effect": effect(operation="send_draft")})

    with pytest.raises(EffectJournalDenied, match="operation does not match"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=translated,
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_effect") == []
    assert rows(connection, "effect_journal_attempt") == []
    assert rows(connection, "effect_journal_approval")[0]["state"] == "granted"


def test_lease_fence_mismatch_is_denied(connection: sqlite3.Connection) -> None:
    seed_lease(connection)
    seed_approval(connection)

    wrong_fence = request().model_copy(update={"lease_fence": fence(fence=8)})
    with pytest.raises(EffectJournalDenied, match="lease"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=wrong_fence,
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_effect") == []


def test_stale_lease_epoch_is_denied(connection: sqlite3.Connection) -> None:
    seed_lease(connection, epoch=2)
    seed_approval(connection)

    with pytest.raises(EffectJournalDenied, match="lease authority epoch"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_effect") == []


def test_expired_approval_is_denied_and_not_consumed(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection)
    seed_approval(connection, expires_at=T0)

    with pytest.raises(EffectJournalDenied, match="expired"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
        )
    approval_rows = rows(connection, "effect_journal_approval")
    assert approval_rows[0]["state"] == "granted"
    assert approval_rows[0]["version"] == 1
    assert rows(connection, "effect_journal_effect") == []


def test_approval_bound_to_another_run_is_denied(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection)
    seed_approval(connection, run_id=OTHER_RUN)

    with pytest.raises(EffectJournalDenied, match="run and task"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_effect") == []
    assert rows(connection, "effect_journal_approval")[0]["state"] == "granted"


def test_approval_bound_to_another_proposal_is_denied(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection)
    seed_approval(connection, bound_digest=DIGEST_C)

    with pytest.raises(EffectJournalDenied, match="exact proposal"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_effect") == []
    assert rows(connection, "effect_journal_approval")[0]["state"] == "granted"


def test_consumed_approval_cannot_be_replayed_for_another_effect(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection)
    seed_approval(connection)
    authorize_effect_attempt(
        connection,
        principal=principal(),
        request=request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
    )

    replay = request(effect_model=effect(effect_id=SECOND_EFFECT))
    with pytest.raises(EffectJournalConflict, match="already been consumed"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=replay,
            invocation_id=SECOND_INVOCATION,
            claim_id=SECOND_CLAIM_ID,
            sample_authority=trusted,
        )
    assert len(rows(connection, "effect_journal_effect")) == 1


def test_stale_attempt_version_conflicts(connection: sqlite3.Connection) -> None:
    seed_lease(connection)
    seed_approval(connection)
    authorize_effect_attempt(
        connection,
        principal=principal(),
        request=request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
    )
    settle_pre_dispatch_failure(connection)
    seed_retry_authority(connection)

    retry = request(
        effect_model=effect(state=EffectState.AUTHORIZED, sequence=1),
        expected_version=0,
        retry=retry_authority(),
    )
    with pytest.raises(EffectJournalConflict, match="version"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=retry,
            invocation_id=SECOND_INVOCATION,
            claim_id=SECOND_CLAIM_ID,
            sample_authority=trusted,
        )
    effect_rows = rows(connection, "effect_journal_effect")
    assert effect_rows[0]["version"] == 1
    assert len(rows(connection, "effect_journal_attempt")) == 1


def test_injected_failure_rolls_back_approval_and_journal(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection)
    seed_approval(connection)
    connection.execute(
        "CREATE TRIGGER fail_authorization_event"
        " BEFORE INSERT ON effect_journal_event"
        " BEGIN SELECT RAISE(ABORT, 'injected event failure'); END"
    )

    with pytest.raises(EffectJournalConflict):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
        )

    approval_rows = rows(connection, "effect_journal_approval")
    assert approval_rows[0]["state"] == "granted"
    assert approval_rows[0]["version"] == 1
    assert rows(connection, "effect_journal_effect") == []
    assert rows(connection, "effect_journal_attempt") == []
    assert rows(connection, "effect_journal_event") == []

    connection.execute("DROP TRIGGER fail_authorization_event")
    receipt = authorize_effect_attempt(
        connection,
        principal=principal(),
        request=request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
    )
    assert receipt.claim.attempt_sequence == 1


@pytest.mark.parametrize("unproven_failure_state", [False, True])
def test_retry_requires_durable_pre_dispatch_failure_evidence(
    connection: sqlite3.Connection,
    unproven_failure_state: bool,
) -> None:
    seed_lease(connection)
    seed_approval(connection)
    authorize_effect_attempt(
        connection,
        principal=principal(),
        request=request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
    )
    seed_retry_authority(connection)

    if unproven_failure_state:
        settle_pre_dispatch_failure(connection, include_proof=False)

    # A claim or unsupported state marker cannot prove non-dispatch.
    retry = request(
        effect_model=effect(state=EffectState.AUTHORIZED, sequence=1),
        expected_version=1,
        retry=retry_authority(),
    )
    with pytest.raises(EffectJournalDenied, match="pre-dispatch failure evidence"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=retry,
            invocation_id=SECOND_INVOCATION,
            claim_id=SECOND_CLAIM_ID,
            sample_authority=trusted,
        )
    assert len(rows(connection, "effect_journal_attempt")) == 1
    effect_rows = rows(connection, "effect_journal_effect")
    assert effect_rows[0]["current_attempt_sequence"] == 1
    assert effect_rows[0]["version"] == 1


def test_retry_rejects_mismatched_retry_authority(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection)
    seed_approval(connection)
    authorize_effect_attempt(
        connection,
        principal=principal(),
        request=request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
    )
    settle_pre_dispatch_failure(connection)
    seed_retry_authority(connection, max_attempts=3)

    inflated = request(
        effect_model=effect(state=EffectState.AUTHORIZED, sequence=1),
        expected_version=1,
        retry=retry_authority(max_attempts=8),
    )
    with pytest.raises(EffectJournalDenied, match="original authorization"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=inflated,
            invocation_id=SECOND_INVOCATION,
            claim_id=SECOND_CLAIM_ID,
            sample_authority=trusted,
        )
    assert len(rows(connection, "effect_journal_attempt")) == 1


def test_retry_uses_retry_authority_without_replaying_approval(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection)
    seed_approval(connection)
    first = authorize_effect_attempt(
        connection,
        principal=principal(),
        request=request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
    )
    settle_pre_dispatch_failure(connection)
    seed_retry_authority(connection)

    retry = request(
        effect_model=effect(state=EffectState.AUTHORIZED, sequence=1),
        expected_version=1,
        retry=retry_authority(),
    )
    second = authorize_effect_attempt(
        connection,
        principal=principal(),
        request=retry,
        invocation_id=SECOND_INVOCATION,
        claim_id=SECOND_CLAIM_ID,
        sample_authority=trusted,
    )

    assert second.attempt.sequence == 2
    assert second.committed_version == 2
    assert second.event_sequence == 2
    assert second.claim.digest() != first.claim.digest()

    approval_rows = rows(connection, "effect_journal_approval")
    assert approval_rows[0]["state"] == "consumed"
    assert approval_rows[0]["version"] == 2
    assert approval_rows[0]["invocation_id"] == str(INVOCATION)
    effect_rows = rows(connection, "effect_journal_effect")
    assert effect_rows[0]["current_attempt_sequence"] == 2
    assert effect_rows[0]["version"] == 2
    assert len(rows(connection, "effect_journal_attempt")) == 2


def test_claim_identifier_reuse_conflicts(connection: sqlite3.Connection) -> None:
    seed_lease(connection)
    seed_approval(connection)
    authorize_effect_attempt(
        connection,
        principal=principal(),
        request=request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
    )

    with pytest.raises(EffectJournalConflict):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=request(effect_model=effect(effect_id=SECOND_EFFECT)),
            invocation_id=SECOND_INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
        )
    assert len(rows(connection, "effect_journal_attempt")) == 1


def test_cross_tenant_foreign_key_is_rejected(connection: sqlite3.Connection) -> None:
    seed_lease(connection)
    seed_approval(connection)
    authorize_effect_attempt(
        connection,
        principal=principal(),
        request=request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
    )

    # The effect belongs to TENANT; a child row claiming OTHER_TENANT must fail
    # the composite (owner, tenant, effect) foreign key.
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO effect_journal_event"
            " (owner_id, tenant_id, run_id, sequence, effect_id, kind,"
            " evidence_digest, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(OWNER),
                str(OTHER_TENANT),
                str(RUN),
                99,
                str(EFFECT),
                "tampered",
                DIGEST_A,
                T0.isoformat(),
            ),
        )
    assert len(rows(connection, "effect_journal_event")) == 1


def test_competing_connections_cannot_both_consume_the_approval(db_path: Path) -> None:
    setup = connect(db_path)
    ensure_effect_journal_schema(setup)
    seed_lease(setup)
    seed_approval(setup)
    setup.close()

    barrier = threading.Barrier(2)
    results: list[object] = []
    lock = threading.Lock()

    def worker(invocation: UUID, claim: UUID) -> None:
        connection = connect(db_path)
        try:
            barrier.wait(timeout=5)
            try:
                results.append(
                    authorize_effect_attempt(
                        connection,
                        principal=principal(),
                        request=request(),
                        invocation_id=invocation,
                        claim_id=claim,
                        sample_authority=trusted,
                    )
                )
            except (EffectJournalConflict, EffectJournalDenied) as error:
                with lock:
                    results.append(error)
        finally:
            connection.close()

    threads = [
        threading.Thread(target=worker, args=(INVOCATION, CLAIM_ID)),
        threading.Thread(target=worker, args=(SECOND_INVOCATION, SECOND_CLAIM_ID)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    receipts = [item for item in results if isinstance(item, AuthorizeAttemptReceipt)]
    failures = [item for item in results if isinstance(item, Exception)]
    assert len(receipts) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], (EffectJournalConflict, EffectJournalDenied))

    check = connect(db_path)
    try:
        assert len(rows(check, "effect_journal_effect")) == 1
        assert len(rows(check, "effect_journal_attempt")) == 1
        approval_rows = rows(check, "effect_journal_approval")
        assert approval_rows[0]["state"] == "consumed"
        assert approval_rows[0]["version"] == 2
    finally:
        check.close()
