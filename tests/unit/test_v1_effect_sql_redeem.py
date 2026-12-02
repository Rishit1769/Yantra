"""Red-first SQLite transaction B (claim redemption) fixtures for the effect journal."""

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
    EffectBinding,
    EffectState,
    LeaseFence,
    LogicalEffect,
    RedeemClaimReceipt,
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
SECOND_CLAIM_ID = UUID("00000000-0000-4000-8000-0000000000b7")
HOLDER = UUID("00000000-0000-4000-8000-0000000000a8")
OTHER_HOLDER = UUID("00000000-0000-4000-8000-0000000000b8")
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


def authorize_request(
    *, lease_fence: LeaseFence | None = None, authorized_at: datetime = T0
) -> AuthorizeAttemptRequest:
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
        lease_fence=lease_fence or fence(),
        expected_version=0,
        authorized_at=authorized_at,
        retry_authority=None,
    )


def redeem_request(
    claim: DispatchClaim,
    *,
    redeemed_at: datetime = T0,
    policy: str = POLICY,
) -> RedeemClaimRequest:
    return RedeemClaimRequest(
        effect_id=claim.effect_id,
        invocation_id=claim.invocation_id,
        attempt_sequence=claim.attempt_sequence,
        claim=claim,
        lease_fence=claim.lease_fence,
        expected_policy_version=policy,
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


def seed_lease(
    connection: sqlite3.Connection,
    *,
    expires_at: datetime = T_LATER,
    policy: str = POLICY,
    epoch: int = 3,
) -> None:
    connection.execute(
        "INSERT INTO effect_journal_lease"
        " (owner_id, tenant_id, run_id, holder_id, fence, expires_at,"
        " policy_version, authority_epoch)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (str(OWNER), str(TENANT), str(RUN), str(HOLDER), 7, expires_at.isoformat(), policy, epoch),
    )


def seed_approval(connection: sqlite3.Connection, *, expires_at: datetime = T_EXPIRES) -> None:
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
            expires_at.isoformat(),
            str(RUN),
            str(TASK),
            proposal_digest(proposal(), POLICY),
            POLICY,
            3,
        ),
    )


def authorize(
    connection: sqlite3.Connection,
    *,
    lease_expires: datetime = T_LATER,
    approval_expires: datetime = T_EXPIRES,
    authorized_at: datetime = T0,
) -> AuthorizeAttemptReceipt:
    seed_lease(connection, expires_at=lease_expires)
    seed_approval(connection, expires_at=approval_expires)
    return authorize_effect_attempt(
        connection,
        principal=principal(),
        request=authorize_request(
            lease_fence=fence(expires_at=lease_expires), authorized_at=authorized_at
        ),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=lambda: trusted(now=authorized_at),
    )


