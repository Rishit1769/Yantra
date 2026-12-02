"""Red-first SQLite transaction A fixtures for the original retry grant.

A bounded retry needs authority that was persisted with the *original*
authorization. These tests cover the only seam that writes it: an explicit,
host-verified grant accepted by transaction A on the first attempt and stored
atomically with the approval debit, attempt and event. Nothing here mints a
grant from a retry request, and nothing here dispatches anything external.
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
    DispatchClaim,
    EffectBinding,
    EffectEvidence,
    EffectState,
    EvidenceKind,
    LeaseFence,
    LogicalEffect,
    RetryAuthority,
)
from yantra.storage.effect_sql import (
    EffectJournalConflict,
    EffectJournalDenied,
    OriginalRetryGrant,
    PreDispatchFailureRequest,
    TrustedAuthority,
    authorize_effect_attempt,
    ensure_effect_journal_schema,
    record_pre_dispatch_failure,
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
OTHER_EFFECT = UUID("00000000-0000-4000-8000-0000000000b5")
INVOCATION = UUID("00000000-0000-4000-8000-0000000000a6")
CLAIM_ID = UUID("00000000-0000-4000-8000-0000000000a7")
SECOND_INVOCATION = UUID("00000000-0000-4000-8000-0000000000b6")
SECOND_CLAIM_ID = UUID("00000000-0000-4000-8000-0000000000b7")
HOLDER = UUID("00000000-0000-4000-8000-0000000000a8")
APPROVAL = UUID("00000000-0000-4000-8000-0000000000a9")

POLICY = "v1"
STALE_POLICY = "v0"
ACCOUNT = "synthetic-account"
SCOPE = "mail.draft.create"
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64
DIGEST_D = "d" * 64
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
T_OBSERVED = T0 + timedelta(seconds=1)
T_EXPIRES = datetime(2026, 1, 1, 12, 5, tzinfo=UTC)
T_LATER = datetime(2026, 1, 1, 12, 10, tzinfo=UTC)
T_END = datetime(2026, 1, 1, 12, 30, tzinfo=UTC)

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


def trusted(*, now: datetime = T0) -> TrustedAuthority:
    return TrustedAuthority(now=now, policy_version=POLICY, authority_epoch=3)


def binding() -> EffectBinding:
    return EffectBinding(
        owner_id=OWNER,
        tenant_id=TENANT,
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


BOUND_DIGEST = proposal_digest(proposal(), POLICY)


def fence() -> LeaseFence:
    return LeaseFence(holder_id=HOLDER, fence=7, expires_at=T_LATER)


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


def retry_authority(
    *,
    max_attempts: int = 4,
    expires_at: datetime = T_EXPIRES,
    bound_digest: str = BOUND_DIGEST,
    policy: str = POLICY,
) -> RetryAuthority:
    return RetryAuthority(
        proposal_digest=bound_digest,
        policy_version=policy,
        max_attempts=max_attempts,
        expires_at=expires_at,
    )


def original_grant(
    *,
    owner: UUID = OWNER,
    tenant: UUID = TENANT,
    effect_id: UUID = EFFECT,
    authority: RetryAuthority | None = None,
) -> OriginalRetryGrant:
    return OriginalRetryGrant(
        owner_id=owner,
        tenant_id=tenant,
        effect_id=effect_id,
        authority=authority or retry_authority(),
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


def predispatch_proof(claim: DispatchClaim) -> PreDispatchFailureRequest:
    return PreDispatchFailureRequest(
        binding=claim.binding,
        effect_id=claim.effect_id,
        invocation_id=claim.invocation_id,
        attempt_sequence=claim.attempt_sequence,
        claim_digest=claim.digest(),
        expected_version=1,
        lease_fence=claim.lease_fence,
        evidence=EffectEvidence(
            kind=EvidenceKind.PRE_DISPATCH_FAILED,
            evidence_digest=DIGEST_C,
            observed_at=T_OBSERVED,
            trusted_executor=True,
        ),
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


def rows(connection: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    connection.row_factory = sqlite3.Row
    return list(connection.execute(f"SELECT * FROM {table}").fetchall())


def first_authorization(
    connection: sqlite3.Connection,
    *,
    grant: OriginalRetryGrant | None = None,
) -> AuthorizeAttemptReceipt:
    seed_lease(connection)
    seed_approval(connection)
    return authorize_effect_attempt(
        connection,
        principal=principal(),
        request=authorize_request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
        original_retry_grant=grant,
    )


def record_proven_non_dispatch(
    connection: sqlite3.Connection,
    receipt: AuthorizeAttemptReceipt,
) -> None:
    record_pre_dispatch_failure(
        connection,
        principal=principal(),
        request=predispatch_proof(receipt.claim),
        sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
    )


def assert_no_grant_was_persisted(connection: sqlite3.Connection) -> None:
    assert rows(connection, "effect_journal_retry_authority") == []
    approval_rows = rows(connection, "effect_journal_approval")
    assert approval_rows[0]["state"] == "granted"
    assert approval_rows[0]["version"] == 1


def test_initial_authorization_persists_typed_original_grant(
    connection: sqlite3.Connection,
) -> None:
    grant = original_grant(authority=retry_authority(max_attempts=3))

    receipt = first_authorization(connection, grant=grant)

    assert receipt.attempt.sequence == 1
    assert receipt.committed_version == 1
    grant_rows = rows(connection, "effect_journal_retry_authority")
    assert len(grant_rows) == 1
    stored = grant_rows[0]
    assert stored["owner_id"] == str(OWNER)
    assert stored["tenant_id"] == str(TENANT)
    assert stored["effect_id"] == str(EFFECT)
    assert stored["proposal_digest"] == proposal_digest(proposal(), POLICY)
    assert stored["policy_version"] == POLICY
    assert stored["max_attempts"] == 3
    assert datetime.fromisoformat(stored["expires_at"]) == T_EXPIRES

    approval_rows = rows(connection, "effect_journal_approval")
    assert approval_rows[0]["state"] == "consumed"
    assert approval_rows[0]["version"] == 2
    # The debit records the actual invocation, not the approval.
    assert approval_rows[0]["invocation_id"] == str(INVOCATION)
    attempts = rows(connection, "effect_journal_attempt")
    events = rows(connection, "effect_journal_event")
    assert len(attempts) == 1
    assert [row["kind"] for row in events] == ["effect.authorized"]
    assert events[0]["evidence_digest"] == attempts[0]["authorization_digest"]
    assert events[0]["evidence_digest"] != authorize_request().digest()


def test_failed_grant_insert_rolls_back_the_approval_debit(
    connection: sqlite3.Connection,
) -> None:
    seed_lease(connection)
    seed_approval(connection)
    connection.execute(
        "CREATE TRIGGER fail_retry_authority"
        " BEFORE INSERT ON effect_journal_retry_authority"
        " BEGIN SELECT RAISE(ABORT, 'injected grant failure'); END"
    )

    with pytest.raises(EffectJournalConflict):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=authorize_request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
            original_retry_grant=original_grant(),
        )

    assert rows(connection, "effect_journal_retry_authority") == []
    approval_rows = rows(connection, "effect_journal_approval")
    assert approval_rows[0]["state"] == "granted"
    assert approval_rows[0]["version"] == 1
    assert rows(connection, "effect_journal_effect") == []
    assert rows(connection, "effect_journal_attempt") == []
    assert rows(connection, "effect_journal_event") == []

    connection.execute("DROP TRIGGER fail_retry_authority")
    receipt = authorize_effect_attempt(
        connection,
        principal=principal(),
        request=authorize_request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
        original_retry_grant=original_grant(),
    )
    assert receipt.attempt.sequence == 1
    assert len(rows(connection, "effect_journal_retry_authority")) == 1


@pytest.mark.parametrize(
    ("grant", "message"),
    [
        (original_grant(owner=OTHER_OWNER), "different owner scope"),
        (original_grant(tenant=OTHER_TENANT), "different owner scope"),
        (original_grant(effect_id=OTHER_EFFECT), "different effect"),
        (
            original_grant(authority=retry_authority(bound_digest=DIGEST_D)),
            "exact proposal",
        ),
        (
            original_grant(authority=retry_authority(policy=STALE_POLICY)),
            "does not match the authorization",
        ),
        (
            original_grant(authority=retry_authority(expires_at=T0)),
            "has expired",
        ),
        (
            original_grant(authority=retry_authority(expires_at=T_END)),
            "outlives the original approval",
        ),
    ],
    ids=[
        "foreign-owner",
        "foreign-tenant",
        "other-effect",
        "wrong-proposal-digest",
        "stale-policy",
        "expired-grant",
        "expiry-beyond-approval",
    ],
)
def test_mismatched_original_grant_is_refused(
    connection: sqlite3.Connection,
    grant: OriginalRetryGrant,
    message: str,
) -> None:
    seed_lease(connection)
    seed_approval(connection)

    with pytest.raises(EffectJournalDenied, match=message):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=authorize_request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
            original_retry_grant=grant,
        )

    assert_no_grant_was_persisted(connection)
    assert rows(connection, "effect_journal_effect") == []
    assert rows(connection, "effect_journal_attempt") == []


def test_absence_of_original_grant_refuses_retries(connection: sqlite3.Connection) -> None:
    receipt = first_authorization(connection)
    record_proven_non_dispatch(connection, receipt)
    assert rows(connection, "effect_journal_retry_authority") == []

    retry = authorize_request(
        effect_model=effect(state=EffectState.AUTHORIZED, sequence=1),
        expected_version=2,
        retry=retry_authority(),
        authorized_at=T0 + timedelta(seconds=2),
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
    effect_rows = rows(connection, "effect_journal_effect")
    assert effect_rows[0]["current_attempt_sequence"] == 1
    assert effect_rows[0]["version"] == 2


def test_retry_without_proof_is_refused_with_persisted_grant(
    connection: sqlite3.Connection,
) -> None:
    first_authorization(connection, grant=original_grant())

    retry = authorize_request(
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
    assert len(rows(connection, "effect_journal_retry_authority")) == 1
    approval_rows = rows(connection, "effect_journal_approval")
    assert approval_rows[0]["version"] == 2


def test_late_original_grant_is_refused(connection: sqlite3.Connection) -> None:
    receipt = first_authorization(connection, grant=original_grant())
    record_proven_non_dispatch(connection, receipt)

    retry = authorize_request(
        effect_model=effect(state=EffectState.AUTHORIZED, sequence=1),
        expected_version=2,
        retry=retry_authority(),
        authorized_at=T0 + timedelta(seconds=2),
    )
    with pytest.raises(EffectJournalDenied, match="first authorization"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=retry,
            invocation_id=SECOND_INVOCATION,
            claim_id=SECOND_CLAIM_ID,
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
            original_retry_grant=original_grant(authority=retry_authority(max_attempts=6)),
        )

    grant_rows = rows(connection, "effect_journal_retry_authority")
    assert len(grant_rows) == 1
    # The late, inflated grant was never written over the original one.
    assert grant_rows[0]["max_attempts"] == 4
    assert len(rows(connection, "effect_journal_attempt")) == 1


def test_bounded_retry_runs_through_the_real_journal(
    connection: sqlite3.Connection,
) -> None:
    first = first_authorization(connection, grant=original_grant())
    record_proven_non_dispatch(connection, first)

    retry = authorize_request(
        effect_model=effect(state=EffectState.AUTHORIZED, sequence=1),
        expected_version=2,
        retry=retry_authority(),
        authorized_at=T0 + timedelta(seconds=2),
    )
    second = authorize_effect_attempt(
        connection,
        principal=principal(),
        request=retry,
        invocation_id=SECOND_INVOCATION,
        claim_id=SECOND_CLAIM_ID,
        sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
    )

    assert second.attempt.sequence == 2
    assert second.attempt.state is AttemptState.CLAIMED
    assert second.committed_version == 3
    assert second.event_sequence == 3
    assert second.claim.digest() != first.claim.digest()

    approval_rows = rows(connection, "effect_journal_approval")
    assert approval_rows[0]["state"] == "consumed"
    assert approval_rows[0]["version"] == 2
    assert approval_rows[0]["invocation_id"] == str(INVOCATION)
    effect_rows = rows(connection, "effect_journal_effect")
    assert effect_rows[0]["current_attempt_sequence"] == 2
    assert effect_rows[0]["version"] == 3
    assert [row["kind"] for row in rows(connection, "effect_journal_event")] == [
        "effect.authorized",
        "effect.pre_dispatch_failed",
        "effect.authorized",
    ]
    # Retrying consumed the original grant without widening or replacing it.
    grant_rows = rows(connection, "effect_journal_retry_authority")
    assert len(grant_rows) == 1
    assert grant_rows[0]["max_attempts"] == 4


def test_retry_cannot_inflate_the_persisted_grant(
    connection: sqlite3.Connection,
) -> None:
    first = first_authorization(connection, grant=original_grant())
    record_proven_non_dispatch(connection, first)

    inflated = authorize_request(
        effect_model=effect(state=EffectState.AUTHORIZED, sequence=1),
        expected_version=2,
        retry=retry_authority(max_attempts=6),
        authorized_at=T0 + timedelta(seconds=2),
    )
    with pytest.raises(EffectJournalDenied, match="original authorization"):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=inflated,
            invocation_id=SECOND_INVOCATION,
            claim_id=SECOND_CLAIM_ID,
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=2)),
        )

    assert len(rows(connection, "effect_journal_attempt")) == 1


def test_attempt_beyond_the_finite_maximum_is_not_expressible() -> None:
    with pytest.raises(ValueError, match="does not permit"):
        authorize_request(
            effect_model=effect(state=EffectState.AUTHORIZED, sequence=2),
            expected_version=3,
            retry=retry_authority(max_attempts=2),
            authorized_at=T0 + timedelta(seconds=4),
        )
