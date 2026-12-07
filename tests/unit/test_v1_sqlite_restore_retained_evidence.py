"""Retained-evidence merge for a quarantined SQLite restore (dream_build.md §12.8 / §13.4).

Every test drives the real writer, real verified backup/restore and the real
quarantine marker on a temporary local database. The merge is exercised through
its public seam; no effect is dispatched and the quarantine marker is never
removed by these tests.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from yantra.core.events import RunCreatedEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.storage.base import SessionRecord
from yantra.storage.disk_reserve import (
    DEFAULT_RESERVE_FILENAME,
    DiskReservePolicy,
    SpaceSample,
)
from yantra.storage.effect_contract import (
    ApprovalConsumption,
    ApprovalState,
    AuthorizeAttemptRequest,
    DispatchClaim,
    EffectBinding,
    EffectState,
    EvidenceKind,
    LeaseFence,
    LogicalEffect,
    RedeemClaimReceipt,
    RedeemClaimRequest,
    proposal_digest,
)
from yantra.storage.effect_sql import (
    EffectJournalDenied,
    LeaseProvisioningRequest,
    RecoveryEffectScope,
    TrustedAuthority,
    redeem_effect_claim,
)
from yantra.storage.sqlite import (
    SQLiteQuarantinedError,
    SQLiteReserveConfig,
    SQLiteStorage,
)
from yantra.storage.sqlite_backup import backup_database, restore_database
from yantra.storage.sqlite_effects import SQLiteEffectJournal
from yantra.storage.sqlite_restore_quarantine import (
    RestoreQuarantineMarker,
    inspect_quarantine_path,
)
from yantra.storage.sqlite_restore_retained_evidence import (
    RestoreEvidenceConflict,
    RestoreEvidenceMergeReport,
    RestoreEvidenceRefused,
    RetainedEffectDisposition,
    RetainedEffectOutcome,
    RetainedEvidenceAttestation,
    RetainedRestoreEvidence,
    RetainedTombstone,
    RetainedTombstoneKind,
    canonical_retained_evidence_digest,
    merge_restored_effect_evidence,
    read_effect_disposition,
    require_restore_claim_admissible,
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
FOREIGN_OWNER = UUID("00000000-0000-4000-8000-0000000000d1")
FOREIGN_TENANT = UUID("00000000-0000-4000-8000-0000000000d2")
UNKNOWN_EFFECT = UUID("00000000-0000-4000-8000-0000000000e5")

POLICY = "v1"
ACCOUNT = "synthetic-account"
SCOPE_NAME = "mail.draft.create"
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64
DIGEST_D = "d" * 64
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
T_EXPIRES = datetime(2026, 1, 1, 12, 5, tzinfo=UTC)
T_LATER = datetime(2026, 1, 1, 12, 10, tzinfo=UTC)
T_NOW = datetime(2026, 1, 1, 13, 0, tzinfo=UTC)
T_FUTURE = datetime(2026, 1, 1, 14, 0, tzinfo=UTC)
T_EVIDENCE_EXPIRY = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)

MIB = 1024 * 1024
RESERVE = 1 * MIB
MARGIN = 1 * MIB
CHUNK = 64 * 1024
MAX_DEMAND = 4 * MIB
ORDINARY_DEMAND = 1 * MIB
CRITICAL_DEMAND = 1 * MIB

RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0001")
SCOPE = RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=RUN)


@dataclass(frozen=True, slots=True)
class _Restored:
    path: Path
    marker: RestoreQuarantineMarker
    claim: DispatchClaim
    claim_digest: str


# ---------------------------------------------------------------------------
# Fixture: build, snapshot and restore a store with one unresolved claim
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
            device=self.directory.stat().st_dev,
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
    """Host-owned trusted clock/policy/epoch source for the effect journal."""

    def sample(self) -> TrustedAuthority:
        return TrustedAuthority(now=T0, policy_version=POLICY, authority_epoch=3)


class FixedClock:
    """Host-owned clock for retained-evidence expiry."""

    def __init__(self, now: datetime = T_NOW) -> None:
        self.now = now

    def sample(self) -> datetime:
        return self.now


class LockProbeClock:
    """Clock that proves the writer lock is already held when it is sampled.

    A second connection attempts ``BEGIN IMMEDIATE`` with a zero timeout. While
    the merge holds its write transaction that attempt must fail with
    ``database is locked``; if it succeeds, the merge sampled trusted time before
    taking the lock and the test fails.
    """

    def __init__(self, path: Path, *, now: datetime = T_NOW) -> None:
        self.path = path
        self.now = now
        self.lock_held = False

    def sample(self) -> datetime:
        connection = sqlite3.connect(self.path, timeout=0, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            self.lock_held = True
        else:
            connection.execute("ROLLBACK")
        finally:
            connection.close()
        return self.now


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
        required_scopes=frozenset({SCOPE_NAME}),
        resource=RESOURCE,
        account=ACCOUNT,
        arguments_sha256=DIGEST_A,
    )


def _decision() -> ExactPolicyDecision:
    return ExactPolicyDecision(
        effect=PolicyEffect.ALLOW,
        reason=PolicyReason.ALLOWED,
        policy_version=POLICY,
        effective_scopes=frozenset({SCOPE_NAME}),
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


def _approval_request() -> ApprovalRequest:
    proposal = _proposal()
    return ApprovalRequest(
        request_id=APPROVAL,
        run_id=RUN,
        session_id=SESSION,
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


def _lease_request() -> LeaseProvisioningRequest:
    return LeaseProvisioningRequest(
        binding=_binding(),
        holder_id=HOLDER,
        expected_fence=0,
        expires_at=T_LATER,
    )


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


def _authorize_request(lease: LeaseFence) -> AuthorizeAttemptRequest:
    return AuthorizeAttemptRequest(
        principal_id=OWNER,
        effect=_effect(),
        proposal=_proposal(),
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


async def _build_unresolved_claim(storage: SQLiteStorage) -> DispatchClaim:
    await storage.create_session(SessionRecord(session_id=SESSION))
    await storage.append_event(
        RunCreatedEvent(session_id=SESSION, run_id=RUN, sequence=1, agent_id="test.agent")
    )
    journal: SQLiteEffectJournal = storage.effect_journal
    lease = await journal.provision_lease_fence(_lease_request())
    await journal.persist_trusted_approval(
        _approval_request(), _approval_decision(), binding=_binding()
    )
    authorized = await journal.authorize_effect_attempt(
        _authorize_request(lease), invocation_id=INVOCATION, claim_id=CLAIM_ID
    )
    return authorized.claim


async def _quarantined_restore(directory: Path) -> _Restored:
    source = directory / "source.db"
    probe = VolumeModelProbe(directory, pool=8 * MIB)
    storage = await SQLiteStorage.open(
        source,
        principal=_principal(),
        emergency_reserve=_reserve_config(directory, probe),
        effect_authority=FixedAuthority(),
    )
    try:
        claim = await _build_unresolved_claim(storage)
    finally:
        await storage.close()

    backup = directory / "backup.db"
    backup_database(source, backup)
    restored = directory / "restored.db"
    report = restore_database(backup, restored)
    marker = report.snapshot.quarantine
    assert marker is not None
    return _Restored(path=restored, marker=marker, claim=claim, claim_digest=claim.digest())


# ---------------------------------------------------------------------------
# Evidence, authority and independent inspection
# ---------------------------------------------------------------------------


def _outcome(
    claim_digest: str,
    *,
    disposition: RetainedEffectDisposition = RetainedEffectDisposition.UNKNOWN,
    kind: EvidenceKind = EvidenceKind.DISPATCH_UNCERTAIN,
    trusted: bool = False,
    effect_id: UUID = EFFECT,
    attempt_sequence: int = 1,
    invocation_id: UUID = INVOCATION,
    observed_at: datetime = T0,
    expires_at: datetime = T_EVIDENCE_EXPIRY,
) -> RetainedEffectOutcome:
    return RetainedEffectOutcome(
        effect_id=effect_id,
        attempt_sequence=attempt_sequence,
        invocation_id=invocation_id,
        claim_digest=claim_digest,
        disposition=disposition,
        evidence_kind=kind,
        evidence_digest=DIGEST_C,
        trusted_executor=trusted,
        observed_at=observed_at,
        expires_at=expires_at,
    )


def _tombstone(resource: str, *, revoked_at: datetime = T0) -> RetainedTombstone:
    return RetainedTombstone(
        kind=RetainedTombstoneKind.DELETION,
        resource_digest=resource,
        revoked_at=revoked_at,
        tombstone_digest=DIGEST_D,
    )


def _evidence(
    marker: RestoreQuarantineMarker,
    outcomes: tuple[RetainedEffectOutcome, ...],
    *,
    tombstones: tuple[RetainedTombstone, ...] = (),
    scope: RecoveryEffectScope = SCOPE,
    provenance: str | None = None,
    generated_at: datetime = T0,
) -> RetainedRestoreEvidence:
    return RetainedRestoreEvidence(
        provenance_sha256=marker.provenance_sha256 if provenance is None else provenance,
        scope=scope,
        outcomes=outcomes,
        tombstones=tombstones,
        generated_at=generated_at,
    )


class RetainedAuthority:
    """Host-owned retained-evidence source: attests one exact canonical bundle.

    It vouches only for the bundle it was constructed with, for the exact marker
    and scope it kept. Anything else — a forged outcome set, another marker, a
    foreign scope — is a negative verdict, as it would be for a real host that
    never retained those records.
    """

    def __init__(
        self,
        evidence: RetainedRestoreEvidence,
        marker: RestoreQuarantineMarker,
        *,
        trusted: bool = True,
    ) -> None:
        self._digest = canonical_retained_evidence_digest(evidence)
        self._marker = marker
        self._scope = evidence.scope
        self._trusted = trusted

    def attest(
        self,
        *,
        bundle_digest: str,
        marker: RestoreQuarantineMarker,
        scope: RecoveryEffectScope,
    ) -> RetainedEvidenceAttestation | None:
        if not self._trusted:
            return None
        if bundle_digest != self._digest or marker != self._marker or scope != self._scope:
            return None
        return RetainedEvidenceAttestation(
            bundle_digest=self._digest,
            marker_digest=marker.marker_digest,
            provenance_sha256=marker.provenance_sha256,
            owner_id=scope.owner_id,
            tenant_id=scope.tenant_id,
            run_id=scope.run_id,
        )


class DigestOnlyAuthority:
    """A verifier that returns a well-formed but unrelated digest as proof."""

    def attest(
        self,
        *,
        bundle_digest: str,
        marker: RestoreQuarantineMarker,
        scope: RecoveryEffectScope,
    ) -> RetainedEvidenceAttestation | None:
        del bundle_digest
        return RetainedEvidenceAttestation(
            bundle_digest=DIGEST_A,
            marker_digest=marker.marker_digest,
            provenance_sha256=marker.provenance_sha256,
            owner_id=scope.owner_id,
            tenant_id=scope.tenant_id,
            run_id=scope.run_id,
        )


def _merge(
    restore: _Restored,
    evidence: RetainedRestoreEvidence,
    *,
    authority: RetainedAuthority | DigestOnlyAuthority | None = None,
    clock: FixedClock | LockProbeClock | None = None,
) -> RestoreEvidenceMergeReport:
    return merge_restored_effect_evidence(
        restore.path,
        marker=restore.marker,
        principal=_principal(),
        evidence=evidence,
        clock=clock if clock is not None else FixedClock(),
        authority=(
            authority if authority is not None else RetainedAuthority(evidence, restore.marker)
        ),
    )


def _tables(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {str(row[0]) for row in rows}
    finally:
        connection.close()


def _scalar(path: Path, statement: str, parameters: tuple[object, ...] = ()) -> object:
    connection = sqlite3.connect(path)
    try:
        row = connection.execute(statement, parameters).fetchone()
        return None if row is None else row[0]
    finally:
        connection.close()


def _merge_tables(path: Path) -> set[str]:
    return {
        name
        for name in _tables(path)
        if name.startswith("yantra_restore_") and name != "yantra_restore_quarantine"
    }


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


def _redeem(path: Path, claim: DispatchClaim) -> RedeemClaimReceipt:
    connection = sqlite3.connect(path, timeout=2, isolation_level=None)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        return redeem_effect_claim(
            connection,
            principal=_principal(),
            request=_redeem_request(claim),
            sample_authority=FixedAuthority().sample,
        )
    finally:
        connection.close()


async def _assert_still_quarantined(path: Path, marker: RestoreQuarantineMarker) -> None:
    assert inspect_quarantine_path(str(path)) == marker
    with pytest.raises(SQLiteQuarantinedError):
        await SQLiteStorage.open(path, principal=_principal())


# ---------------------------------------------------------------------------
# Refusal keeps the restored store quarantined and writes nothing (§12.8)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_incomplete_retained_evidence_is_refused_and_writes_nothing(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path)

    with pytest.raises(RestoreEvidenceRefused):
        _merge(restore, _evidence(restore.marker, ()))

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_unclassifiable_possible_dispatch_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    # A "confirmed" claim that only carries a bare provider acknowledgment is
    # contradictory evidence; the snapshot cannot be released on it.
    contradictory = _outcome(
        restore.claim_digest,
        disposition=RetainedEffectDisposition.DISPATCH_CONFIRMED,
        kind=EvidenceKind.PROVIDER_ACKNOWLEDGED,
        trusted=False,
    )

    with pytest.raises(RestoreEvidenceRefused):
        _merge(restore, _evidence(restore.marker, (contradictory,)))

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_foreign_evidence_rolls_back_any_partial_merge(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    foreign = _outcome(restore.claim_digest, effect_id=UNKNOWN_EFFECT)

    with pytest.raises(RestoreEvidenceRefused):
        _merge(
            restore,
            _evidence(restore.marker, (foreign,), tombstones=(_tombstone(DIGEST_A),)),
        )

    # The valid tombstone in the same request is rolled back with everything.
    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_merge_requires_the_exact_durable_marker(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    wrong = RestoreQuarantineMarker(
        format_version=restore.marker.format_version,
        provenance_sha256=DIGEST_A,
        source_schema_version=restore.marker.source_schema_version,
        marker_digest=restore.marker.marker_digest,
    )

    with pytest.raises(RestoreEvidenceRefused):
        merge_restored_effect_evidence(
            restore.path,
            marker=wrong,
            principal=_principal(),
            evidence=_evidence(restore.marker, (_outcome(restore.claim_digest),)),
            clock=FixedClock(),
            authority=RetainedAuthority(
                _evidence(restore.marker, (_outcome(restore.claim_digest),)),
                wrong,
            ),
        )

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_merge_requires_the_authenticated_scope(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    foreign_scope = RecoveryEffectScope(
        owner_id=FOREIGN_OWNER, tenant_id=FOREIGN_TENANT, run_id=RUN
    )
    evidence = _evidence(
        restore.marker,
        (_outcome(restore.claim_digest),),
        scope=foreign_scope,
    )

    with pytest.raises(RestoreEvidenceRefused):
        _merge(restore, evidence)

    assert _merge_tables(restore.path) == set()


@pytest.mark.asyncio
async def test_expired_retained_evidence_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    expired = _outcome(restore.claim_digest, expires_at=T0)

    with pytest.raises(RestoreEvidenceRefused):
        _merge(restore, _evidence(restore.marker, (expired,)))

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_future_dated_evidence_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    # Observed after the host clock sampled inside the write transaction.
    future = _outcome(restore.claim_digest, observed_at=T_FUTURE)

    with pytest.raises(RestoreEvidenceRefused):
        _merge(restore, _evidence(restore.marker, (future,)))

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_evidence_generated_after_the_trusted_clock_is_refused(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path)

    with pytest.raises(RestoreEvidenceRefused):
        _merge(
            restore,
            _evidence(
                restore.marker,
                (_outcome(restore.claim_digest),),
                generated_at=T_FUTURE,
            ),
        )

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_absent_authority_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)

    with pytest.raises(RestoreEvidenceRefused):
        merge_restored_effect_evidence(
            restore.path,
            marker=restore.marker,
            principal=_principal(),
            evidence=_evidence(restore.marker, (_outcome(restore.claim_digest),)),
            clock=FixedClock(),
        )

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permissions")
async def test_merge_refuses_a_world_writable_parent(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    evidence = _evidence(restore.marker, (_outcome(restore.claim_digest),))
    parent = restore.path.parent
    original_mode = parent.stat().st_mode & 0o777
    parent.chmod(original_mode | 0o002)
    try:
        with pytest.raises(RestoreEvidenceRefused, match="group- or world-writable"):
            _merge(restore, evidence, authority=RetainedAuthority(evidence, restore.marker))
    finally:
        parent.chmod(original_mode)
    assert _merge_tables(restore.path) == set()


@pytest.mark.asyncio
async def test_negative_authority_verdict_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    evidence = _evidence(restore.marker, (_outcome(restore.claim_digest),))

    with pytest.raises(RestoreEvidenceRefused):
        _merge(
            restore,
            evidence,
            authority=RetainedAuthority(evidence, restore.marker, trusted=False),
        )

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_digest_shaped_attestation_is_not_proof(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)

    with pytest.raises(RestoreEvidenceRefused):
        _merge(
            restore,
            _evidence(restore.marker, (_outcome(restore.claim_digest),)),
            authority=DigestOnlyAuthority(),
        )

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_forged_confirmation_bundle_cannot_be_attested(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    genuine = _evidence(restore.marker, (_outcome(restore.claim_digest),))
    forged = _evidence(
        restore.marker,
        (
            _outcome(
                restore.claim_digest,
                disposition=RetainedEffectDisposition.DISPATCH_CONFIRMED,
                kind=EvidenceKind.PROVIDER_CONFIRMED,
                trusted=True,
            ),
        ),
    )
    assert canonical_retained_evidence_digest(genuine) != canonical_retained_evidence_digest(forged)

    # The host retained only the unresolved bundle; a caller cannot upgrade it
    # to a trusted confirmation by changing evidence fields.
    with pytest.raises(RestoreEvidenceRefused):
        _merge(
            restore,
            forged,
            authority=RetainedAuthority(genuine, restore.marker),
        )

    assert _merge_tables(restore.path) == set()
    assert (
        _scalar(
            restore.path,
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'"
            " AND name = 'yantra_restore_effect_disposition'",
        )
        == 0
    )
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_trusted_clock_is_sampled_after_the_writer_lock(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    clock = LockProbeClock(restore.path)

    report = _merge(
        restore,
        _evidence(restore.marker, (_outcome(restore.claim_digest),)),
        clock=clock,
    )

    assert clock.lock_held is True
    assert report.changed is True
    await _assert_still_quarantined(restore.path, restore.marker)


# ---------------------------------------------------------------------------
# Successful merge: conservative classification, invalidation, still quarantined
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_acknowledged_outcome_is_reconciling_never_confirmed(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    accepted = _outcome(
        restore.claim_digest,
        disposition=RetainedEffectDisposition.ACCEPTED,
        kind=EvidenceKind.PROVIDER_ACKNOWLEDGED,
        trusted=False,
    )

    report = _merge(
        restore,
        _evidence(restore.marker, (accepted,), tombstones=(_tombstone(DIGEST_A),)),
    )

    assert report.first_merge is True
    assert report.changed is True
    assert report.claim_count == 1
    assert report.tombstone_count == 1
    assert report.disposition_count == 1
    assert (
        _scalar(
            restore.path,
            "SELECT resolved FROM yantra_restore_claim_invalidation WHERE effect_id = ?",
            (str(EFFECT),),
        )
        == 0
    )
    assert (
        _scalar(
            restore.path,
            "SELECT disposition FROM yantra_restore_effect_disposition WHERE effect_id = ?",
            (str(EFFECT),),
        )
        == "reconciling"
    )
    assert (
        _scalar(
            restore.path,
            "SELECT COUNT(*) FROM yantra_restore_effect_disposition"
            " WHERE disposition = 'confirmed'",
        )
        == 0
    )

    connection = sqlite3.connect(restore.path)
    try:
        assert (
            read_effect_disposition(
                connection, principal=_principal(), scope=SCOPE, effect_id=EFFECT
            )
            == "reconciling"
        )
    finally:
        connection.close()

    # A merge is not a release: ordinary opens keep failing closed.
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_untrusted_rejection_is_not_a_final_failure(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    untrusted_rejection = _outcome(
        restore.claim_digest,
        disposition=RetainedEffectDisposition.FAILED,
        kind=EvidenceKind.PROVIDER_REJECTED,
        trusted=False,
    )

    with pytest.raises(RestoreEvidenceRefused):
        _merge(restore, _evidence(restore.marker, (untrusted_rejection,)))

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_trusted_provider_confirmation_is_recorded_without_releasing(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    confirmed = _outcome(
        restore.claim_digest,
        disposition=RetainedEffectDisposition.DISPATCH_CONFIRMED,
        kind=EvidenceKind.PROVIDER_CONFIRMED,
        trusted=True,
    )

    _merge(restore, _evidence(restore.marker, (confirmed,)))

    assert (
        _scalar(
            restore.path,
            "SELECT disposition FROM yantra_restore_effect_disposition WHERE effect_id = ?",
            (str(EFFECT),),
        )
        == "confirmed"
    )
    assert (
        _scalar(
            restore.path,
            "SELECT resolved FROM yantra_restore_claim_invalidation WHERE effect_id = ?",
            (str(EFFECT),),
        )
        == 1
    )
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_stale_claim_is_denied_after_restart(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    _merge(restore, _evidence(restore.marker, (_outcome(restore.claim_digest),)))

    # A fresh process reopens the file; the invalidation is durable.
    connection = sqlite3.connect(restore.path)
    try:
        with pytest.raises(RestoreEvidenceRefused):
            require_restore_claim_admissible(
                connection,
                principal=_principal(),
                scope=SCOPE,
                effect_id=EFFECT,
                attempt_sequence=1,
                claim_digest=restore.claim_digest,
            )
        with pytest.raises(RestoreEvidenceRefused):
            require_restore_claim_admissible(
                connection,
                principal=_principal(),
                scope=SCOPE,
                effect_id=EFFECT,
                attempt_sequence=1,
                claim_digest=DIGEST_A,
            )
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_invalidated_claim_fails_through_ordinary_redemption(tmp_path: Path) -> None:
    # Control: the same restored snapshot without a merge still redeems, so the
    # denial below is caused by the durable invalidation, not another guard.
    control_dir = tmp_path / "control"
    control_dir.mkdir()
    control = await _quarantined_restore(control_dir)
    redeemed = _redeem(control.path, control.claim)
    assert redeemed.attempt_state.value == "redeemed"

    merged_dir = tmp_path / "merged"
    merged_dir.mkdir()
    restore = await _quarantined_restore(merged_dir)
    _merge(restore, _evidence(restore.marker, (_outcome(restore.claim_digest),)))

    with pytest.raises(EffectJournalDenied):
        _redeem(restore.path, restore.claim)

    # The refusal rolled back: the attempt is still claimed, not redeemed.
    assert (
        _scalar(
            restore.path,
            "SELECT state FROM effect_journal_attempt WHERE effect_id = ? AND sequence = 1",
            (str(EFFECT),),
        )
        == "claimed"
    )
    assert (
        _scalar(
            restore.path,
            "SELECT COUNT(*) FROM effect_journal_outbound_intent WHERE effect_id = ?",
            (str(EFFECT),),
        )
        == 0
    )
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_idempotent_remerge_after_restart_writes_nothing_new(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    evidence = _evidence(
        restore.marker, (_outcome(restore.claim_digest),), tombstones=(_tombstone(DIGEST_A),)
    )
    first = _merge(restore, evidence)
    second = _merge(restore, evidence)

    assert first.first_merge is True and first.changed is True
    assert second.first_merge is False and second.changed is False
    assert second.evidence_digest == first.evidence_digest
    assert _scalar(restore.path, "SELECT COUNT(*) FROM yantra_restore_claim_invalidation") == 1
    assert _scalar(restore.path, "SELECT COUNT(*) FROM yantra_restore_tombstone") == 1
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_retained_evidence_is_monotone_and_cannot_be_withdrawn(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    outcome = _outcome(restore.claim_digest)
    first = _evidence(restore.marker, (outcome,), tombstones=(_tombstone(DIGEST_A),))
    _merge(restore, first)

    extended = _evidence(
        restore.marker,
        (outcome,),
        tombstones=(_tombstone(DIGEST_A), _tombstone(DIGEST_B)),
    )
    report = _merge(restore, extended)
    assert report.changed is True
    assert _scalar(restore.path, "SELECT COUNT(*) FROM yantra_restore_tombstone") == 2

    withdrawn = _evidence(restore.marker, (outcome,), tombstones=(_tombstone(DIGEST_A),))
    with pytest.raises(RestoreEvidenceConflict):
        _merge(restore, withdrawn)
    # The refused withdrawal left the durable merge untouched.
    assert _scalar(restore.path, "SELECT COUNT(*) FROM yantra_restore_tombstone") == 2
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_missing_evidence_cannot_make_the_restore_openable(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path)
    with pytest.raises(RestoreEvidenceRefused):
        _merge(restore, _evidence(restore.marker, ()))
    # No invalidation was recorded, so the claim guard cannot be bypassed; and
    # the store remains unopenable through the ordinary adapter.
    connection = sqlite3.connect(restore.path)
    try:
        require_restore_claim_admissible(
            connection,
            principal=_principal(),
            scope=SCOPE,
            effect_id=EFFECT,
            attempt_sequence=1,
            claim_digest=restore.claim_digest,
        )
    finally:
        connection.close()
    await _assert_still_quarantined(restore.path, restore.marker)