def rows(connection: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    connection.row_factory = sqlite3.Row
    return list(connection.execute(f"SELECT * FROM {table}").fetchall())


def test_authority_is_sampled_under_the_write_lock(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    def sample() -> TrustedAuthority:
        assert connection.in_transaction
        return trusted(now=T0 + timedelta(seconds=31))

    with pytest.raises(EffectJournalDenied, match="expired"):
        redeem_effect_claim(
            connection,
            principal=principal(),
            request=redeem_request(authorized.claim),
            sample_authority=sample,
        )

    assert rows(connection, "effect_journal_outbound_intent") == []


def test_single_redemption_commits_outbound_intent(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    redeem = redeem_request(authorized.claim)

    receipt = redeem_effect_claim(
        connection, principal=principal(), request=redeem, sample_authority=trusted
    )

    assert isinstance(receipt, RedeemClaimReceipt)
    assert receipt.effect_state is EffectState.IN_PROGRESS
    assert receipt.attempt_state is AttemptState.REDEEMED
    assert receipt.committed_version == 2
    assert receipt.claim_digest == authorized.claim.digest()
    assert receipt.outbound_intent.effect_id == EFFECT
    assert receipt.outbound_intent.invocation_id == INVOCATION
    assert receipt.outbound_intent.claim_digest == authorized.claim.digest()

    attempt_rows = rows(connection, "effect_journal_attempt")
    assert len(attempt_rows) == 1
    assert attempt_rows[0]["state"] == "redeemed"
    effect_rows = rows(connection, "effect_journal_effect")
    assert effect_rows[0]["state"] == "in_progress"
    assert effect_rows[0]["version"] == 2

    intent_rows = rows(connection, "effect_journal_outbound_intent")
    assert len(intent_rows) == 1
    assert intent_rows[0]["claim_digest"] == authorized.claim.digest()
    assert intent_rows[0]["intent_digest"] == receipt.outbound_intent.digest()

    event_rows = rows(connection, "effect_journal_event")
    assert [row["kind"] for row in event_rows] == ["effect.authorized", "effect.redeemed"]
    assert [row["sequence"] for row in event_rows] == [1, 2]

    approval_row = rows(connection, "effect_journal_approval")[0]
    assert approval_row["state"] == "consumed"
    assert approval_row["invocation_id"] == str(INVOCATION)


def test_repeated_redemption_never_returns_a_second_permit(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem = redeem_request(authorized.claim)
    redeem_effect_claim(connection, principal=principal(), request=redeem, sample_authority=trusted)

    with pytest.raises(EffectJournalConflict, match="already been redeemed"):
        redeem_effect_claim(
            connection, principal=principal(), request=redeem, sample_authority=trusted
        )

    assert len(rows(connection, "effect_journal_outbound_intent")) == 1
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "redeemed"


def test_concurrent_redemption_has_one_winner(db_path: Path) -> None:
    setup = connect(db_path)
    ensure_effect_journal_schema(setup)
    authorized = authorize(setup)
    setup.close()

    redeem = redeem_request(authorized.claim)
    barrier = threading.Barrier(2)
    results: list[object] = []
    lock = threading.Lock()

    def worker() -> None:
        connection = connect(db_path)
        try:
            barrier.wait(timeout=5)
            try:
                results.append(
                    redeem_effect_claim(
                        connection, principal=principal(), request=redeem, sample_authority=trusted
                    )
                )
            except (EffectJournalConflict, EffectJournalDenied) as error:
                with lock:
                    results.append(error)
        finally:
            connection.close()

    threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    receipts = [item for item in results if isinstance(item, RedeemClaimReceipt)]
    failures = [item for item in results if isinstance(item, Exception)]
    assert len(receipts) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], (EffectJournalConflict, EffectJournalDenied))

    check = connect(db_path)
    try:
        assert len(rows(check, "effect_journal_outbound_intent")) == 1
        assert rows(check, "effect_journal_attempt")[0]["state"] == "redeemed"
        assert rows(check, "effect_journal_effect")[0]["state"] == "in_progress"
    finally:
        check.close()


def test_cross_owner_is_denied_without_writes(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalDenied, match="principal"):
        redeem_effect_claim(
            connection,
            principal=principal(owner=OTHER_OWNER),
            request=redeem_request(authorized.claim),
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"
    assert rows(connection, "effect_journal_outbound_intent") == []


def test_cross_tenant_is_denied_without_writes(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalDenied, match="principal"):
        redeem_effect_claim(
            connection,
            principal=principal(tenant=OTHER_TENANT),
            request=redeem_request(authorized.claim),
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"
    assert rows(connection, "effect_journal_outbound_intent") == []


def test_changed_claim_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    changed = authorized.claim.model_copy(update={"claim_id": SECOND_CLAIM_ID})

    with pytest.raises(EffectJournalConflict, match="persisted claim"):
        redeem_effect_claim(
            connection,
            principal=principal(),
            request=redeem_request(changed),
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"
    assert rows(connection, "effect_journal_outbound_intent") == []


def test_replaced_lease_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)
    connection.execute(
        "UPDATE effect_journal_lease SET holder_id = ?, fence = ? WHERE owner_id = ?",
        (str(OTHER_HOLDER), 9, str(OWNER)),
    )

    with pytest.raises(EffectJournalDenied, match="lease"):
        redeem_effect_claim(
            connection,
            principal=principal(),
            request=redeem_request(authorized.claim),
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"
    assert rows(connection, "effect_journal_outbound_intent") == []


def test_expired_lease_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection, lease_expires=T0 + timedelta(seconds=20))

    with pytest.raises(EffectJournalDenied, match="lease fence has expired"):
        redeem_effect_claim(
            connection,
            principal=principal(),
            request=redeem_request(authorized.claim),
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=31)),
        )
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"
    assert rows(connection, "effect_journal_outbound_intent") == []


def test_expired_claim_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalDenied, match="claim has expired"):
        redeem_effect_claim(
            connection,
            principal=principal(),
            request=redeem_request(authorized.claim),
            sample_authority=lambda: trusted(now=T0 + timedelta(seconds=31)),
        )
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"
    assert rows(connection, "effect_journal_outbound_intent") == []


def test_stale_policy_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalDenied, match="policy version is stale"):
        redeem_effect_claim(
            connection,
            principal=principal(),
            request=redeem_request(authorized.claim),
            sample_authority=lambda: trusted(policy="v2"),
        )
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"


