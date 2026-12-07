"""Whole-snapshot host reconciliation for a quarantined SQLite restore (§12.8).

The unit under test is the host entry point that follows the per-run merge: it
derives the complete restore scope from the restored file, requires retained
evidence that answers that scope run for run, and merges everything in one
writer transaction. Every test drives the real storage adapter, the real
verified backup/restore and the real quarantine marker on temporary local
files. No effect is dispatched, no provider is contacted and the quarantine
marker is never removed here.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from yantra.core.events import RunCreatedEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, Lineage, SourceKind
from yantra.storage.artifact_bytes import ArtifactByteReceipt
from yantra.storage.artifact_metadata import (
    ArtifactMetadataNotFound,
    ArtifactRegistrationRequest,
    ArtifactTombstoneReason,
    ArtifactTombstoneRequest,
    ensure_artifact_metadata_schema,
    get_artifact_metadata,
    normalize_content_ref,
    register_artifact_metadata,
    tombstone_artifact_metadata,
)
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
    proposal_digest,
)
from yantra.storage.effect_sql import (
    LeaseProvisioningRequest,
    RecoveryEffectScope,
    TrustedAuthority,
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
from yantra.storage.sqlite_restore_release import (
    RestoreReleaseAttestation,
    RestoreReleaseAuthority,
    RestoreReleaseConflict,
    RestoreReleaseRefused,
    RestoreReleaseReport,
    RestoreReleaseState,
    inspect_restore_release_state,
    release_restored_database,
)
from yantra.storage.sqlite_restore_retained_evidence import (
    OutstandingRestoreEffect,
    RestoreArtifactDeletionAttestation,
    RestoreArtifactDeletionAuthority,
    RestoreEvidenceConflict,
    RestoreEvidenceRefused,
    RestoreReconciliationAttestation,
    RestoreReconciliationEvidence,
    RestoreReconciliationReport,
    RestoreRunReconciliationEvidence,
    RestoreSnapshotInventory,
    RetainedArtifactDeletion,
    RetainedEffectDisposition,
    RetainedEffectOutcome,
    RetainedPostBackupAttempt,
    RetainedPostBackupRun,
    RetainedRestoreEvidence,
    RetainedTombstone,
    RetainedTombstoneKind,
    canonical_restore_reconciliation_digest,
    inspect_restore_effect_inventory,
    merge_restored_effect_evidence,
    read_effect_disposition,
    reconcile_restored_effect_evidence,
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
INSTANCE = UUID("00000000-0000-4000-8000-0000000000c1")
FOREIGN_RUN = UUID("00000000-0000-4000-8000-0000000000f1")
ARTIFACT_A = UUID("00000000-0000-4000-8000-0000000000e1")
ARTIFACT_B = UUID("00000000-0000-4000-8000-0000000000e2")
ARTIFACT_C = UUID("00000000-0000-4000-8000-0000000000e3")
ARTIFACT_SAMPLE = b"yantra restored artifact metadata fixture"
ARTIFACT_DIGEST = hashlib.sha256(ARTIFACT_SAMPLE).hexdigest()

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
T_EVIDENCE_EXPIRY = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)
T_NOW = datetime(2026, 1, 1, 13, 0, tzinfo=UTC)

MIB = 1024 * 1024
RESERVE = 1 * MIB
MARGIN = 1 * MIB
CHUNK = 64 * 1024
MAX_DEMAND = 4 * MIB
ORDINARY_DEMAND = 1 * MIB
CRITICAL_DEMAND = 1 * MIB

RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0001")


@dataclass(frozen=True, slots=True)
class Ids:
    """Every identity one synthetic run/effect needs to stay unique."""

    run: UUID
    task: UUID
    effect: UUID
    invocation: UUID
    claim: UUID
    holder: UUID
    approval: UUID
    session: UUID


RUN_A = Ids(
    run=UUID("00000000-0000-4000-8000-0000000000a3"),
    task=UUID("00000000-0000-4000-8000-0000000000a4"),
    effect=UUID("00000000-0000-4000-8000-0000000000a5"),
    invocation=UUID("00000000-0000-4000-8000-0000000000a6"),
    claim=UUID("00000000-0000-4000-8000-0000000000a7"),
    holder=UUID("00000000-0000-4000-8000-0000000000a8"),
    approval=UUID("00000000-0000-4000-8000-0000000000a9"),
    session=UUID("00000000-0000-4000-8000-0000000000b1"),
)
RUN_B = Ids(
    run=UUID("00000000-0000-4000-8000-0000000000b2"),
    task=UUID("00000000-0000-4000-8000-0000000000b3"),
    effect=UUID("00000000-0000-4000-8000-0000000000b4"),
    invocation=UUID("00000000-0000-4000-8000-0000000000b5"),
    claim=UUID("00000000-0000-4000-8000-0000000000b6"),
    holder=UUID("00000000-0000-4000-8000-0000000000b7"),
    approval=UUID("00000000-0000-4000-8000-0000000000b8"),
    session=UUID("00000000-0000-4000-8000-0000000000b9"),
)
# A run the host created after the snapshot: it has no row in the restored file.
LATER = Ids(
    run=UUID("00000000-0000-4000-8000-0000000000d1"),
    task=UUID("00000000-0000-4000-8000-0000000000d2"),
    effect=UUID("00000000-0000-4000-8000-0000000000d3"),
    invocation=UUID("00000000-0000-4000-8000-0000000000d4"),
    claim=UUID("00000000-0000-4000-8000-0000000000d5"),
    holder=UUID("00000000-0000-4000-8000-0000000000d6"),
    approval=UUID("00000000-0000-4000-8000-0000000000d7"),
    session=UUID("00000000-0000-4000-8000-0000000000d8"),
)


@dataclass(frozen=True, slots=True)
class _Restored:
    path: Path
    marker: RestoreQuarantineMarker
    claims: dict[UUID, DispatchClaim]

    def scope(self, ids: Ids) -> RecoveryEffectScope:
        return RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=ids.run)


# ---------------------------------------------------------------------------
# Fixture: build, snapshot and restore a store with unresolved claims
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


def _binding(ids: Ids) -> EffectBinding:
    return EffectBinding(
        owner_id=OWNER,
        tenant_id=TENANT,
        run_id=ids.run,
        task_id=ids.task,
        account=ACCOUNT,
        policy_version=POLICY,
        authority_epoch=3,
    )


def _proposal(ids: Ids) -> GrantProposal:
    return GrantProposal(
        tool_name="mail.create_draft",
        tool_version=1,
        effect_class=EffectClass.EXTERNAL_WRITE,
        required_scopes=frozenset({SCOPE_NAME}),
        resource=RESOURCE,
        account=ACCOUNT,
        arguments_sha256=DIGEST_A,
    )


def _decision(ids: Ids) -> ExactPolicyDecision:
    return ExactPolicyDecision(
        effect=PolicyEffect.ALLOW,
        reason=PolicyReason.ALLOWED,
        policy_version=POLICY,
        effective_scopes=frozenset({SCOPE_NAME}),
        proposal_digest=proposal_digest(_proposal(ids), POLICY),
        conditions=frozenset(),
    )


def _preview(ids: Ids) -> ApprovalPreview:
    proposal = _proposal(ids)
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
        execution_id=ids.invocation,
        arguments_sha256=DIGEST_A,
        proposal_digest=proposal_digest(proposal, POLICY),
        expires_at=T_EXPIRES,
    )


def _approval_request(ids: Ids) -> ApprovalRequest:
    proposal = _proposal(ids)
    return ApprovalRequest(
        request_id=ids.approval,
        run_id=ids.run,
        session_id=ids.session,
        invocation_id=ids.invocation,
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
            decision=_decision(ids),
        ),
        expires_at=T_EXPIRES,
        owner_id=OWNER,
        tenant_id=TENANT,
        instance_id=INSTANCE,
        preview=_preview(ids),
    )


def _approval_decision(ids: Ids) -> ApprovalDecision:
    return ApprovalDecision(
        request_id=ids.approval,
        status=ApprovalStatus.APPROVED,
        authorization_sha256=DIGEST_B,
        approver_principal_id=OWNER,
        approver_tenant_id=TENANT,
        approver_instance_id=INSTANCE,
        execution_id=ids.invocation,
        preview_sha256=approval_preview_digest(_preview(ids)),
    )


def _lease_request(ids: Ids) -> LeaseProvisioningRequest:
    return LeaseProvisioningRequest(
        binding=_binding(ids),
        holder_id=ids.holder,
        expected_fence=0,
        expires_at=T_LATER,
    )


def _effect(ids: Ids) -> LogicalEffect:
    return LogicalEffect(
        effect_id=ids.effect,
        binding=_binding(ids),
        effect_class=EffectClass.EXTERNAL_WRITE,
        target=RESOURCE,
        operation="mail.create_draft",
        proposal_digest=proposal_digest(_proposal(ids), POLICY),
        idempotency_reference=DIGEST_B,
        state=EffectState.PROPOSED,
        current_attempt_sequence=0,
    )


def _authorize_request(ids: Ids, lease: LeaseFence) -> AuthorizeAttemptRequest:
    return AuthorizeAttemptRequest(
        principal_id=OWNER,
        effect=_effect(ids),
        proposal=_proposal(ids),
        decision=_decision(ids),
        approval=ApprovalConsumption(
            approval_id=ids.approval,
            version=1,
            expires_at=T_EXPIRES,
            state=ApprovalState.GRANTED,
        ),
        lease_fence=lease,
        expected_version=0,
        authorized_at=T0,
        retry_authority=None,
    )


async def _build_unresolved_claim(storage: SQLiteStorage, ids: Ids) -> DispatchClaim:
    await storage.create_session(SessionRecord(session_id=ids.session))
    await storage.append_event(
        RunCreatedEvent(session_id=ids.session, run_id=ids.run, sequence=1, agent_id="test.agent")
    )
    journal: SQLiteEffectJournal = storage.effect_journal
    lease = await journal.provision_lease_fence(_lease_request(ids))
    await journal.persist_trusted_approval(
        _approval_request(ids), _approval_decision(ids), binding=_binding(ids)
    )
    authorized = await journal.authorize_effect_attempt(
        _authorize_request(ids, lease), invocation_id=ids.invocation, claim_id=ids.claim
    )
    return authorized.claim


async def _quarantined_restore(directory: Path, runs: tuple[Ids, ...]) -> _Restored:
    source = directory / "source.db"
    probe = VolumeModelProbe(directory, pool=8 * MIB)
    storage = await SQLiteStorage.open(
        source,
        principal=_principal(),
        emergency_reserve=_reserve_config(directory, probe),
        effect_authority=FixedAuthority(),
    )
    claims: dict[UUID, DispatchClaim] = {}
    try:
        for ids in runs:
            claims[ids.run] = await _build_unresolved_claim(storage, ids)
    finally:
        await storage.close()

    backup = directory / "backup.db"
    backup_database(source, backup)
    restored = directory / "restored.db"
    report = restore_database(backup, restored)
    marker = report.snapshot.quarantine
    assert marker is not None
    return _Restored(path=restored, marker=marker, claims=claims)


# ---------------------------------------------------------------------------
# Retained evidence helpers
# ---------------------------------------------------------------------------


def _outcome(
    claim_digest: str,
    *,
    disposition: RetainedEffectDisposition = RetainedEffectDisposition.UNKNOWN,
    kind: EvidenceKind = EvidenceKind.DISPATCH_UNCERTAIN,
    trusted: bool = False,
    effect_id: UUID = RUN_A.effect,
    attempt_sequence: int = 1,
    invocation_id: UUID = RUN_A.invocation,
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
        observed_at=T0,
        expires_at=T_EVIDENCE_EXPIRY,
    )


def _post_backup(
    ids: Ids,
    claim_digest: str,
    *,
    attempt_sequence: int = 2,
    disposition: RetainedEffectDisposition = RetainedEffectDisposition.UNKNOWN,
    kind: EvidenceKind = EvidenceKind.DISPATCH_UNCERTAIN,
    trusted: bool = False,
    effect_id: UUID | None = None,
) -> RetainedPostBackupAttempt:
    return RetainedPostBackupAttempt(
        effect_id=ids.effect if effect_id is None else effect_id,
        attempt_sequence=attempt_sequence,
        invocation_id=ids.invocation,
        claim_digest=claim_digest,
        disposition=disposition,
        evidence_kind=kind,
        evidence_digest=DIGEST_C,
        trusted_executor=trusted,
        observed_at=T0,
        expires_at=T_EVIDENCE_EXPIRY,
    )


def _bundle(
    marker: RestoreQuarantineMarker,
    ids: Ids,
    outcomes: tuple[RetainedEffectOutcome, ...],
    *,
    tombstones: tuple[RetainedTombstone, ...] = (),
) -> RetainedRestoreEvidence:
    return RetainedRestoreEvidence(
        provenance_sha256=marker.provenance_sha256,
        scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=ids.run),
        outcomes=outcomes,
        tombstones=tombstones,
        generated_at=T0,
    )


def _evidence(
    inventory: RestoreSnapshotInventory,
    runs: tuple[RestoreRunReconciliationEvidence, ...],
    *,
    inventory_digest: str | None = None,
    post_backup_runs: tuple[RetainedPostBackupRun, ...] = (),
    artifact_deletions: tuple[RetainedArtifactDeletion, ...] = (),
) -> RestoreReconciliationEvidence:
    return RestoreReconciliationEvidence(
        inventory_digest=inventory.digest if inventory_digest is None else inventory_digest,
        runs=runs,
        generated_at=T0,
        post_backup_runs=post_backup_runs,
        artifact_deletions=artifact_deletions,
    )


class HostReconciliationAuthority:
    """Host-owned source that vouches for one exact whole-snapshot bundle."""

    def __init__(
        self,
        evidence: RestoreReconciliationEvidence,
        inventory: RestoreSnapshotInventory,
        *,
        trusted: bool = True,
    ) -> None:
        self._digest = canonical_restore_reconciliation_digest(evidence)
        self._inventory_digest = inventory.digest
        self._marker = inventory.marker
        self._run_ids = tuple(run.scope.run_id for run in inventory.runs) + tuple(
            sorted(
                (run.scope.run_id for run in evidence.post_backup_runs),
                key=str,
            )
        )
        self._trusted = trusted

    def attest(
        self, *, evidence_digest: str, inventory: RestoreSnapshotInventory
    ) -> RestoreReconciliationAttestation | None:
        if not self._trusted:
            return None
        if evidence_digest != self._digest or inventory.digest != self._inventory_digest:
            return None
        marker = inventory.marker
        return RestoreReconciliationAttestation(
            evidence_digest=self._digest,
            marker_digest=marker.marker_digest,
            provenance_sha256=marker.provenance_sha256,
            inventory_digest=inventory.digest,
            run_ids=self._run_ids,
        )


class _SnapshotOnlyAuthority(HostReconciliationAuthority):
    """Vouches for the bundle but echoes only the snapshot runs."""

    def attest(
        self, *, evidence_digest: str, inventory: RestoreSnapshotInventory
    ) -> RestoreReconciliationAttestation | None:
        base = super().attest(evidence_digest=evidence_digest, inventory=inventory)
        if base is None:
            return None
        return replace(base, run_ids=tuple(run.scope.run_id for run in inventory.runs))


class HostArtifactDeletionAuthority:
    """Host-owned source that vouches for the exact artifact deletion set."""

    def __init__(
        self,
        evidence: RestoreReconciliationEvidence,
        inventory: RestoreSnapshotInventory,
        *,
        trusted: bool = True,
        artifact_ids: tuple[UUID, ...] | None = None,
    ) -> None:
        self._bundle_digest = canonical_restore_reconciliation_digest(evidence)
        self._inventory_digest = inventory.digest
        self._marker = inventory.marker
        self._artifact_ids = (
            tuple(sorted((item.artifact_id for item in evidence.artifact_deletions), key=str))
            if artifact_ids is None
            else artifact_ids
        )
        self._trusted = trusted

    def attest(
        self,
        *,
        bundle_digest: str,
        marker: RestoreQuarantineMarker,
        inventory: RestoreSnapshotInventory,
        deletions: tuple[RetainedArtifactDeletion, ...],
    ) -> RestoreArtifactDeletionAttestation | None:
        del deletions
        if not self._trusted:
            return None
        if bundle_digest != self._bundle_digest or inventory.digest != self._inventory_digest:
            return None
        if marker != self._marker:
            return None
        return RestoreArtifactDeletionAttestation(
            bundle_digest=self._bundle_digest,
            marker_digest=marker.marker_digest,
            provenance_sha256=marker.provenance_sha256,
            inventory_digest=inventory.digest,
            artifact_ids=self._artifact_ids,
        )


def _reconcile(
    restore: _Restored,
    inventory: RestoreSnapshotInventory,
    evidence: RestoreReconciliationEvidence,
    *,
    authority: HostReconciliationAuthority | None = None,
    artifact_authority: RestoreArtifactDeletionAuthority | None = None,
) -> RestoreReconciliationReport:
    return reconcile_restored_effect_evidence(
        restore.path,
        marker=restore.marker,
        principal=_principal(),
        evidence=evidence,
        clock=FixedClock(),
        authority=(
            authority if authority is not None else HostReconciliationAuthority(evidence, inventory)
        ),
        artifact_authority=artifact_authority,
    )


def _merge_tables(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    finally:
        connection.close()
    return {
        str(row[0])
        for row in rows
        if str(row[0]).startswith("yantra_restore_") and str(row[0]) != "yantra_restore_quarantine"
    }


def _disposition(path: Path, ids: Ids) -> str | None:
    connection = sqlite3.connect(path)
    try:
        return read_effect_disposition(
            connection,
            principal=_principal(),
            scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=ids.run),
            effect_id=ids.effect,
        )
    finally:
        connection.close()


def _assert_replay_denied(path: Path, ids: Ids, claim_digest: str, sequence: int = 1) -> None:
    connection = sqlite3.connect(path)
    try:
        with pytest.raises(RestoreEvidenceRefused):
            require_restore_claim_admissible(
                connection,
                principal=_principal(),
                scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=ids.run),
                effect_id=ids.effect,
                attempt_sequence=sequence,
                claim_digest=claim_digest,
            )
    finally:
        connection.close()


async def _assert_still_quarantined(path: Path, marker: RestoreQuarantineMarker) -> None:
    assert inspect_quarantine_path(str(path)) == marker
    with pytest.raises(SQLiteQuarantinedError):
        await SQLiteStorage.open(path, principal=_principal())


def _artifact_lineage() -> Lineage:
    return Lineage(
        owner_id=OWNER,
        source_kind=SourceKind.LOCAL,
        source_ref="restore-artifact-source",
        source_version="v1",
        classification=Classification.USER_PRIVATE,
        provider_policy_version=1,
        purposes=("artifact.store",),
        destinations=("local",),
        content_digest=None,
        deletion_dependency_ids=(),
    )


def _register_restored_artifact(
    path: Path,
    artifact_id: UUID,
    *,
    digest: str = ARTIFACT_DIGEST,
) -> tuple[str, str, str]:
    """Commit real artifact metadata into the restored file before reconciliation."""
    connection = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    try:
        ensure_artifact_metadata_schema(connection)
        receipt = ArtifactByteReceipt(
            digest=digest,
            size_bytes=len(ARTIFACT_SAMPLE),
            content_ref=normalize_content_ref(digest),
            deduplicated=False,
            file_fsynced=True,
            directory_fsynced=True,
        )
        committed = register_artifact_metadata(
            connection,
            principal=_principal(),
            request=ArtifactRegistrationRequest(
                artifact_id=artifact_id,
                receipt=receipt,
                lineage=_artifact_lineage(),
                registered_at=T0,
            ),
        )
        return (committed.digest, committed.content_ref, committed.evidence_digest)
    finally:
        connection.close()


def _deletion(
    artifact: tuple[str, str, str],
    *,
    artifact_id: UUID = ARTIFACT_A,
    expected_version: int = 1,
    owner_id: UUID = OWNER,
    tenant_id: UUID = TENANT,
    reason: ArtifactTombstoneReason = ArtifactTombstoneReason.USER_DELETED,
    tombstoned_at: datetime = T_LATER,
    expires_at: datetime | None = T_EVIDENCE_EXPIRY,
) -> RetainedArtifactDeletion:
    digest, content_ref, evidence_digest = artifact
    return RetainedArtifactDeletion(
        owner_id=owner_id,
        tenant_id=tenant_id,
        artifact_id=artifact_id,
        expected_version=expected_version,
        digest=digest,
        content_ref=content_ref,
        evidence_digest=evidence_digest,
        reason=reason,
        tombstoned_at=tombstoned_at,
        expires_at=expires_at,
    )


def _artifact_row(path: Path, artifact_id: UUID) -> tuple[object, ...]:
    connection = sqlite3.connect(path)
    try:
        row = connection.execute(
            "SELECT state, version, digest, content_ref, evidence_digest,"
            " tombstoned_at, tombstone_reason FROM artifact_metadata"
            " WHERE owner_id = ? AND artifact_id = ?",
            (str(OWNER), str(artifact_id)),
        ).fetchone()
        assert row is not None
        return tuple(row)
    finally:
        connection.close()


def _artifact_deletion_ledger(path: Path) -> int:
    connection = sqlite3.connect(path)
    try:
        row = connection.execute("SELECT COUNT(*) FROM yantra_restore_artifact_deletion").fetchone()
        assert row is not None
        return int(str(row[0]))
    finally:
        connection.close()


def _resolved(claim_digest: str, ids: Ids) -> RetainedEffectOutcome:
    """A proven non-dispatch: the only disposition needing no provider review."""
    return _outcome(
        claim_digest,
        disposition=RetainedEffectDisposition.NO_EXTERNAL_REQUEST,
        kind=EvidenceKind.PRE_DISPATCH_FAILED,
        trusted=True,
        effect_id=ids.effect,
        invocation_id=ids.invocation,
    )


# ---------------------------------------------------------------------------
# Inventory is derived from the restored file, never from the caller
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inventory_lists_every_run_and_unresolved_attempt(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A, RUN_B))

    inventory = inspect_restore_effect_inventory(restore.path)

    assert inventory.marker == restore.marker
    assert [run.scope.run_id for run in inventory.runs] == [RUN_A.run, RUN_B.run]
    assert [run.effect_ids for run in inventory.runs] == [
        (RUN_A.effect,),
        (RUN_B.effect,),
    ]
    first = inventory.runs[0].unresolved
    assert len(first) == 1
    assert first[0].effect_id == RUN_A.effect
    assert first[0].attempt_sequence == 1
    assert first[0].invocation_id == RUN_A.invocation
    assert first[0].claim_digest == restore.claims[RUN_A.run].digest()
    assert len(inventory.digest) == 64
    # Read-only: inspection creates no reconciliation table.
    assert _merge_tables(restore.path) == set()


@pytest.mark.asyncio
async def test_inventory_refuses_a_database_that_is_not_quarantined(tmp_path: Path) -> None:
    source = tmp_path / "plain.db"
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    storage = await SQLiteStorage.open(
        source,
        principal=_principal(),
        emergency_reserve=_reserve_config(tmp_path, probe),
        effect_authority=FixedAuthority(),
    )
    await storage.close()

    with pytest.raises(RestoreEvidenceRefused):
        inspect_restore_effect_inventory(source)


# ---------------------------------------------------------------------------
# Complete evidence reconciles the whole snapshot in one transaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_whole_snapshot_evidence_reconciles_every_run_and_keeps_quarantine(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A, RUN_B))
    inventory = inspect_restore_effect_inventory(restore.path)
    evidence = _evidence(
        inventory,
        (
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker, RUN_A, (_resolved(restore.claims[RUN_A.run].digest(), RUN_A),)
                )
            ),
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker, RUN_B, (_resolved(restore.claims[RUN_B.run].digest(), RUN_B),)
                )
            ),
        ),
    )

    report = _reconcile(restore, inventory, evidence)

    assert report.run_count == 2
    assert report.outcome_count == 2
    assert report.claim_count == 2
    assert report.post_backup_count == 0
    assert report.outstanding == ()
    assert report.first_merge is True
    assert report.changed is True
    assert _disposition(restore.path, RUN_A) == "no_external_request"
    assert _disposition(restore.path, RUN_B) == "no_external_request"
    _assert_replay_denied(restore.path, RUN_A, restore.claims[RUN_A.run].digest())
    _assert_replay_denied(restore.path, RUN_B, restore.claims[RUN_B.run].digest())
    # Reconciliation is not release: the marker survives and opens still fail.
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_identical_evidence_is_idempotent(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    evidence = _evidence(
        inventory,
        (
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker, RUN_A, (_resolved(restore.claims[RUN_A.run].digest(), RUN_A),)
                )
            ),
        ),
    )

    first = _reconcile(restore, inventory, evidence)
    second = _reconcile(restore, inventory, evidence)

    assert first.changed is True and first.first_merge is True
    assert second.changed is False and second.first_merge is False
    assert second.claim_count == 1


# ---------------------------------------------------------------------------
# Missing, stale, foreign or contradictory input preserves quarantine
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_evidence_that_omits_one_run_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A, RUN_B))
    inventory = inspect_restore_effect_inventory(restore.path)
    partial = _evidence(
        inventory,
        (
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker, RUN_A, (_resolved(restore.claims[RUN_A.run].digest(), RUN_A),)
                )
            ),
        ),
    )

    with pytest.raises(RestoreEvidenceRefused, match="does not cover every run"):
        _reconcile(restore, inventory, partial)

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_evidence_for_an_unknown_run_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    foreign_scope = RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=FOREIGN_RUN)
    foreign = RetainedRestoreEvidence(
        provenance_sha256=restore.marker.provenance_sha256,
        scope=foreign_scope,
        outcomes=(),
        tombstones=(),
        generated_at=T0,
    )
    evidence = _evidence(
        inventory,
        (
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker, RUN_A, (_resolved(restore.claims[RUN_A.run].digest(), RUN_A),)
                )
            ),
            RestoreRunReconciliationEvidence(bundle=foreign),
        ),
    )

    with pytest.raises(RestoreEvidenceRefused, match="not in the restored snapshot"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()


@pytest.mark.asyncio
async def test_stale_inventory_digest_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    evidence = _evidence(
        inventory,
        (
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker, RUN_A, (_resolved(restore.claims[RUN_A.run].digest(), RUN_A),)
                )
            ),
        ),
        inventory_digest=DIGEST_A,
    )

    with pytest.raises(RestoreEvidenceRefused, match="current restore inventory"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_stale_claim_digest_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    stale = _outcome(
        DIGEST_D,
        disposition=RetainedEffectDisposition.NO_EXTERNAL_REQUEST,
        kind=EvidenceKind.PRE_DISPATCH_FAILED,
        trusted=True,
    )
    evidence = _evidence(
        inventory,
        (RestoreRunReconciliationEvidence(bundle=_bundle(restore.marker, RUN_A, (stale,))),),
    )

    with pytest.raises(RestoreEvidenceRefused, match="claim does not match the snapshot"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_unreadable_revocation_evidence_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    broken = RetainedTombstone(
        kind=RetainedTombstoneKind.REVOCATION,
        resource_digest="not-a-digest",
        revoked_at=T0,
        tombstone_digest=DIGEST_D,
    )
    evidence = _evidence(
        inventory,
        (
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker,
                    RUN_A,
                    (_resolved(restore.claims[RUN_A.run].digest(), RUN_A),),
                    tombstones=(broken,),
                )
            ),
        ),
    )

    with pytest.raises(RestoreEvidenceRefused, match="tombstone resource digest"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()


@pytest.mark.asyncio
async def test_merge_requires_a_host_authority(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    evidence = _evidence(
        inventory,
        (
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker, RUN_A, (_resolved(restore.claims[RUN_A.run].digest(), RUN_A),)
                )
            ),
        ),
    )

    with pytest.raises(RestoreEvidenceRefused, match="attestation authority"):
        reconcile_restored_effect_evidence(
            restore.path,
            marker=restore.marker,
            principal=_principal(),
            evidence=evidence,
            clock=FixedClock(),
            authority=None,
        )
    with pytest.raises(RestoreEvidenceRefused, match="did not attest"):
        _reconcile(
            restore,
            inventory,
            evidence,
            authority=HostReconciliationAuthority(evidence, inventory, trusted=False),
        )

    assert _merge_tables(restore.path) == set()


# ---------------------------------------------------------------------------
# Post-backup-only attempts: visible only in retained host records
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_backup_completed_effect_is_recorded_and_bars_replay(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    later_claim = DIGEST_C
    attempt = _post_backup(RUN_A, later_claim)
    evidence = _evidence(
        inventory,
        (
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker, RUN_A, (_resolved(restore.claims[RUN_A.run].digest(), RUN_A),)
                ),
                post_backup_attempts=(attempt,),
            ),
        ),
    )

    report = _reconcile(restore, inventory, evidence)

    assert report.post_backup_count == 1
    assert report.outstanding == (
        OutstandingRestoreEffect(
            scope=inventory.runs[0].scope, effect_id=RUN_A.effect, unresolved_attempts=1
        ),
    )
    assert _disposition(restore.path, RUN_A) == "reconciling"
    # The post-backup claim is durable and denied, so nothing can replay it.
    _assert_replay_denied(restore.path, RUN_A, later_claim, sequence=2)
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_post_backup_attempt_already_in_the_snapshot_is_refused(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    contradictory = _post_backup(RUN_A, DIGEST_C, attempt_sequence=1)
    evidence = _evidence(
        inventory,
        (
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker, RUN_A, (_resolved(restore.claims[RUN_A.run].digest(), RUN_A),)
                ),
                post_backup_attempts=(contradictory,),
            ),
        ),
    )

    with pytest.raises(RestoreEvidenceRefused, match="already recorded in the snapshot"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
@pytest.mark.parametrize("in_snapshot", [True, False])
async def test_post_backup_attempt_for_another_run_is_refused(
    tmp_path: Path, *, in_snapshot: bool
) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A, RUN_B))
    inventory = inspect_restore_effect_inventory(restore.path)
    effect_id = RUN_A.effect if in_snapshot else UUID(int=9_999)
    prior = () if in_snapshot else (_post_backup(RUN_A, DIGEST_C, effect_id=effect_id),)
    foreign = _post_backup(RUN_B, DIGEST_D, effect_id=effect_id)
    evidence = _evidence(
        inventory,
        (
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker, RUN_A, (_resolved(restore.claims[RUN_A.run].digest(), RUN_A),)
                ),
                post_backup_attempts=prior,
            ),
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker, RUN_B, (_resolved(restore.claims[RUN_B.run].digest(), RUN_B),)
                ),
                post_backup_attempts=(foreign,),
            ),
        ),
    )

    with pytest.raises(RestoreEvidenceRefused, match="belongs to another restored run"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()


def _snapshot_counts(path: Path) -> tuple[int, int, int]:
    """Row counts of the tables a merge must never write into."""
    connection = sqlite3.connect(path)
    try:
        return tuple(
            int(str(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]))
            for table in ("sessions", "runs", "effect_journal_effect")
        )  # type: ignore[return-value]
    finally:
        connection.close()


def _complete_run_a(restore: _Restored) -> RestoreRunReconciliationEvidence:
    return RestoreRunReconciliationEvidence(
        bundle=_bundle(
            restore.marker, RUN_A, (_resolved(restore.claims[RUN_A.run].digest(), RUN_A),)
        )
    )


# ---------------------------------------------------------------------------
# Runs created only after the backup: retained claims, never snapshot rows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_backup_run_claim_is_fenced_and_remains_outstanding(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    later_claim = DIGEST_D
    later_run = RetainedPostBackupRun(
        scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=LATER.run),
        attempts=(_post_backup(LATER, later_claim, attempt_sequence=1),),
    )
    evidence = _evidence(inventory, (_complete_run_a(restore),), post_backup_runs=(later_run,))
    before = _snapshot_counts(restore.path)

    report = _reconcile(restore, inventory, evidence)

    assert report.post_backup_run_count == 1
    assert report.post_backup_count == 1
    assert report.run_count == 1
    assert report.outstanding == (
        OutstandingRestoreEffect(
            scope=later_run.scope, effect_id=LATER.effect, unresolved_attempts=1
        ),
    )
    assert _disposition(restore.path, LATER) == "reconciling"
    # The exact later-only claim is durably denied, so it cannot be replayed.
    _assert_replay_denied(restore.path, LATER, later_claim)
    # No session, run or effect row was invented for the later-only run.
    assert _snapshot_counts(restore.path) == before
    await _assert_still_quarantined(restore.path, restore.marker)

    # Replaying the identical bundle is idempotent, not a second write.
    second = _reconcile(restore, inventory, evidence)
    assert second.changed is False
    assert second.first_merge is False
    assert second.post_backup_run_count == 1
    assert second.outstanding == report.outstanding


@pytest.mark.asyncio
async def test_post_backup_run_from_another_owner_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    foreign = RetainedPostBackupRun(
        scope=RecoveryEffectScope(
            owner_id=UUID("00000000-0000-4000-8000-0000000000e1"),
            tenant_id=TENANT,
            run_id=LATER.run,
        ),
        attempts=(_post_backup(LATER, DIGEST_D, attempt_sequence=1),),
    )
    evidence = _evidence(inventory, (_complete_run_a(restore),), post_backup_runs=(foreign,))

    with pytest.raises(RestoreEvidenceRefused, match="does not own"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_post_backup_run_reusing_a_snapshot_effect_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    later_run = RetainedPostBackupRun(
        scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=LATER.run),
        attempts=(_post_backup(LATER, DIGEST_D, attempt_sequence=1, effect_id=RUN_A.effect),),
    )
    evidence = _evidence(inventory, (_complete_run_a(restore),), post_backup_runs=(later_run,))

    with pytest.raises(RestoreEvidenceRefused, match="already known to the restored snapshot"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()


@pytest.mark.asyncio
async def test_post_backup_run_reusing_a_declared_post_backup_effect_is_refused(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    declared_effect = UUID("00000000-0000-4000-8000-0000000000e4")
    run_a_entry = RestoreRunReconciliationEvidence(
        bundle=_bundle(
            restore.marker, RUN_A, (_resolved(restore.claims[RUN_A.run].digest(), RUN_A),)
        ),
        post_backup_attempts=(_post_backup(RUN_A, DIGEST_C, effect_id=declared_effect),),
    )
    later_run = RetainedPostBackupRun(
        scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=LATER.run),
        attempts=(_post_backup(LATER, DIGEST_D, attempt_sequence=1, effect_id=declared_effect),),
    )
    evidence = _evidence(inventory, (run_a_entry,), post_backup_runs=(later_run,))

    with pytest.raises(RestoreEvidenceRefused, match="already known to the restored snapshot"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()


@pytest.mark.asyncio
async def test_duplicate_post_backup_run_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    later_run = RetainedPostBackupRun(
        scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=LATER.run),
        attempts=(_post_backup(LATER, DIGEST_D, attempt_sequence=1),),
    )
    evidence = _evidence(
        inventory,
        (_complete_run_a(restore),),
        post_backup_runs=(later_run, later_run),
    )

    with pytest.raises(RestoreEvidenceRefused, match="duplicate coverage"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()


@pytest.mark.asyncio
async def test_post_backup_run_reusing_one_claim_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    later_run = RetainedPostBackupRun(
        scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=LATER.run),
        attempts=(
            _post_backup(LATER, DIGEST_D, attempt_sequence=1),
            _post_backup(
                LATER,
                DIGEST_D,
                attempt_sequence=2,
                effect_id=UUID("00000000-0000-4000-8000-0000000000e2"),
            ),
        ),
    )
    evidence = _evidence(inventory, (_complete_run_a(restore),), post_backup_runs=(later_run,))

    with pytest.raises(RestoreEvidenceRefused, match="reuses one claim"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()


@pytest.mark.asyncio
async def test_snapshot_run_declared_as_post_backup_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    disguised = RetainedPostBackupRun(
        scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=RUN_A.run),
        attempts=(
            _post_backup(
                RUN_A,
                DIGEST_D,
                attempt_sequence=2,
                effect_id=UUID("00000000-0000-4000-8000-0000000000e3"),
            ),
        ),
    )
    evidence = _evidence(inventory, (_complete_run_a(restore),), post_backup_runs=(disguised,))

    with pytest.raises(RestoreEvidenceRefused, match="already present in the restored snapshot"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()


@pytest.mark.asyncio
async def test_post_backup_run_without_attempts_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    empty = RetainedPostBackupRun(
        scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=LATER.run),
        attempts=(),
    )
    evidence = _evidence(inventory, (_complete_run_a(restore),), post_backup_runs=(empty,))

    with pytest.raises(RestoreEvidenceRefused, match="no retained attempts"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()


@pytest.mark.asyncio
async def test_post_backup_run_requires_attestation_and_authority(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    later_run = RetainedPostBackupRun(
        scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=LATER.run),
        attempts=(_post_backup(LATER, DIGEST_D, attempt_sequence=1),),
    )
    evidence = _evidence(inventory, (_complete_run_a(restore),), post_backup_runs=(later_run,))

    with pytest.raises(RestoreEvidenceRefused, match="attestation authority"):
        reconcile_restored_effect_evidence(
            restore.path,
            marker=restore.marker,
            principal=_principal(),
            evidence=evidence,
            clock=FixedClock(),
            authority=None,
        )

    # An authority that vouches only for the snapshot runs cannot admit a
    # later-only run the host never echoed.
    snapshot_only = _SnapshotOnlyAuthority(evidence, inventory)
    with pytest.raises(RestoreEvidenceRefused, match="different bundle, marker or scope"):
        _reconcile(restore, inventory, evidence, authority=snapshot_only)

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_withdrawing_a_merged_post_backup_run_is_refused_atomically(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    later_run = RetainedPostBackupRun(
        scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=LATER.run),
        attempts=(_post_backup(LATER, DIGEST_D, attempt_sequence=1),),
    )
    full = _evidence(inventory, (_complete_run_a(restore),), post_backup_runs=(later_run,))
    first = _reconcile(restore, inventory, full)
    assert first.outstanding == (
        OutstandingRestoreEffect(
            scope=later_run.scope, effect_id=LATER.effect, unresolved_attempts=1
        ),
    )

    # The snapshot inventory cannot see the retained ledger, so this bundle is
    # otherwise valid and fully attested. It must still not withdraw the merged
    # later-only run, and the refusal must leave every durable row untouched.
    omitted = _evidence(inventory, (_complete_run_a(restore),))
    with pytest.raises(RestoreEvidenceConflict, match="cannot withdraw"):
        _reconcile(restore, inventory, omitted)

    assert _disposition(restore.path, LATER) == "reconciling"
    _assert_replay_denied(restore.path, LATER, DIGEST_D)
    assert inspect_quarantine_path(str(restore.path)) == restore.marker
    # The outstanding later-only effect is still reported, not silently empty.
    again = _reconcile(restore, inventory, full)
    assert again.outstanding == first.outstanding
    assert again.changed is False


@pytest.mark.asyncio
async def test_post_backup_run_allows_distinct_attempts_for_one_effect(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    later_run = RetainedPostBackupRun(
        scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=LATER.run),
        attempts=(
            _post_backup(LATER, DIGEST_D, attempt_sequence=1),
            _post_backup(
                LATER,
                DIGEST_C,
                attempt_sequence=2,
                disposition=RetainedEffectDisposition.NO_EXTERNAL_REQUEST,
                kind=EvidenceKind.PRE_DISPATCH_FAILED,
                trusted=True,
            ),
        ),
    )
    evidence = _evidence(inventory, (_complete_run_a(restore),), post_backup_runs=(later_run,))

    report = _reconcile(restore, inventory, evidence)

    assert report.post_backup_run_count == 1
    assert report.post_backup_count == 2
    # One attempt is still ambiguous, so the effect stays outstanding.
    assert report.outstanding == (
        OutstandingRestoreEffect(
            scope=later_run.scope, effect_id=LATER.effect, unresolved_attempts=1
        ),
    )
    assert _disposition(restore.path, LATER) == "reconciling"
    _assert_replay_denied(restore.path, LATER, DIGEST_D, sequence=1)
    _assert_replay_denied(restore.path, LATER, DIGEST_C, sequence=2)
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_same_effect_in_two_post_backup_runs_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    other_scope = RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=RUN_B.run)
    first_run = RetainedPostBackupRun(
        scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=LATER.run),
        attempts=(_post_backup(LATER, DIGEST_D, attempt_sequence=1),),
    )
    second_run = RetainedPostBackupRun(
        scope=other_scope,
        attempts=(_post_backup(RUN_B, DIGEST_C, attempt_sequence=2, effect_id=LATER.effect),),
    )
    evidence = _evidence(
        inventory, (_complete_run_a(restore),), post_backup_runs=(first_run, second_run)
    )

    with pytest.raises(RestoreEvidenceRefused, match="belongs to another post-backup run"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_duplicate_exact_post_backup_attempt_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    attempt = _post_backup(LATER, DIGEST_D, attempt_sequence=1)
    duplicated = RetainedPostBackupRun(
        scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=LATER.run),
        attempts=(attempt, attempt),
    )
    evidence = _evidence(inventory, (_complete_run_a(restore),), post_backup_runs=(duplicated,))

    with pytest.raises(RestoreEvidenceRefused, match="duplicate post-backup attempts"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()


@pytest.mark.asyncio
async def test_a_run_left_unresolved_blocks_a_whole_snapshot_report(tmp_path: Path) -> None:
    # The retired per-run seam still refuses an incomplete bundle, and the whole
    # snapshot entry point inherits that: one unknown attempt keeps the effect
    # reconciling even when the other run is fully proven.
    restore = await _quarantined_restore(tmp_path, (RUN_A, RUN_B))
    inventory = inspect_restore_effect_inventory(restore.path)
    evidence = _evidence(
        inventory,
        (
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker, RUN_A, (_outcome(restore.claims[RUN_A.run].digest()),)
                )
            ),
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker, RUN_B, (_resolved(restore.claims[RUN_B.run].digest(), RUN_B),)
                )
            ),
        ),
    )

    report = _reconcile(restore, inventory, evidence)

    assert report.outstanding == (
        OutstandingRestoreEffect(
            scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=RUN_A.run),
            effect_id=RUN_A.effect,
            unresolved_attempts=1,
        ),
    )
    with pytest.raises(RestoreEvidenceRefused):
        merge_restored_effect_evidence(
            restore.path,
            marker=restore.marker,
            principal=_principal(),
            evidence=_bundle(restore.marker, RUN_A, ()),
            clock=FixedClock(),
            authority=None,
        )


# ---------------------------------------------------------------------------
# Exact attested artifact deletions (bounded, atomic, metadata-only)
# ---------------------------------------------------------------------------


def _open_artifact_connection(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path, timeout=5.0, isolation_level=None)


@pytest.mark.asyncio
async def test_attested_artifact_deletion_revokes_exact_metadata_and_keeps_quarantine(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, ())
    artifact = _register_restored_artifact(restore.path, ARTIFACT_A)
    inventory = inspect_restore_effect_inventory(restore.path)
    deletion = _deletion(artifact)
    evidence = _evidence(inventory, (), artifact_deletions=(deletion,))

    report = _reconcile(
        restore,
        inventory,
        evidence,
        artifact_authority=HostArtifactDeletionAuthority(evidence, inventory),
    )

    assert report.run_count == 0
    assert report.artifact_deletion_count == 1
    assert report.changed is True
    stored = _artifact_row(restore.path, ARTIFACT_A)
    assert stored[0] == "tombstoned"
    assert int(str(stored[1])) == 2
    assert str(stored[2]) == artifact[0]
    assert str(stored[5]) == T_LATER.isoformat()
    assert str(stored[6]) == ArtifactTombstoneReason.USER_DELETED.value
    assert _artifact_deletion_ledger(restore.path) == 1
    connection = _open_artifact_connection(restore.path)
    try:
        with pytest.raises(ArtifactMetadataNotFound):
            get_artifact_metadata(connection, principal=_principal(), artifact_id=ARTIFACT_A)
    finally:
        connection.close()
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_deletion_of_one_content_alias_leaves_the_sibling_active(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, ())
    first = _register_restored_artifact(restore.path, ARTIFACT_A)
    second = _register_restored_artifact(restore.path, ARTIFACT_B)
    assert first[0] == second[0]  # same immutable content
    inventory = inspect_restore_effect_inventory(restore.path)
    evidence = _evidence(
        inventory, (), artifact_deletions=(_deletion(first, artifact_id=ARTIFACT_A),)
    )

    _reconcile(
        restore,
        inventory,
        evidence,
        artifact_authority=HostArtifactDeletionAuthority(evidence, inventory),
    )

    connection = _open_artifact_connection(restore.path)
    try:
        with pytest.raises(ArtifactMetadataNotFound):
            get_artifact_metadata(connection, principal=_principal(), artifact_id=ARTIFACT_A)
        sibling = get_artifact_metadata(connection, principal=_principal(), artifact_id=ARTIFACT_B)
        assert sibling.digest == second[0]
    finally:
        connection.close()
    assert int(str(_artifact_row(restore.path, ARTIFACT_B)[1])) == 1


@pytest.mark.asyncio
async def test_stale_artifact_deletion_rolls_back_the_effect_merge_too(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    artifact = _register_restored_artifact(restore.path, ARTIFACT_A)
    inventory = inspect_restore_effect_inventory(restore.path)
    evidence = _evidence(
        inventory,
        (_complete_run_a(restore),),
        artifact_deletions=(_deletion(artifact, expected_version=2),),
    )

    with pytest.raises(RestoreEvidenceRefused, match="version does not match"):
        _reconcile(
            restore,
            inventory,
            evidence,
            artifact_authority=HostArtifactDeletionAuthority(evidence, inventory),
        )

    assert _merge_tables(restore.path) == set()
    assert _artifact_row(restore.path, ARTIFACT_A)[0] == "active"
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_foreign_artifact_deletion_is_refused_without_writes(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, ())
    artifact = _register_restored_artifact(restore.path, ARTIFACT_A)
    inventory = inspect_restore_effect_inventory(restore.path)
    evidence = _evidence(
        inventory,
        (),
        artifact_deletions=(
            _deletion(artifact, owner_id=UUID("00000000-0000-4000-8000-0000000000f9")),
        ),
    )

    with pytest.raises(RestoreEvidenceRefused, match="outside the authenticated"):
        _reconcile(
            restore,
            inventory,
            evidence,
            artifact_authority=HostArtifactDeletionAuthority(evidence, inventory),
        )

    assert _merge_tables(restore.path) == set()
    assert _artifact_row(restore.path, ARTIFACT_A)[0] == "active"


@pytest.mark.asyncio
async def test_artifact_deletion_requires_its_own_attestation(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, ())
    artifact = _register_restored_artifact(restore.path, ARTIFACT_A)
    inventory = inspect_restore_effect_inventory(restore.path)
    evidence = _evidence(inventory, (), artifact_deletions=(_deletion(artifact),))

    with pytest.raises(RestoreEvidenceRefused, match="artifact deletions require"):
        _reconcile(restore, inventory, evidence)

    assert _merge_tables(restore.path) == set()
    assert _artifact_row(restore.path, ARTIFACT_A)[0] == "active"


@pytest.mark.asyncio
async def test_artifact_attestation_for_another_artifact_set_is_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, ())
    artifact = _register_restored_artifact(restore.path, ARTIFACT_A)
    inventory = inspect_restore_effect_inventory(restore.path)
    evidence = _evidence(inventory, (), artifact_deletions=(_deletion(artifact),))
    wrong = HostArtifactDeletionAuthority(evidence, inventory, artifact_ids=(ARTIFACT_B,))

    with pytest.raises(RestoreEvidenceRefused, match="different bundle, marker or artifact set"):
        _reconcile(restore, inventory, evidence, artifact_authority=wrong)

    assert _merge_tables(restore.path) == set()
    assert _artifact_row(restore.path, ARTIFACT_A)[0] == "active"


@pytest.mark.asyncio
async def test_missing_artifact_and_duplicate_deletion_are_refused(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, ())
    artifact = _register_restored_artifact(restore.path, ARTIFACT_A)
    inventory = inspect_restore_effect_inventory(restore.path)
    missing = _deletion(artifact, artifact_id=ARTIFACT_C)
    missing_evidence = _evidence(inventory, (), artifact_deletions=(missing,))

    with pytest.raises(RestoreEvidenceRefused, match="not in the restored snapshot"):
        _reconcile(
            restore,
            inventory,
            missing_evidence,
            artifact_authority=HostArtifactDeletionAuthority(missing_evidence, inventory),
        )

    duplicate = _deletion(artifact)
    duplicate_evidence = _evidence(inventory, (), artifact_deletions=(duplicate, duplicate))
    with pytest.raises(RestoreEvidenceRefused, match="duplicate deletions"):
        _reconcile(
            restore,
            inventory,
            duplicate_evidence,
            artifact_authority=HostArtifactDeletionAuthority(duplicate_evidence, inventory),
        )

    assert _merge_tables(restore.path) == set()
    assert _artifact_row(restore.path, ARTIFACT_A)[0] == "active"


@pytest.mark.asyncio
async def test_identical_artifact_deletion_is_idempotent_and_cannot_be_withdrawn(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, ())
    artifact = _register_restored_artifact(restore.path, ARTIFACT_A)
    inventory = inspect_restore_effect_inventory(restore.path)
    evidence = _evidence(inventory, (), artifact_deletions=(_deletion(artifact),))

    first = _reconcile(
        restore,
        inventory,
        evidence,
        artifact_authority=HostArtifactDeletionAuthority(evidence, inventory),
    )
    second = _reconcile(
        restore,
        inventory,
        evidence,
        artifact_authority=HostArtifactDeletionAuthority(evidence, inventory),
    )
    assert first.changed is True and first.artifact_deletion_count == 1
    assert second.changed is False and second.artifact_deletion_count == 1
    assert _artifact_deletion_ledger(restore.path) == 1

    withdrawal = _evidence(inventory, ())
    with pytest.raises(RestoreEvidenceConflict, match="cannot withdraw a previously applied"):
        _reconcile(restore, inventory, withdrawal)

    assert _artifact_row(restore.path, ARTIFACT_A)[0] == "tombstoned"
    assert _artifact_deletion_ledger(restore.path) == 1
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_artifact_already_tombstoned_without_a_restore_record_is_refused(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, ())
    artifact = _register_restored_artifact(restore.path, ARTIFACT_A)
    connection = _open_artifact_connection(restore.path)
    try:
        tombstone_artifact_metadata(
            connection,
            principal=_principal(),
            request=ArtifactTombstoneRequest(
                artifact_id=ARTIFACT_A,
                expected_version=1,
                reason=ArtifactTombstoneReason.USER_DELETED,
                tombstoned_at=T_LATER,
            ),
        )
    finally:
        connection.close()
    inventory = inspect_restore_effect_inventory(restore.path)
    evidence = _evidence(inventory, (), artifact_deletions=(_deletion(artifact),))

    with pytest.raises(RestoreEvidenceRefused, match="already tombstoned"):
        _reconcile(
            restore,
            inventory,
            evidence,
            artifact_authority=HostArtifactDeletionAuthority(evidence, inventory),
        )

    assert _merge_tables(restore.path) == set()
    assert _artifact_row(restore.path, ARTIFACT_A)[0] == "tombstoned"


# ---------------------------------------------------------------------------
# Explicit host-authorized release (retires quarantine only on exact evidence)
# ---------------------------------------------------------------------------


class HostReleaseAuthority:
    """Host-owned source that authorizes one exact durable release state."""

    def __init__(
        self,
        state: RestoreReleaseState,
        *,
        trusted: bool = True,
        valid_until: datetime = T_EVIDENCE_EXPIRY,
        state_digest: str | None = None,
        marker_digest: str | None = None,
        inventory_digest: str | None = None,
        provenance_sha256: str | None = None,
        run_ids: tuple[UUID, ...] | None = None,
        artifact_ids: tuple[UUID, ...] | None = None,
        enforced_tombstone_digests: tuple[str, ...] | None = None,
    ) -> None:
        self._state_digest = state.digest if state_digest is None else state_digest
        self._marker_digest = state.marker.marker_digest if marker_digest is None else marker_digest
        self._inventory_digest = (
            state.inventory.digest if inventory_digest is None else inventory_digest
        )
        self._provenance = (
            state.marker.provenance_sha256 if provenance_sha256 is None else provenance_sha256
        )
        self._run_ids = state.run_ids if run_ids is None else run_ids
        self._artifact_ids = state.artifact_ids if artifact_ids is None else artifact_ids
        self._enforced = (
            state.tombstone_digests
            if enforced_tombstone_digests is None
            else enforced_tombstone_digests
        )
        self._valid_until = valid_until
        self._trusted = trusted

    def attest(self, *, state: RestoreReleaseState) -> RestoreReleaseAttestation | None:
        del state
        if not self._trusted:
            return None
        return RestoreReleaseAttestation(
            marker_digest=self._marker_digest,
            provenance_sha256=self._provenance,
            inventory_digest=self._inventory_digest,
            state_digest=self._state_digest,
            run_ids=self._run_ids,
            artifact_ids=self._artifact_ids,
            enforced_tombstone_digests=self._enforced,
            valid_until=self._valid_until,
        )


class _ExplodingReleaseAuthority:
    def attest(self, *, state: RestoreReleaseState) -> RestoreReleaseAttestation | None:
        del state
        raise RuntimeError("host authority failed")


def _release(
    restore: _Restored,
    state: RestoreReleaseState,
    *,
    authority: RestoreReleaseAuthority | None = None,
    clock: FixedClock | None = None,
) -> RestoreReleaseReport:
    return release_restored_database(
        restore.path,
        marker=restore.marker,
        principal=_principal(),
        state_digest=state.digest,
        clock=clock if clock is not None else FixedClock(),
        authority=HostReleaseAuthority(state) if authority is None else authority,
    )


def _reconcile_resolved(restore: _Restored, ids: tuple[Ids, ...]) -> RestoreReleaseState:
    inventory = inspect_restore_effect_inventory(restore.path)
    evidence = _evidence(
        inventory,
        tuple(
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker,
                    item,
                    (_resolved(restore.claims[item.run].digest(), item),),
                )
            )
            for item in ids
        ),
    )
    report = _reconcile(restore, inventory, evidence)
    assert report.outstanding == ()
    return inspect_restore_release_state(restore.path)


def _release_rows(path: Path) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(path)
    try:
        present = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'yantra_restore_release'"
        ).fetchone()
        if present is None:
            return []
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT owner_id, tenant_id, state_digest, run_count, released_at"
                " FROM yantra_restore_release"
            ).fetchall()
        ]
    finally:
        connection.close()


def _execute(path: Path, statement: str, parameters: tuple[object, ...] = ()) -> None:
    connection = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    try:
        connection.execute(statement, parameters)
    finally:
        connection.close()


def _tombstone_token(kind: RetainedTombstoneKind, resource: str, digest: str) -> str:
    return f"{kind.value}:{resource}:{digest}"


@pytest.mark.asyncio
async def test_authorized_release_retires_quarantine_only_after_durable_commit(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A, RUN_B))
    future_expiry = datetime(2026, 1, 1, 13, 5, tzinfo=UTC)
    _execute(
        restore.path,
        "UPDATE effect_journal_lease SET expires_at = ?",
        (future_expiry.isoformat(),),
    )
    state = _reconcile_resolved(restore, (RUN_A, RUN_B))

    assert state.pending_effect_ids == ()
    assert state.run_ids == (RUN_A.run, RUN_B.run)
    await _assert_still_quarantined(restore.path, restore.marker)

    report = _release(restore, state)

    assert report.marker_digest == restore.marker.marker_digest
    assert report.run_count == 2
    assert inspect_quarantine_path(str(restore.path)) is None
    rows = _release_rows(restore.path)
    assert len(rows) == 1
    assert str(rows[0][2]) == state.digest
    assert int(str(rows[0][3])) == 2
    connection = sqlite3.connect(restore.path)
    try:
        leases = connection.execute(
            "SELECT fence, expires_at FROM effect_journal_lease ORDER BY run_id"
        ).fetchall()
    finally:
        connection.close()
    assert leases == [(1, T_NOW.isoformat()), (1, T_NOW.isoformat())]

    # A normal open now succeeds, and the durable claim invalidations still deny
    # every redeemed or older restored claim across restart.
    storage = await SQLiteStorage.open(restore.path, principal=_principal())
    await storage.close()
    storage = await SQLiteStorage.open(restore.path, principal=_principal())
    await storage.close()
    _assert_replay_denied(restore.path, RUN_A, restore.claims[RUN_A.run].digest())
    _assert_replay_denied(restore.path, RUN_B, restore.claims[RUN_B.run].digest())

    # A second release has no marker to retire and is refused.
    with pytest.raises(RestoreReleaseRefused):
        _release(restore, state)
    assert _release_rows(restore.path) == rows


@pytest.mark.asyncio
async def test_release_refuses_an_absent_or_failed_authority(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    state = _reconcile_resolved(restore, (RUN_A,))

    with pytest.raises(RestoreReleaseRefused, match="host-owned release authority"):
        release_restored_database(
            restore.path,
            marker=restore.marker,
            principal=_principal(),
            state_digest=state.digest,
            clock=FixedClock(),
            authority=None,
        )
    with pytest.raises(RestoreReleaseRefused, match="could not attest"):
        _release(restore, state, authority=_ExplodingReleaseAuthority())

    await _assert_still_quarantined(restore.path, restore.marker)
    assert _release_rows(restore.path) == []


@pytest.mark.asyncio
async def test_release_refuses_an_expired_or_mismatched_attestation(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    state = _reconcile_resolved(restore, (RUN_A,))

    for authority in (
        HostReleaseAuthority(state, trusted=False),
        HostReleaseAuthority(state, valid_until=T_NOW),
        HostReleaseAuthority(state, state_digest="0" * 64),
        HostReleaseAuthority(state, marker_digest="0" * 64),
        HostReleaseAuthority(state, inventory_digest="0" * 64),
        HostReleaseAuthority(state, provenance_sha256="0" * 64),
        HostReleaseAuthority(state, run_ids=()),
        HostReleaseAuthority(state, enforced_tombstone_digests=("x",)),
    ):
        with pytest.raises(RestoreReleaseRefused):
            _release(restore, state, authority=authority)
        await _assert_still_quarantined(restore.path, restore.marker)

    assert _release_rows(restore.path) == []


@pytest.mark.asyncio
async def test_release_refuses_an_effect_still_awaiting_reconciliation(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    evidence = _evidence(
        inventory,
        (
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker,
                    RUN_A,
                    (_outcome(restore.claims[RUN_A.run].digest()),),
                )
            ),
        ),
    )
    report = _reconcile(restore, inventory, evidence)
    assert report.outstanding != ()
    state = inspect_restore_release_state(restore.path)
    assert state.pending_effect_ids == (RUN_A.effect,)

    with pytest.raises(RestoreReleaseRefused, match="awaits reconciliation"):
        _release(restore, state)

    await _assert_still_quarantined(restore.path, restore.marker)
    assert _release_rows(restore.path) == []


@pytest.mark.asyncio
async def test_release_refuses_a_generic_revocation_without_proof_of_enforcement(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    tombstone = RetainedTombstone(
        kind=RetainedTombstoneKind.REVOCATION,
        resource_digest=DIGEST_D,
        revoked_at=T0,
        tombstone_digest=DIGEST_C,
    )
    evidence = _evidence(
        inventory,
        (
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker,
                    RUN_A,
                    (_resolved(restore.claims[RUN_A.run].digest(), RUN_A),),
                    tombstones=(tombstone,),
                )
            ),
        ),
    )
    _reconcile(restore, inventory, evidence)
    state = inspect_restore_release_state(restore.path)
    token = _tombstone_token(tombstone.kind, tombstone.resource_digest, tombstone.tombstone_digest)
    assert state.tombstone_digests == (token,)

    with pytest.raises(RestoreReleaseRefused, match="revocation"):
        _release(
            restore,
            state,
            authority=HostReleaseAuthority(state, enforced_tombstone_digests=()),
        )
    await _assert_still_quarantined(restore.path, restore.marker)

    # The same host can release once it proves the exact revocation is enforced.
    report = _release(
        restore,
        state,
        authority=HostReleaseAuthority(state, enforced_tombstone_digests=(token,)),
    )
    assert report.enforced_tombstone_count == 1
    assert inspect_quarantine_path(str(restore.path)) is None


@pytest.mark.asyncio
async def test_release_refuses_missing_and_unknown_effect_rows(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    _reconcile_resolved(restore, (RUN_A,))

    _execute(
        restore.path,
        "DELETE FROM yantra_restore_effect_disposition"
        " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ?",
        (str(OWNER), str(TENANT), str(RUN_A.effect)),
    )
    state = inspect_restore_release_state(restore.path)
    assert state.pending_effect_ids == (RUN_A.effect,)
    with pytest.raises(RestoreReleaseRefused, match="no final disposition"):
        _release(restore, state)
    await _assert_still_quarantined(restore.path, restore.marker)

    _execute(
        restore.path,
        "INSERT INTO yantra_restore_effect_disposition"
        " (owner_id, tenant_id, run_id, effect_id, disposition, unresolved_attempts,"
        "  evidence_digest, classified_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(OWNER),
            str(TENANT),
            str(RUN_A.run),
            str(FOREIGN_RUN),
            "no_external_request",
            0,
            DIGEST_C,
            T0.isoformat(),
        ),
    )
    state = inspect_restore_release_state(restore.path)
    with pytest.raises(RestoreReleaseRefused, match="unknown effect"):
        _release(restore, state)
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_release_refuses_a_state_digest_from_before_the_last_change(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    state = _reconcile_resolved(restore, (RUN_A,))

    _execute(
        restore.path,
        "INSERT INTO yantra_restore_tombstone"
        " (owner_id, tenant_id, run_id, kind, resource_digest, tombstone_digest, revoked_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            str(OWNER),
            str(TENANT),
            str(RUN_A.run),
            "revocation",
            DIGEST_D,
            DIGEST_C,
            T0.isoformat(),
        ),
    )

    with pytest.raises(RestoreReleaseRefused, match="changed after it was inspected"):
        _release(restore, state)
    await _assert_still_quarantined(restore.path, restore.marker)


@pytest.mark.asyncio
async def test_release_refuses_a_restored_artifact_that_no_longer_matches(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, ())
    artifact = _register_restored_artifact(restore.path, ARTIFACT_A)
    inventory = inspect_restore_effect_inventory(restore.path)
    deletion = _deletion(artifact)
    evidence = _evidence(inventory, (), artifact_deletions=(deletion,))
    _reconcile(
        restore,
        inventory,
        evidence,
        artifact_authority=HostArtifactDeletionAuthority(evidence, inventory),
    )
    state = inspect_restore_release_state(restore.path)
    assert state.artifact_ids == (ARTIFACT_A,)

    with pytest.raises(RestoreReleaseRefused, match="artifact set"):
        _release(
            restore,
            state,
            authority=HostReleaseAuthority(state, artifact_ids=()),
        )

    _execute(
        restore.path,
        "UPDATE artifact_metadata SET digest = ?"
        " WHERE owner_id = ? AND tenant_id = ? AND artifact_id = ?",
        ("e" * 64, str(OWNER), str(TENANT), str(ARTIFACT_A)),
    )
    state = inspect_restore_release_state(restore.path)
    with pytest.raises(RestoreReleaseRefused):
        _release(restore, state)

    await _assert_still_quarantined(restore.path, restore.marker)
    assert _release_rows(restore.path) == []


@pytest.mark.asyncio
async def test_release_refuses_a_file_that_is_not_quarantined(tmp_path: Path) -> None:
    source = tmp_path / "plain.db"
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    storage = await SQLiteStorage.open(
        source,
        principal=_principal(),
        emergency_reserve=_reserve_config(tmp_path, probe),
        effect_authority=FixedAuthority(),
    )
    await storage.close()

    with pytest.raises(RestoreReleaseRefused):
        inspect_restore_release_state(source)
    assert _release_rows(source) == []


@pytest.mark.asyncio
async def test_release_accepts_a_fully_resolved_post_backup_run(tmp_path: Path) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    inventory = inspect_restore_effect_inventory(restore.path)
    later = RetainedPostBackupRun(
        scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=LATER.run),
        attempts=(
            _post_backup(
                LATER,
                DIGEST_D,
                disposition=RetainedEffectDisposition.NO_EXTERNAL_REQUEST,
                kind=EvidenceKind.PRE_DISPATCH_FAILED,
                trusted=True,
            ),
        ),
    )
    evidence = _evidence(
        inventory,
        (
            RestoreRunReconciliationEvidence(
                bundle=_bundle(
                    restore.marker,
                    RUN_A,
                    (_resolved(restore.claims[RUN_A.run].digest(), RUN_A),),
                )
            ),
        ),
        post_backup_runs=(later,),
    )
    report = _reconcile(restore, inventory, evidence)
    assert report.post_backup_run_count == 1
    assert report.outstanding == ()
    state = inspect_restore_release_state(restore.path)
    assert state.run_ids == (RUN_A.run, LATER.run)

    released = _release(restore, state)

    assert released.run_count == 2
    assert inspect_quarantine_path(str(restore.path)) is None
    _assert_replay_denied(restore.path, LATER, DIGEST_D, sequence=2)


@pytest.mark.asyncio
async def test_release_refuses_a_disposition_that_contradicts_its_claims(
    tmp_path: Path,
) -> None:
    restore = await _quarantined_restore(tmp_path, (RUN_A,))
    _reconcile_resolved(restore, (RUN_A,))
    scope = (str(OWNER), str(TENANT), str(RUN_A.effect))

    _execute(
        restore.path,
        "UPDATE yantra_restore_effect_disposition SET disposition = 'confirmed'"
        " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ?",
        scope,
    )
    state = inspect_restore_release_state(restore.path)
    with pytest.raises(RestoreReleaseConflict, match="does not match"):
        _release(restore, state)
    await _assert_still_quarantined(restore.path, restore.marker)

    _execute(
        restore.path,
        "UPDATE yantra_restore_effect_disposition SET disposition = 'no_external_request'"
        " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ?",
        scope,
    )
    _execute(
        restore.path,
        "UPDATE yantra_restore_claim_invalidation SET classification = 'unknown'"
        " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ?",
        scope,
    )
    state = inspect_restore_release_state(restore.path)
    with pytest.raises(RestoreReleaseRefused, match="ambiguous classification"):
        _release(restore, state)
    await _assert_still_quarantined(restore.path, restore.marker)
    assert _release_rows(restore.path) == []
