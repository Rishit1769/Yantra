"""Red-first trusted approval and lease provisioning for the SQLite effect journal."""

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
    AuthorizeAttemptRequest,
    EffectBinding,
    EffectState,
    LeaseFence,
    LogicalEffect,
    RetryAuthority,
)
from yantra.storage.effect_sql import (
    MAX_LEASE_LIFETIME,
    EffectJournalConflict,
    EffectJournalDenied,
    LeaseProvisioningRequest,
    TrustedAuthority,
    authorize_effect_attempt,
    ensure_effect_journal_schema,
    persist_trusted_approval,
    provision_lease_fence,
)
from yantra.tools.approvals import (
    ApprovalDecision,
    ApprovalPreview,
    ApprovalPreviewArgument,
    ApprovalRequest,
    ApprovalStatus,
    approval_preview_digest,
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

OWNER = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT = UUID("00000000-0000-4000-8000-0000000000a2")
OTHER_OWNER = UUID("00000000-0000-4000-8000-0000000000b1")
OTHER_TENANT = UUID("00000000-0000-4000-8000-0000000000b2")
RUN = UUID("00000000-0000-4000-8000-0000000000a3")
OTHER_RUN = UUID("00000000-0000-4000-8000-0000000000b3")
TASK = UUID("00000000-0000-4000-8000-0000000000a4")
EFFECT = UUID("00000000-0000-4000-8000-0000000000a5")
INVOCATION = UUID("00000000-0000-4000-8000-0000000000a6")
OTHER_INVOCATION = UUID("00000000-0000-4000-8000-0000000000b6")
CLAIM_ID = UUID("00000000-0000-4000-8000-0000000000a7")
HOLDER = UUID("00000000-0000-4000-8000-0000000000a8")
OTHER_HOLDER = UUID("00000000-0000-4000-8000-0000000000b8")
APPROVAL = UUID("00000000-0000-4000-8000-0000000000a9")
INSTANCE = UUID("00000000-0000-4000-8000-0000000000c1")
SESSION = UUID("00000000-0000-4000-8000-0000000000c2")

POLICY = "v1"
ACCOUNT = "synthetic-account"
SCOPE = "mail.draft.create"
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
T_EXPIRES = datetime(2026, 1, 1, 12, 5, tzinfo=UTC)
T_LATER = datetime(2026, 1, 1, 12, 10, tzinfo=UTC)
T_AFTER_EXPIRY = datetime(2026, 1, 1, 12, 20, tzinfo=UTC)
T_END = datetime(2026, 1, 1, 12, 30, tzinfo=UTC)

RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0001")
SECRET_PREVIEW_BODY = "TOP-SECRET-PREVIEW-BODY"


def connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


def principal(
    *, owner: UUID = OWNER, tenant: UUID = TENANT, instance: UUID = INSTANCE
) -> Principal:
    return Principal(
        owner_id=owner,
        tenant_id=tenant,
        instance_id=instance,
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


def preview(*, candidate: GrantProposal | None = None, **overrides: object) -> ApprovalPreview:
    candidate = candidate or proposal()
    values: dict[str, object] = {
        "tool_name": candidate.tool_name,
        "tool_version": candidate.tool_version,
        "effect_class": candidate.effect_class,
        "resource_kind": candidate.resource.kind,
        "resource": candidate.resource.identifier,
        "account": candidate.account,
        "policy_version": POLICY,
        "authority_epoch": 3,
        "required_scopes": candidate.required_scopes,
        "arguments": (ApprovalPreviewArgument(name="body", value=SECRET_PREVIEW_BODY),),
        "consequences": "Creates or changes state outside this machine on the selected account.",
        "execution_id": INVOCATION,
        "arguments_sha256": DIGEST_A,
        "proposal_digest": proposal_digest(candidate, POLICY),
        "expires_at": T_EXPIRES,
    }
    values.update(overrides)
    return ApprovalPreview.model_validate(values)


def approval_request(
    *,
    exact_proposal: GrantProposal | None = None,
    approved_preview: ApprovalPreview | None = None,
    **overrides: object,
) -> ApprovalRequest:
    candidate = exact_proposal or proposal()
    trusted_preview = approved_preview or preview(candidate=candidate)
    values: dict[str, object] = {
        "request_id": APPROVAL,
        "run_id": RUN,
        "session_id": SESSION,
        "invocation_id": INVOCATION,
        "tool_name": candidate.tool_name,
        "definition_identity": 1,
        "required_scopes": candidate.required_scopes,
        "risk_level": ToolRiskLevel.LOW,
        "policy_effect": PolicyEffect.APPROVAL_REQUIRED,
        "policy_reason": PolicyReason.APPROVAL_REQUIRED,
        "arguments_sha256": DIGEST_A,
        "authorization_sha256": DIGEST_B,
        "exact_binding": ExactDispatchBinding(
            principal_id=OWNER,
            policy_version=POLICY,
            authority_epoch=3,
            proposal=candidate,
            decision=decision(candidate),
        ),
        "expires_at": T_EXPIRES,
        "owner_id": OWNER,
        "tenant_id": TENANT,
        "instance_id": INSTANCE,
        "preview": trusted_preview,
    }
    values.update(overrides)
    return ApprovalRequest.model_validate(values)


def approval_decision(
    *,
    approved_preview: ApprovalPreview | None = None,
    **overrides: object,
) -> ApprovalDecision:
    values: dict[str, object] = {
        "request_id": APPROVAL,
        "status": ApprovalStatus.APPROVED,
        "authorization_sha256": DIGEST_B,
        "approver_principal_id": OWNER,
        "approver_tenant_id": TENANT,
        "approver_instance_id": INSTANCE,
        "execution_id": INVOCATION,
        "preview_sha256": approval_preview_digest(approved_preview or preview()),
    }
    values.update(overrides)
    return ApprovalDecision.model_validate(values)


def fence(**overrides: object) -> LeaseFence:
    values: dict[str, object] = {"holder_id": HOLDER, "fence": 7, "expires_at": T_LATER}
    values.update(overrides)
    return LeaseFence.model_validate(values)


def effect(
    *,
    state: EffectState = EffectState.PROPOSED,
    sequence: int = 0,
) -> LogicalEffect:
    candidate = proposal()
    return LogicalEffect(
        effect_id=EFFECT,
        binding=binding(),
        effect_class=EffectClass.EXTERNAL_WRITE,
        target=RESOURCE,
        operation="mail.create_draft",
        proposal_digest=proposal_digest(candidate, POLICY),
        idempotency_reference=DIGEST_C,
        state=state,
        current_attempt_sequence=sequence,
    )


def retry_authority() -> RetryAuthority:
    return RetryAuthority(
        proposal_digest=proposal_digest(proposal(), POLICY),
        policy_version=POLICY,
        max_attempts=4,
        expires_at=T_LATER,
    )


def authorize_request(
    *,
    effect_model: LogicalEffect | None = None,
    approval_version: int = 1,
    expected_version: int = 0,
    retry: RetryAuthority | None = None,
    lease: LeaseFence | None = None,
) -> AuthorizeAttemptRequest:
    candidate = proposal()
    return AuthorizeAttemptRequest(
        principal_id=OWNER,
        effect=effect_model or effect(),
        proposal=candidate,
        decision=decision(candidate),
        approval=ApprovalConsumption(
            approval_id=APPROVAL,
            version=approval_version,
            expires_at=T_EXPIRES,
            state=ApprovalState.GRANTED,
        ),
        lease_fence=lease if lease is not None else fence(),
        expected_version=expected_version,
        authorized_at=T0,
        retry_authority=retry,
    )


def lease_request(
    *,
    request_binding: EffectBinding | None = None,
    holder: UUID = HOLDER,
    expected_fence: int = 0,
    expires_at: datetime = T_LATER,
) -> LeaseProvisioningRequest:
    return LeaseProvisioningRequest(
        binding=request_binding or binding(),
        holder_id=holder,
        expected_fence=expected_fence,
        expires_at=expires_at,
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


def rows(connection: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    connection.row_factory = sqlite3.Row
    return list(connection.execute(f"SELECT * FROM {table}").fetchall())


def provision_authority(connection: sqlite3.Connection) -> LeaseFence:
    """Provision one genuine approval and lease without any raw SQL seeding."""
    lease = provision_lease_fence(
        connection, principal=principal(), request=lease_request(), sample_authority=trusted
    )
    persist_trusted_approval(
        connection,
        principal=principal(),
        request=approval_request(),
        decision=approval_decision(),
        binding=binding(),
        sample_authority=trusted,
    )
    return lease


def settle_pre_dispatch_failure(connection: sqlite3.Connection, *, sequence: int = 1) -> None:
    """Simulate the committed predecessor revocation and its proof row."""
    connection.execute(
        "UPDATE effect_journal_attempt SET state = ?, evidence_kind = ?, evidence_digest = ?"
        " WHERE owner_id = ? AND effect_id = ? AND sequence = ?",
        (
            AttemptState.PRE_DISPATCH_FAILED.value,
            "pre_dispatch_failed",
            DIGEST_C,
            str(OWNER),
            str(EFFECT),
            sequence,
        ),
    )
    connection.execute(
        "INSERT INTO effect_journal_predispatch_evidence"
        " (owner_id, tenant_id, effect_id, attempt_sequence, claim_digest,"
        " evidence_kind, evidence_digest, observed_at, trusted_executor,"
        " request_digest, recorded_at)"
        " SELECT owner_id, tenant_id, effect_id, sequence, claim_digest,"
        " evidence_kind, evidence_digest, recorded_at, 1, ?, recorded_at"
        " FROM effect_journal_attempt WHERE owner_id = ? AND effect_id = ? AND sequence = ?",
        (DIGEST_A, str(OWNER), str(EFFECT), sequence),
    )


def test_trusted_grant_and_lease_flow_through_transaction_a_without_raw_seeding(
    connection: sqlite3.Connection,
) -> None:
    lease = provision_authority(connection)

    assert lease == LeaseFence(holder_id=HOLDER, fence=1, expires_at=T_LATER)
    approval_rows = rows(connection, "effect_journal_approval")
    assert len(approval_rows) == 1
    assert approval_rows[0]["state"] == "granted"
    assert approval_rows[0]["version"] == 1
    assert approval_rows[0]["effect_id"] is None
    assert approval_rows[0]["invocation_id"] == str(INVOCATION)
    assert approval_rows[0]["preview_sha256"] == approval_preview_digest(preview())

    receipt = authorize_effect_attempt(
        connection,
        principal=principal(),
        request=authorize_request(lease=lease),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
    )

    assert receipt.claim.lease_fence == lease
    assert receipt.claim.digest() == rows(connection, "effect_journal_attempt")[0]["claim_digest"]
    approval_rows = rows(connection, "effect_journal_approval")
    assert approval_rows[0]["state"] == "consumed"
    assert approval_rows[0]["version"] == 2
    assert approval_rows[0]["effect_id"] == str(EFFECT)


def test_provisioned_row_stores_digests_only_never_the_preview(
    connection: sqlite3.Connection, db_path: Path
) -> None:
    provision_authority(connection)

    persisted = db_path.read_bytes()
    assert SECRET_PREVIEW_BODY.encode() not in persisted
    assert preview().consequences.encode() not in persisted
    row = rows(connection, "effect_journal_approval")[0]
    assert row["argument_sha256"] == DIGEST_A
    assert row["authorization_sha256"] == DIGEST_B
    assert row["preview_sha256"] == approval_preview_digest(preview())


def test_decision_with_a_different_preview_digest_is_refused(
    connection: sqlite3.Connection,
) -> None:
    with pytest.raises(EffectJournalDenied):
        persist_trusted_approval(
            connection,
            principal=principal(),
            request=approval_request(),
            decision=approval_decision(preview_sha256=DIGEST_C),
            binding=binding(),
            sample_authority=trusted,
        )
    with pytest.raises(EffectJournalDenied):
        persist_trusted_approval(
            connection,
            principal=principal(),
            request=approval_request(),
            decision=approval_decision(execution_id=OTHER_INVOCATION),
            binding=binding(),
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_approval") == []


def test_decision_without_complete_approver_identity_is_refused(
    connection: sqlite3.Connection,
) -> None:
    with pytest.raises(EffectJournalDenied):
        persist_trusted_approval(
            connection,
            principal=principal(),
            request=approval_request(),
            decision=approval_decision(
                approver_principal_id=None,
                approver_tenant_id=None,
                approver_instance_id=None,
            ),
            binding=binding(),
            sample_authority=trusted,
        )
    with pytest.raises(EffectJournalDenied):
        persist_trusted_approval(
            connection,
            principal=principal(),
            request=approval_request(),
            decision=approval_decision(execution_id=None),
            binding=binding(),
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_approval") == []


def test_denied_decision_and_mismatched_authorization_are_refused(
    connection: sqlite3.Connection,
) -> None:
    with pytest.raises(EffectJournalDenied):
        persist_trusted_approval(
            connection,
            principal=principal(),
            request=approval_request(),
            decision=approval_decision(status=ApprovalStatus.DENIED),
            binding=binding(),
            sample_authority=trusted,
        )
    with pytest.raises(EffectJournalDenied):
        persist_trusted_approval(
            connection,
            principal=principal(),
            request=approval_request(),
            decision=approval_decision(authorization_sha256=DIGEST_C),
            binding=binding(),
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_approval") == []


def test_foreign_principal_expired_deadline_and_stale_authority_are_refused(
    connection: sqlite3.Connection,
) -> None:
    with pytest.raises(EffectJournalDenied):
        persist_trusted_approval(
            connection,
            principal=principal(tenant=OTHER_TENANT),
            request=approval_request(),
            decision=approval_decision(),
            binding=binding(),
            sample_authority=trusted,
        )
    with pytest.raises(EffectJournalDenied):
        persist_trusted_approval(
            connection,
            principal=principal(),
            request=approval_request(),
            decision=approval_decision(),
            binding=binding(),
            sample_authority=lambda: trusted(now=T_EXPIRES),
        )
    with pytest.raises(EffectJournalDenied):
        persist_trusted_approval(
            connection,
            principal=principal(),
            request=approval_request(),
            decision=approval_decision(),
            binding=binding(),
            sample_authority=lambda: trusted(epoch=4),
        )
    assert rows(connection, "effect_journal_approval") == []


def test_approval_cannot_be_transplanted_to_another_tenant(
    connection: sqlite3.Connection,
) -> None:
    with pytest.raises(EffectJournalDenied, match="outside the authenticated approval scope"):
        persist_trusted_approval(
            connection,
            principal=principal(),
            request=approval_request(),
            decision=approval_decision(),
            binding=binding(tenant_id=OTHER_TENANT),
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_approval") == []


def test_approval_preview_cannot_understate_the_required_scopes(
    connection: sqlite3.Connection,
) -> None:
    incomplete_preview = preview(required_scopes=frozenset())
    with pytest.raises(EffectJournalDenied):
        persist_trusted_approval(
            connection,
            principal=principal(),
            request=approval_request(approved_preview=incomplete_preview),
            decision=approval_decision(approved_preview=incomplete_preview),
            binding=binding(),
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_approval") == []


def test_approval_request_for_another_run_is_refused(connection: sqlite3.Connection) -> None:
    with pytest.raises(EffectJournalDenied):
        persist_trusted_approval(
            connection,
            principal=principal(),
            request=approval_request(run_id=OTHER_RUN),
            decision=approval_decision(),
            binding=binding(),
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_approval") == []


def test_consumed_grant_is_never_reset_or_regranted(connection: sqlite3.Connection) -> None:
    lease = provision_authority(connection)
    authorize_effect_attempt(
        connection,
        principal=principal(),
        request=authorize_request(lease=lease),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
    )

    with pytest.raises(EffectJournalConflict):
        persist_trusted_approval(
            connection,
            principal=principal(),
            request=approval_request(),
            decision=approval_decision(),
            binding=binding(),
            sample_authority=trusted,
        )
    row = rows(connection, "effect_journal_approval")[0]
    assert row["state"] == "consumed"
    assert row["version"] == 2
    assert row["consumed_at"] is not None


def test_transaction_a_refuses_an_approval_pinned_to_another_invocation(
    connection: sqlite3.Connection,
) -> None:
    lease = provision_authority(connection)

    with pytest.raises(EffectJournalDenied):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=authorize_request(lease=lease),
            invocation_id=OTHER_INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_effect") == []
    assert rows(connection, "effect_journal_approval")[0]["state"] == "granted"

    authorize_effect_attempt(
        connection,
        principal=principal(),
        request=authorize_request(lease=lease),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
    )


def test_lease_rotation_is_monotone_and_requires_the_current_token(
    connection: sqlite3.Connection,
) -> None:
    lease = provision_lease_fence(
        connection, principal=principal(), request=lease_request(), sample_authority=trusted
    )
    assert lease.fence == 1

    rotated = provision_lease_fence(
        connection,
        principal=principal(),
        request=lease_request(expected_fence=1),
        sample_authority=trusted,
    )
    assert rotated.fence == 2

    with pytest.raises(EffectJournalConflict):
        provision_lease_fence(
            connection,
            principal=principal(),
            request=lease_request(expected_fence=1),
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_lease")[0]["fence"] == 2


def test_live_lease_cannot_be_stolen_but_an_expired_one_can_fail_over(
    connection: sqlite3.Connection,
) -> None:
    provision_lease_fence(
        connection, principal=principal(), request=lease_request(), sample_authority=trusted
    )

    with pytest.raises(EffectJournalDenied):
        provision_lease_fence(
            connection,
            principal=principal(),
            request=lease_request(holder=OTHER_HOLDER, expected_fence=1),
            sample_authority=trusted,
        )

    failed_over = provision_lease_fence(
        connection,
        principal=principal(),
        request=lease_request(holder=OTHER_HOLDER, expected_fence=1, expires_at=T_END),
        sample_authority=lambda: trusted(now=T_AFTER_EXPIRY),
    )
    assert failed_over == LeaseFence(holder_id=OTHER_HOLDER, fence=2, expires_at=T_END)

    # The old holder's fence is stale: transaction A must refuse it.
    with pytest.raises(EffectJournalDenied):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=authorize_request(lease=fence()),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_effect") == []


def test_lease_expiry_must_be_live_and_bounded(connection: sqlite3.Connection) -> None:
    with pytest.raises(EffectJournalDenied):
        provision_lease_fence(
            connection,
            principal=principal(),
            request=lease_request(expires_at=T0),
            sample_authority=trusted,
        )
    with pytest.raises(EffectJournalDenied):
        provision_lease_fence(
            connection,
            principal=principal(),
            request=lease_request(expires_at=T0 + MAX_LEASE_LIFETIME + timedelta(seconds=1)),
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_lease") == []


def test_lease_requires_live_policy_and_owner_scope(connection: sqlite3.Connection) -> None:
    with pytest.raises(EffectJournalDenied):
        provision_lease_fence(
            connection,
            principal=principal(owner=OTHER_OWNER, tenant=OTHER_TENANT),
            request=lease_request(),
            sample_authority=trusted,
        )
    with pytest.raises(EffectJournalDenied):
        provision_lease_fence(
            connection,
            principal=principal(),
            request=lease_request(request_binding=binding(policy_version="v2")),
            sample_authority=trusted,
        )
    assert rows(connection, "effect_journal_lease") == []


def test_provisioning_never_mints_retry_authority(
    connection: sqlite3.Connection,
) -> None:
    lease = provision_authority(connection)
    authorize_effect_attempt(
        connection,
        principal=principal(),
        request=authorize_request(lease=lease),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=trusted,
    )
    assert rows(connection, "effect_journal_retry_authority") == []
    settle_pre_dispatch_failure(connection)

    with pytest.raises(EffectJournalDenied):
        authorize_effect_attempt(
            connection,
            principal=principal(),
            request=authorize_request(
                effect_model=effect(state=EffectState.AUTHORIZED, sequence=1),
                approval_version=2,
                expected_version=1,
                retry=retry_authority(),
                lease=lease,
            ),
            invocation_id=OTHER_INVOCATION,
            claim_id=UUID("00000000-0000-4000-8000-0000000000b7"),
            sample_authority=trusted,
        )


def test_concurrent_grant_provisioning_commits_exactly_once(db_path: Path) -> None:
    connection = connect(db_path)
    ensure_effect_journal_schema(connection)
    start = threading.Barrier(2)
    outcomes: list[str] = []

    def provision() -> None:
        local = connect(db_path)
        try:
            start.wait(timeout=5.0)
            persist_trusted_approval(
                local,
                principal=principal(),
                request=approval_request(),
                decision=approval_decision(),
                binding=binding(),
                sample_authority=trusted,
            )
            outcomes.append("committed")
        except EffectJournalConflict:
            outcomes.append("conflict")
        finally:
            local.close()

    threads = [threading.Thread(target=provision) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)

    assert sorted(outcomes) == ["committed", "conflict"]
    assert len(rows(connection, "effect_journal_approval")) == 1
    connection.close()


def test_concurrent_lease_rotation_advances_once(db_path: Path) -> None:
    connection = connect(db_path)
    ensure_effect_journal_schema(connection)
    provision_lease_fence(
        connection, principal=principal(), request=lease_request(), sample_authority=trusted
    )
    start = threading.Barrier(2)
    tokens: list[int] = []
    conflicts: list[bool] = []

    def rotate() -> None:
        local = connect(db_path)
        try:
            start.wait(timeout=5.0)
            rotated = provision_lease_fence(
                local,
                principal=principal(),
                request=lease_request(expected_fence=1),
                sample_authority=trusted,
            )
            tokens.append(rotated.fence)
        except EffectJournalConflict:
            conflicts.append(True)
        finally:
            local.close()

    threads = [threading.Thread(target=rotate) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)

    assert tokens == [2]
    assert conflicts == [True]
    assert rows(connection, "effect_journal_lease")[0]["fence"] == 2
    connection.close()