def test_stale_authority_epoch_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalDenied, match="authority epoch is stale"):
        redeem_effect_claim(
            connection,
            principal=principal(),
            request=redeem_request(authorized.claim),
            sample_authority=lambda: trusted(epoch=4),
        )
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"


def test_future_redemption_time_is_denied(connection: sqlite3.Connection) -> None:
    authorized = authorize(connection)

    with pytest.raises(EffectJournalDenied, match="ahead of the trusted clock"):
        redeem_effect_claim(
            connection,
            principal=principal(),
            request=redeem_request(authorized.claim),
            sample_authority=lambda: trusted(now=T0 - timedelta(seconds=60)),
        )
    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"


def test_rollback_after_partial_writes_restores_state(
    connection: sqlite3.Connection,
) -> None:
    authorized = authorize(connection)
    redeem = redeem_request(authorized.claim)
    connection.execute(
        "CREATE TRIGGER fail_outbound_intent"
        " BEFORE INSERT ON effect_journal_outbound_intent"
        " BEGIN SELECT RAISE(ABORT, 'injected intent failure'); END"
    )

    with pytest.raises(EffectJournalConflict):
        redeem_effect_claim(
            connection, principal=principal(), request=redeem, sample_authority=trusted
        )

    assert rows(connection, "effect_journal_attempt")[0]["state"] == "claimed"
    effect_row = rows(connection, "effect_journal_effect")[0]
    assert effect_row["state"] == "authorized"
    assert effect_row["version"] == 1
    assert rows(connection, "effect_journal_outbound_intent") == []
    assert [row["kind"] for row in rows(connection, "effect_journal_event")] == [
        "effect.authorized"
    ]

    connection.execute("DROP TRIGGER fail_outbound_intent")
    receipt = redeem_effect_claim(
        connection, principal=principal(), request=redeem, sample_authority=trusted
    )
    assert receipt.attempt_state is AttemptState.REDEEMED
    assert len(rows(connection, "effect_journal_outbound_intent")) == 1


def test_restart_persists_outbound_intent(db_path: Path) -> None:
    first = connect(db_path)
    ensure_effect_journal_schema(first)
    authorized = authorize(first)
    receipt = redeem_effect_claim(
        first,
        principal=principal(),
        request=redeem_request(authorized.claim),
        sample_authority=trusted,
    )
    expected_digest = receipt.outbound_intent.digest()
    first.close()

    reopened = connect(db_path)
    try:
        ensure_effect_journal_schema(reopened)
        intent_rows = rows(reopened, "effect_journal_outbound_intent")
        assert len(intent_rows) == 1
        assert intent_rows[0]["claim_digest"] == authorized.claim.digest()
        assert intent_rows[0]["intent_digest"] == expected_digest
        assert intent_rows[0]["invocation_id"] == str(INVOCATION)
        assert rows(reopened, "effect_journal_attempt")[0]["state"] == "redeemed"
        assert rows(reopened, "effect_journal_effect")[0]["state"] == "in_progress"
    finally:
        reopened.close()
