"""Real-writer SQLite effect-journal integration (dream_build.md §12.5 / §13.4).

These tests exercise the reviewed effect-journal transactions through the real
single-writer SQLite adapter, not a bare connection:

* migration 3 is immutable, checksummed and preserved across a v2 upgrade with a
  verified pre-migration snapshot;
* the effect schema survives a close/reopen;
* typed, principal-bound A/B/C and pre-dispatch commits run on the real writer;
* a host-configured, measured emergency reserve is required to declare or admit
  new consequential work, while a previously authorized effect can still settle
  under emergency headroom;
* awaits and authority sampling never run inside a database transaction.

Every fixture is a temporary local database under ``tmp_path``. Disk pressure is
injected through the same-volume probe model used by the reserve tests; the
reserve file itself is allocated for real. No external effect is dispatched.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

import yantra.storage.sqlite as sqlite_module
from yantra.core.events import RunCreatedEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.storage import sqlite_backup
from yantra.storage.base import SessionRecord
from yantra.storage.disk_reserve import (
    DEFAULT_RESERVE_FILENAME,
    DiskReservePolicy,
    SpaceSample,
)
from yantra.storage.effect_contract import (
    ApprovalConsumption,
    ApprovalState,
    AttemptState,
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
    SettleAttemptRequest,
    SettlementReceipt,
)
from yantra.storage.effect_sql import (
    EffectJournalDenied,
    LeaseProvisioningRequest,
    PreDispatchFailureRequest,
    TrustedAuthority,
)
from yantra.storage.sqlite import (
    SQLiteDiskReserveError,
    SQLiteReserveConfig,
    SQLiteStorage,
)
from yantra.storage.sqlite_backup import verify_snapshot
from yantra.storage.sqlite_effects import EffectJournalUnavailableError, SQLiteEffectJournal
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
RUN = UUID("00000000-0000-4000-8000-0000000000a3")
TASK = UUID("00000000-0000-4000-8000-0000000000a4")
EFFECT = UUID("00000000-0000-4000-8000-0000000000a5")
INVOCATION = UUID("00000000-0000-4000-8000-0000000000a6")
CLAIM_ID = UUID("00000000-0000-4000-8000-0000000000a7")
HOLDER = UUID("00000000-0000-4000-8000-0000000000a8")
APPROVAL = UUID("00000000-0000-4000-8000-0000000000a9")
INSTANCE = UUID("00000000-0000-4000-8000-0000000000c1")
SESSION = UUID("00000000-0000-4000-8000-0000000000c2")
# A different authenticated scope, and a run identifier that was never committed.
FOREIGN_OWNER = UUID("00000000-0000-4000-8000-0000000000d1")
FOREIGN_TENANT = UUID("00000000-0000-4000-8000-0000000000d2")
FOREIGN_SESSION = UUID("00000000-0000-4000-8000-0000000000d3")
FOREIGN_RUN = UUID("00000000-0000-4000-8000-0000000000d4")
ABSENT_RUN = UUID("00000000-0000-4000-8000-0000000000d5")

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

# Frozen checksums of migrations 1-4. Hard-coding them proves an applied
# migration body is never silently rewritten, and that migrations 1-3 keep the
# exact checksum an existing database already recorded after v4 ships.
V1_CHECKSUM = "2debc76c585816f302de265ab2f999c33a5974e06284ee727f44a7f3556bb517"
V2_CHECKSUM = "a986b58317355966adedf475336c2dcb8b5fd5d15f1bec4e60b59217b4949422"
V3_CHECKSUM = "0b10e589a0d6e859a16d41acbe1a963ad3c602073764bf9d9d829c653de50647"
V4_CHECKSUM = "b10dde88dd8871fc213376127aac0c4a4ee77c9037076a14c0d8539b36a5e39a"
V5_CHECKSUM = "95b6c4c185f2f3101604aca39f43bf0a8af7a3f23a7b93444034c49794d7c88f"
V6_CHECKSUM = "beda2d2480e7bb8500c3113bdf81ab14166d7f453104c408042f18be6d97f8a4"

EFFECT_TABLES = {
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
}

MIB = 1024 * 1024
RESERVE = 1 * MIB
MARGIN = 1 * MIB
CHUNK = 64 * 1024
MAX_DEMAND = 4 * MIB
ORDINARY_DEMAND = 1 * MIB
CRITICAL_DEMAND = 1 * MIB
CRITICAL_REQUIRED = CRITICAL_DEMAND + MARGIN


# ---------------------------------------------------------------------------
# Fixtures and contract builders
# ---------------------------------------------------------------------------


def _policy() -> DiskReservePolicy:
    return DiskReservePolicy(
        reserve_bytes=RESERVE,
        safety_margin_bytes=MARGIN,
        write_chunk_bytes=CHUNK,
        max_demand_bytes=MAX_DEMAND,
    )


class VolumeModelProbe:
    """Simulate same-volume free space where a present reserve occupies bytes."""

    def __init__(self, directory: Path, *, pool: int) -> None:
        self.directory = directory
        self.pool = pool

    def __call__(self, path: str) -> SpaceSample:
        del path
        present = (self.directory / DEFAULT_RESERVE_FILENAME).exists()
        available = self.pool - (RESERVE if present else 0)
        return SpaceSample(
            available_bytes=max(0, available),
            device=int(os.stat(self.directory).st_dev),
        )


def _reserve_config(directory: Path, probe: VolumeModelProbe) -> SQLiteReserveConfig:
    return SQLiteReserveConfig(
        directory=directory,
        policy=_policy(),
        probe=probe,
        ordinary_demand_bytes=ORDINARY_DEMAND,
        critical_demand_bytes=CRITICAL_DEMAND,
    )


def _principal() -> Principal:
    return Principal(
        owner_id=OWNER,
        tenant_id=TENANT,
        instance_id=INSTANCE,
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


class FixedAuthority:
    """Host-owned trusted clock/policy/epoch source."""

    def __init__(self, *, now: datetime = T0, policy: str = POLICY, epoch: int = 3) -> None:
        self.now = now
        self.policy = policy
        self.epoch = epoch
        self.calls = 0
        self.threads: list[str] = []

    def sample(self) -> TrustedAuthority:
        self.calls += 1
        self.threads.append(threading.current_thread().name)
        return TrustedAuthority(
            now=self.now, policy_version=self.policy, authority_epoch=self.epoch
        )


@asynccontextmanager
async def _opened(
    path: Path,
    *,
    reserve: SQLiteReserveConfig | None = None,
    authority: FixedAuthority | None = None,
    seed: bool = True,
) -> AsyncGenerator[SQLiteStorage]:
    """Open the adapter and, unless seeded already, create the fixture run.

    Every journal command is now bound to a committed run of the authenticated
    owner and tenant, so the shared fixture commits one session and its first
    run through the public writer before any effect operation runs.
    """
    storage = await SQLiteStorage.open(
        path,
        principal=_principal(),
        emergency_reserve=reserve,
        effect_authority=authority,
    )
    try:
        if seed:
            await _seed_bound_run(storage)
        yield storage
    finally:
        await storage.close()


async def _seed_bound_run(storage: SQLiteStorage) -> None:
    """Create the fixture session and its run under the authenticated principal."""
    await storage.create_session(SessionRecord(session_id=SESSION))
    await storage.append_event(
        RunCreatedEvent(session_id=SESSION, run_id=RUN, sequence=1, agent_id="test.agent")
    )


def _binding(run_id: UUID = RUN) -> EffectBinding:
    return EffectBinding(
        owner_id=OWNER,
        tenant_id=TENANT,
        run_id=run_id,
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


def _decision() -> ExactPolicyDecision:
    return ExactPolicyDecision(
        effect=PolicyEffect.ALLOW,
        reason=PolicyReason.ALLOWED,
        policy_version=POLICY,
        effective_scopes=frozenset({SCOPE}),
        proposal_digest=proposal_digest(_proposal(), POLICY),
        conditions=frozenset(),
    )


def _preview() -> ApprovalPreview:
    proposal = _proposal()
    return ApprovalPreview(
        tool_name=proposal.tool_name,
        tool_version=proposal.tool_version,
        effect_class=proposal.effect_class,
        resource_kind=proposal.resource.kind,
        resource=proposal.resource.identifier,
        account=proposal.account,
        policy_version=POLICY,
        authority_epoch=3,
        required_scopes=proposal.required_scopes,
        arguments=(ApprovalPreviewArgument(name="body", value="synthetic preview"),),
        consequences="Creates or changes state outside this machine on the selected account.",
        execution_id=INVOCATION,
        arguments_sha256=DIGEST_A,
        proposal_digest=proposal_digest(proposal, POLICY),
        expires_at=T_EXPIRES,
    )


def _approval_request(*, run_id: UUID = RUN, session_id: UUID = SESSION) -> ApprovalRequest:
    proposal = _proposal()
    return ApprovalRequest(
        request_id=APPROVAL,
        run_id=run_id,
        session_id=session_id,
        invocation_id=INVOCATION,
        tool_name=proposal.tool_name,
        definition_identity=1,
        required_scopes=proposal.required_scopes,
        risk_level=ToolRiskLevel.LOW,
        policy_effect=PolicyEffect.APPROVAL_REQUIRED,
        policy_reason=PolicyReason.APPROVAL_REQUIRED,
        arguments_sha256=DIGEST_A,
        authorization_sha256=DIGEST_B,
        exact_binding=ExactDispatchBinding(
            principal_id=OWNER,
            policy_version=POLICY,
            authority_epoch=3,
            proposal=proposal,
            decision=_decision(),
        ),
        expires_at=T_EXPIRES,
        owner_id=OWNER,
        tenant_id=TENANT,
        instance_id=INSTANCE,
        preview=_preview(),
    )


def _approval_decision() -> ApprovalDecision:
    return ApprovalDecision(
        request_id=APPROVAL,
        status=ApprovalStatus.APPROVED,
        authorization_sha256=DIGEST_B,
        approver_principal_id=OWNER,
        approver_tenant_id=TENANT,
        approver_instance_id=INSTANCE,
        execution_id=INVOCATION,
        preview_sha256=approval_preview_digest(_preview()),
    )


def _lease_request(run_id: UUID = RUN) -> LeaseProvisioningRequest:
    return LeaseProvisioningRequest(
        binding=_binding(run_id),
        holder_id=HOLDER,
        expected_fence=0,
        expires_at=T_LATER,
    )


def _effect(run_id: UUID = RUN) -> LogicalEffect:
    proposal = _proposal()
    return LogicalEffect(
        effect_id=EFFECT,
        binding=_binding(run_id),
        effect_class=EffectClass.EXTERNAL_WRITE,
        target=RESOURCE,
        operation="mail.create_draft",
        proposal_digest=proposal_digest(proposal, POLICY),
        idempotency_reference=DIGEST_B,
        state=EffectState.PROPOSED,
        current_attempt_sequence=0,
    )


def _authorize_request(lease: LeaseFence, *, run_id: UUID = RUN) -> AuthorizeAttemptRequest:
    proposal = _proposal()
    return AuthorizeAttemptRequest(
        principal_id=OWNER,
        effect=_effect(run_id),
        proposal=proposal,
        decision=_decision(),
        approval=ApprovalConsumption(
            approval_id=APPROVAL,
            version=1,
            expires_at=T_EXPIRES,
            state=ApprovalState.GRANTED,
        ),
        lease_fence=lease,
        expected_version=0,
        authorized_at=T0,
        retry_authority=None,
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


def _settle_request(claim_digest: str) -> SettleAttemptRequest:
    return SettleAttemptRequest(
        binding=_binding(),
        effect_id=EFFECT,
        invocation_id=INVOCATION,
        attempt_sequence=1,
        claim_digest=claim_digest,
        expected_attempt_state=AttemptState.REDEEMED,
        receipt=SettlementReceipt(
            effect_id=EFFECT,
            invocation_id=INVOCATION,
            attempt_sequence=1,
            claim_digest=claim_digest,
            outcome=ReceiptOutcome.ACCEPTED,
            evidence=EffectEvidence(
                kind=EvidenceKind.PROVIDER_ACKNOWLEDGED,
                evidence_digest=DIGEST_C,
                observed_at=T0,
                provider_reference="provider-message-1",
                trusted_executor=False,
            ),
            uncertainty_reason=None,
            settled_at=T0,
        ),
        expected_version=2,
        continuation=BatchContinuation(
            run_id=RUN,
            response_digest=DIGEST_A,
            proposal_digests=(proposal_digest(_proposal(), POLICY), DIGEST_B, DIGEST_C),
            next_position=1,
            pending_approval_id=None,
        ),
    )


def _predispatch_request(claim_digest: str, lease: LeaseFence) -> PreDispatchFailureRequest:
    return PreDispatchFailureRequest(
        binding=_binding(),
        effect_id=EFFECT,
        invocation_id=INVOCATION,
        attempt_sequence=1,
        claim_digest=claim_digest,
        expected_version=1,
        lease_fence=lease,
        evidence=EffectEvidence(
            kind=EvidenceKind.PRE_DISPATCH_FAILED,
            evidence_digest=DIGEST_C,
            observed_at=T0,
            provider_reference=None,
            trusted_executor=True,
        ),
    )


# ---------------------------------------------------------------------------
# Database inspection helpers (independent read-only connections)
# ---------------------------------------------------------------------------


def _ledger(path: Path) -> list[tuple[int, str]]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT version, checksum FROM yantra_schema_migration ORDER BY version"
        ).fetchall()
        return [(int(version), str(checksum)) for version, checksum in rows]
    finally:
        connection.close()


def _tables(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {str(row[0]) for row in rows}
    finally:
        connection.close()


def _count(path: Path, table: str) -> int:
    connection = sqlite3.connect(path)
    try:
        row = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return int(row[0]) if row is not None else 0
    finally:
        connection.close()


def _write_v2_database(path: Path) -> None:
    """Create a valid v1+v2 ledger database using only the frozen statements."""
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN EXCLUSIVE")
        for statement in sqlite_module._SCHEMA_STATEMENTS:
            connection.execute(statement)
        for statement in sqlite_module._MIGRATION_2_STATEMENTS:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO yantra_schema_migration (version, checksum, applied_at) VALUES (?, ?, ?)",
            (1, V1_CHECKSUM, datetime.now(UTC).isoformat()),
        )
        connection.execute(
            "INSERT INTO yantra_schema_migration (version, checksum, applied_at) VALUES (?, ?, ?)",
            (2, V2_CHECKSUM, datetime.now(UTC).isoformat()),
        )
        connection.execute("COMMIT")
    finally:
        connection.close()


def _insert_foreign_run(path: Path) -> None:
    """Commit a run owned by a different principal into the closed fixture.

    The adapter cannot create a session for another owner, so this test-only
    scope is written once while storage is closed. No second connection is
    opened while the writer is running.
    """
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "INSERT INTO sessions (session_id, owner_id, tenant_id, created_at, payload_json)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                str(FOREIGN_SESSION),
                str(FOREIGN_OWNER),
                str(FOREIGN_TENANT),
                datetime.now(UTC).isoformat(),
                "{}",
            ),
        )
        connection.execute(
            "INSERT INTO runs (run_id, session_id) VALUES (?, ?)",
            (str(FOREIGN_RUN), str(FOREIGN_SESSION)),
        )
        connection.commit()
    finally:
        connection.close()


async def _provision(journal: SQLiteEffectJournal) -> LeaseFence:
    lease = await journal.provision_lease_fence(_lease_request())
    await journal.persist_trusted_approval(
        _approval_request(), _approval_decision(), binding=_binding()
    )
    return lease


# ---------------------------------------------------------------------------
# Migration 3: immutable, additive and verified before an upgrade
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fresh_database_applies_the_immutable_effect_migration(tmp_path: Path) -> None:
    path = tmp_path / "fresh.db"
    async with _opened(path) as storage:
        assert storage.guarantees.schema_version == 7
        assert storage.effect_journal.principal == storage.principal

    assert sqlite_module._SCHEMA_CHECKSUM == V1_CHECKSUM
    assert sqlite_module._MIGRATION_2_CHECKSUM == V2_CHECKSUM
    assert sqlite_module._MIGRATION_3_CHECKSUM == V3_CHECKSUM
    assert sqlite_module._MIGRATION_4_CHECKSUM == V4_CHECKSUM
    assert sqlite_module._MIGRATION_5_CHECKSUM == V5_CHECKSUM
    assert sqlite_module._MIGRATION_6_CHECKSUM == V6_CHECKSUM
    assert _ledger(path) == [
        (1, V1_CHECKSUM),
        (2, V2_CHECKSUM),
        (3, V3_CHECKSUM),
        (4, V4_CHECKSUM),
        (5, V5_CHECKSUM),
        (6, V6_CHECKSUM),
        (7, sqlite_module._MIGRATION_7_CHECKSUM),
    ]
    assert EFFECT_TABLES <= _tables(path)
    # The backup verifier owns its own frozen table map per migration version;
    # it must describe exactly the schema the ledger says was applied.
    assert sqlite_backup._TABLES_BY_VERSION[7] == frozenset(_tables(path))
    # The v3 table map still describes only the v3 schema, so an old database
    # that stops at migration 3 remains verifiable.
    assert EFFECT_TABLES <= sqlite_backup._TABLES_BY_VERSION[3]
    assert "artifact_metadata" not in sqlite_backup._TABLES_BY_VERSION[3]


@pytest.mark.asyncio
async def test_v2_database_is_snapshotted_before_the_effect_migration(tmp_path: Path) -> None:
    path = tmp_path / "v2.db"
    _write_v2_database(path)

    async with _opened(path) as storage:
        assert storage.guarantees.schema_version == 7

    snapshots = sorted(tmp_path.glob("*.pre-migration-v2-*.bak"))
    assert len(snapshots) == 1
    report = verify_snapshot(snapshots[0], expected_schema_version=2)
    assert report.schema_version == 2
    assert not (EFFECT_TABLES & _tables(snapshots[0]))
    assert _ledger(path) == [
        (1, V1_CHECKSUM),
        (2, V2_CHECKSUM),
        (3, V3_CHECKSUM),
        (4, V4_CHECKSUM),
        (5, V5_CHECKSUM),
        (6, V6_CHECKSUM),
        (7, sqlite_module._MIGRATION_7_CHECKSUM),
    ]
    assert EFFECT_TABLES <= _tables(path)


@pytest.mark.asyncio
async def test_effect_schema_survives_a_close_and_reopen(tmp_path: Path) -> None:
    path = tmp_path / "reopen.db"
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    authority = FixedAuthority()
    async with _opened(
        path, reserve=_reserve_config(tmp_path, probe), authority=authority
    ) as storage:
        await _provision(storage.effect_journal)
    assert _count(path, "effect_journal_lease") == 1

    async with _opened(
        path, reserve=_reserve_config(tmp_path, probe), authority=authority, seed=False
    ):
        assert _ledger(path)[-1] == (7, sqlite_module._MIGRATION_7_CHECKSUM)
        assert EFFECT_TABLES <= _tables(path)
        assert _count(path, "effect_journal_lease") == 1


@pytest.mark.asyncio
async def test_effect_commands_require_an_existing_run_in_the_authenticated_scope(
    tmp_path: Path,
) -> None:
    path = tmp_path / "scope.db"
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    authority = FixedAuthority()
    reserve = _reserve_config(tmp_path, probe)
    async with _opened(path, reserve=reserve, authority=authority):
        pass
    _insert_foreign_run(path)

    async with _opened(path, reserve=reserve, authority=authority, seed=False) as storage:
        journal = storage.effect_journal
        lease = LeaseFence(holder_id=HOLDER, fence=1, expires_at=T_LATER)
        cases = ((FOREIGN_RUN, FOREIGN_SESSION), (ABSENT_RUN, SESSION))
        for run_id, session_id in cases:
            with pytest.raises(EffectJournalDenied):
                await journal.provision_lease_fence(_lease_request(run_id=run_id))
            with pytest.raises(EffectJournalDenied):
                await journal.persist_trusted_approval(
                    _approval_request(run_id=run_id, session_id=session_id),
                    _approval_decision(),
                    binding=_binding(run_id=run_id),
                )
            with pytest.raises(EffectJournalDenied):
                await journal.authorize_effect_attempt(
                    _authorize_request(lease, run_id=run_id),
                    invocation_id=INVOCATION,
                    claim_id=CLAIM_ID,
                )
        # An owned run paired with another session is still refused by the
        # trusted approval path, which binds both identifiers.
        with pytest.raises(EffectJournalDenied):
            await journal.persist_trusted_approval(
                _approval_request(run_id=RUN, session_id=FOREIGN_SESSION),
                _approval_decision(),
                binding=_binding(),
            )
        # The denial happens before the journal transaction: no host authority
        # was sampled and no journal row exists.
        assert authority.calls == 0

    for table in sorted(EFFECT_TABLES):
        assert _count(path, table) == 0


# ---------------------------------------------------------------------------
# Reserve-gated declaration and typed effect operations
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_capability_and_new_work_require_a_proven_configured_reserve(
    tmp_path: Path,
) -> None:
    plain = tmp_path / "plain.db"
    async with _opened(plain, authority=FixedAuthority()) as storage:
        assert (await storage.capabilities()).durable_effect_journal is False
        with pytest.raises(SQLiteDiskReserveError) as raised:
            await storage.effect_journal.authorize_effect_attempt(
                _authorize_request(LeaseFence(holder_id=HOLDER, fence=1, expires_at=T_LATER)),
                invocation_id=INVOCATION,
                claim_id=CLAIM_ID,
            )
        assert raised.value.reason == "reserve_unconfigured"
        assert _count(plain, "effect_journal_effect") == 0

    # A proven reserve without a host authority still fails closed, and the
    # failure happens inside the transaction, leaving no journal rows.
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    guarded = tmp_path / "no-authority.db"
    async with _opened(guarded, reserve=_reserve_config(tmp_path, probe)) as storage:
        assert storage.emergency_reserve_diagnostics().verified
        assert not (await storage.capabilities()).durable_effect_journal
        with pytest.raises(EffectJournalUnavailableError):
            await storage.effect_journal.provision_lease_fence(_lease_request())
        assert _count(guarded, "effect_journal_lease") == 0


@pytest.mark.asyncio
async def test_typed_authorize_redeem_and_settle_run_on_the_real_writer(
    tmp_path: Path,
) -> None:
    path = tmp_path / "abc.db"
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    authority = FixedAuthority()
    async with _opened(
        path, reserve=_reserve_config(tmp_path, probe), authority=authority
    ) as storage:
        journal = storage.effect_journal
        lease = await _provision(journal)
        assert lease == LeaseFence(holder_id=HOLDER, fence=1, expires_at=T_LATER)

        authorized = await journal.authorize_effect_attempt(
            _authorize_request(lease), invocation_id=INVOCATION, claim_id=CLAIM_ID
        )
        assert authorized.effect_state is EffectState.AUTHORIZED
        assert authorized.attempt.state is AttemptState.CLAIMED
        assert authorized.committed_version == 1

        redeemed = await journal.redeem_effect_claim(_redeem_request(authorized.claim))
        assert redeemed.effect_state is EffectState.IN_PROGRESS
        assert redeemed.attempt_state is AttemptState.REDEEMED

        settled = await journal.settle_effect_attempt(_settle_request(authorized.claim.digest()))
        assert settled.attempt_state is AttemptState.RECEIPT_RECORDED
        assert settled.effect_state is EffectState.ACCEPTED
        assert settled.cursor == 1
        # A full-house flow needs normal headroom; the reserve is not released.
        assert storage.emergency_reserve_diagnostics().release_count == 0
        assert authority.calls == 5

    assert _count(path, "effect_journal_attempt") == 1
    assert _count(path, "effect_journal_settlement") == 1
    assert _count(path, "effect_journal_event") == 3
    assert _count(path, "effect_journal_batch_continuation") == 1


@pytest.mark.asyncio
async def test_settlement_survives_a_released_reserve_but_new_work_does_not(
    tmp_path: Path,
) -> None:
    path = tmp_path / "emergency.db"
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    authority = FixedAuthority()
    async with _opened(
        path, reserve=_reserve_config(tmp_path, probe), authority=authority
    ) as storage:
        journal = storage.effect_journal
        lease = await _provision(journal)
        authorized = await journal.authorize_effect_attempt(
            _authorize_request(lease), invocation_id=INVOCATION, claim_id=CLAIM_ID
        )
        await journal.redeem_effect_claim(_redeem_request(authorized.claim))
        assert (await storage.capabilities()).durable_effect_journal is True

        # Below ordinary headroom, above one measured critical settlement.
        probe.pool = CRITICAL_REQUIRED + RESERVE // 2
        settled = await journal.settle_effect_attempt(_settle_request(authorized.claim.digest()))
        assert settled.attempt_state is AttemptState.RECEIPT_RECORDED
        assert settled.effect_state is EffectState.ACCEPTED

        diagnostics = storage.emergency_reserve_diagnostics()
        assert diagnostics.state == "released"
        assert diagnostics.release_count == 1
        assert diagnostics.critical_releases == 1
        # The reserve is released and unproven, so no new consequence is
        # declared, while the existing effect settled truthfully.
        assert (await storage.capabilities()).durable_effect_journal is False
        with pytest.raises(SQLiteDiskReserveError):
            await journal.authorize_effect_attempt(
                _authorize_request(lease), invocation_id=INVOCATION, claim_id=CLAIM_ID
            )
    assert _count(path, "effect_journal_settlement") == 1


@pytest.mark.asyncio
async def test_pre_dispatch_proof_uses_the_reserved_lane_under_pressure(
    tmp_path: Path,
) -> None:
    path = tmp_path / "predispatch.db"
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    authority = FixedAuthority()
    async with _opened(
        path, reserve=_reserve_config(tmp_path, probe), authority=authority
    ) as storage:
        journal = storage.effect_journal
        lease = await _provision(journal)
        authorized = await journal.authorize_effect_attempt(
            _authorize_request(lease), invocation_id=INVOCATION, claim_id=CLAIM_ID
        )
        # Ordinary headroom is gone; a critical commit still fits after one
        # measured reserve release.
        probe.pool = CRITICAL_REQUIRED + RESERVE // 2
        proof = await journal.record_pre_dispatch_failure(
            _predispatch_request(authorized.claim.digest(), lease)
        )
        assert proof.attempt_state is AttemptState.PRE_DISPATCH_FAILED
        assert proof.effect_state is EffectState.AUTHORIZED
        assert storage.emergency_reserve_diagnostics().critical_releases == 1
    assert _count(path, "effect_journal_predispatch_evidence") == 1


# ---------------------------------------------------------------------------
# Transaction boundary: sampling and blocking work never hold the event loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_authority_is_sampled_on_the_writer_while_the_loop_stays_free(
    tmp_path: Path,
) -> None:
    entered = threading.Event()
    resume = threading.Event()

    class GatedAuthority(FixedAuthority):
        def sample(self) -> TrustedAuthority:
            self.calls += 1
            self.threads.append(threading.current_thread().name)
            entered.set()
            assert resume.wait(2.0)
            return TrustedAuthority(
                now=self.now, policy_version=self.policy, authority_epoch=self.epoch
            )

    authority = GatedAuthority()
    path = tmp_path / "authority.db"
    async with _opened(path, authority=authority) as storage:
        session = SessionRecord()
        await storage.create_session(session)
        provision = asyncio.create_task(
            storage.effect_journal.provision_lease_fence(_lease_request())
        )
        assert await asyncio.to_thread(entered.wait, 2.0)
        # The open write transaction holds the writer, not the loop: a bounded
        # reader still answers while the sampler is blocked on the writer.
        assert await storage.list_messages(session.session_id) == ()
        assert threading.current_thread() is threading.main_thread()
        resume.set()
        lease = await asyncio.wait_for(provision, 5.0)
        assert lease.fence == 1

    assert authority.threads == ["yantra-sqlite-writer"]
