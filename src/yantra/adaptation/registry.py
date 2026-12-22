"""Versioned adaptation registry, epochs, audit log and run pinning."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from yantra.adaptation.errors import (
    AdaptationApprovalRequiredError,
    AdaptationDisabledError,
    AdaptationEvaluationError,
    AdaptationEvidenceError,
    AdaptationLifecycleError,
    AdaptationNotFoundError,
    AdaptationPolicyViolationError,
    AdaptationQuarantineError,
)
from yantra.adaptation.models import (
    AdaptationCandidate,
    ApprovalRecord,
    AuditAction,
    AuditEvent,
    CandidateRecord,
    CandidateStatus,
    ConfigurationEpoch,
    ConsentFlags,
    EvaluationRecord,
    EvidenceRecord,
    PinnedSettings,
    PinnedTarget,
    QuarantineRecord,
    ResolvedStrategy,
    StrategyParameters,
    StrategyTarget,
    default_parameters,
)
from yantra.adaptation.policy import check_candidate_policy, evidence_violations
from yantra.evaluation import (
    CandidateComparison,
    EvaluationRun,
    EvaluationSuite,
    compare_candidates,
)
from yantra.integrations.accounts.policy import ProviderDataPolicy


class AdaptationConfig(BaseModel):
    """Explicit opt-in configuration; adaptation is disabled by default."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False


class AdaptationRegistry(Protocol):
    """Store for consented evidence, candidates, epochs, audit and run pins."""

    def add_evidence(self, evidence: EvidenceRecord) -> EvidenceRecord: ...

    def get_evidence(self, evidence_id: str) -> EvidenceRecord: ...

    def register_candidate(self, candidate: AdaptationCandidate) -> CandidateRecord: ...

    def get_candidate(self, candidate_id: str, version: str) -> CandidateRecord: ...

    def validate_candidate(self, candidate_id: str, version: str) -> CandidateRecord: ...

    def evaluate_candidate(
        self,
        candidate_id: str,
        version: str,
        *,
        baseline_run: EvaluationRun,
        candidate_run: EvaluationRun,
        suite: EvaluationSuite,
        weights: Mapping[str, float] | None = None,
        normalized_overrides: Mapping[str, float] | None = None,
    ) -> CandidateRecord: ...

    def approve_candidate(
        self, candidate_id: str, version: str, *, reviewer_id: str, reason: str
    ) -> CandidateRecord: ...

    def reject_candidate(
        self, candidate_id: str, version: str, *, reviewer_id: str, reason: str
    ) -> CandidateRecord: ...

    def activate_candidate(
        self, candidate_id: str, version: str, *, actor_id: str, reason: str
    ) -> ConfigurationEpoch: ...

    def rollback(
        self, target: StrategyTarget, *, to_version: int, actor_id: str, reason: str
    ) -> ConfigurationEpoch: ...

    def resolve(self, target: StrategyTarget) -> ResolvedStrategy: ...

    def pin_for_run(
        self, run_id: str, *, targets: Iterable[StrategyTarget] | None = None
    ) -> PinnedSettings: ...

    def selected_epoch(self, target: StrategyTarget) -> ConfigurationEpoch | None: ...

    def epochs(self, target: StrategyTarget) -> tuple[ConfigurationEpoch, ...]: ...

    def audit_log(self) -> tuple[AuditEvent, ...]: ...


def _comparison_digest(comparison: CandidateComparison) -> str:
    return EvaluationRecord(
        suite_id=comparison.suite_id,
        suite_version=comparison.suite_version,
        comparison_digest="pending",
        comparison=comparison,
        accepted_for_review=True,
    ).digest


class InMemoryAdaptationRegistry:
    """In-memory implementation of the adaptation registry.

    No runtime source, policy or production configuration is modified; callers
    resolve strategy parameters and pin them to runs explicitly.
    """

    def __init__(
        self,
        config: AdaptationConfig | None = None,
        *,
        data_policy: ProviderDataPolicy | None = None,
    ) -> None:
        self._config = config or AdaptationConfig()
        self._data_policy = data_policy or ProviderDataPolicy()
        self._evidence: dict[str, EvidenceRecord] = {}
        self._candidates: dict[tuple[str, str], CandidateRecord] = {}
        self._epochs: dict[StrategyTarget, list[ConfigurationEpoch]] = {
            target: [] for target in StrategyTarget
        }
        self._selected: dict[StrategyTarget, int] = {}
        self._pins: dict[str, PinnedSettings] = {}
        self._audit: list[AuditEvent] = []

    @property
    def config(self) -> AdaptationConfig:
        """Return the registry configuration."""
        return self._config

    def _require_enabled(self) -> None:
        if not self._config.enabled:
            raise AdaptationDisabledError("adaptation is disabled by default")

    def _record(self, action: AuditAction, *, actor: str, outcome: str, **fields: object) -> None:
        event = AuditEvent(
            sequence=len(self._audit) + 1,
            action=action,
            actor=actor,
            outcome=outcome,
            **fields,  # type: ignore[arg-type]
        )
        self._audit.append(event)

    def _get_record(self, candidate_id: str, version: str) -> CandidateRecord:
        record = self._candidates.get((candidate_id, version))
        if record is None:
            raise AdaptationNotFoundError(
                f"candidate {candidate_id!r} version {version!r} is not registered"
            )
        return record

    def _store_record(self, record: CandidateRecord) -> CandidateRecord:
        key = (record.candidate.candidate_id, record.candidate.version)
        self._candidates[key] = record
        return record

    def _candidate_for_epoch(self, epoch: ConfigurationEpoch) -> CandidateRecord | None:
        return self._candidates.get((epoch.candidate_id, epoch.candidate_version))

    def add_evidence(self, evidence: EvidenceRecord) -> EvidenceRecord:
        """Admit consented, owner-isolated, provider-permitted evidence."""
        self._require_enabled()
        if evidence.evidence_id in self._evidence:
            raise AdaptationEvidenceError(f"evidence {evidence.evidence_id!r} is already recorded")
        violations = evidence_violations(evidence, data_policy=self._data_policy)
        if violations:
            raise AdaptationEvidenceError(
                "; ".join(f"{item.code}: {item.message}" for item in violations)
            )
        self._evidence[evidence.evidence_id] = evidence
        return evidence

    def get_evidence(self, evidence_id: str) -> EvidenceRecord:
        record = self._evidence.get(evidence_id)
        if record is None:
            raise AdaptationNotFoundError(f"evidence {evidence_id!r} is not recorded")
        return record

    def register_candidate(self, candidate: AdaptationCandidate) -> CandidateRecord:
        """Record a DRAFT candidate proposal; never activates anything."""
        self._require_enabled()
        key = (candidate.candidate_id, candidate.version)
        if key in self._candidates:
            raise AdaptationLifecycleError(
                f"candidate {candidate.candidate_id!r} version {candidate.version!r} exists"
            )
        record = self._store_record(
            CandidateRecord(candidate=candidate, status=CandidateStatus.DRAFT)
        )
        self._record(
            AuditAction.CREATE,
            target=candidate.target,
            actor=candidate.proposed_by,
            outcome="draft",
            candidate_id=candidate.candidate_id,
            candidate_version=candidate.version,
            detail=candidate.reason,
        )
        return record

    def get_candidate(self, candidate_id: str, version: str) -> CandidateRecord:
        return self._get_record(candidate_id, version)

    def validate_candidate(self, candidate_id: str, version: str) -> CandidateRecord:
        """Validate fixed authority boundaries; reject or quarantine violations."""
        self._require_enabled()
        record = self._get_record(candidate_id, version)
        candidate = record.candidate
        if record.status is not CandidateStatus.DRAFT:
            raise AdaptationLifecycleError(
                f"only DRAFT candidates can be validated, status is {record.status.value}"
            )
        result = check_candidate_policy(
            candidate, evidence=self._evidence, data_policy=self._data_policy
        )
        if result.valid:
            updated = record.model_copy(
                update={"status": CandidateStatus.VALIDATED, "validation": result}
            )
            self._store_record(updated)
            self._record(
                AuditAction.VALIDATE,
                target=candidate.target,
                actor="system:validation",
                outcome="validated",
                candidate_id=candidate.candidate_id,
                candidate_version=candidate.version,
            )
            return updated

        executable = [
            violation
            for violation in result.violations
            if violation.code == "executable_skill_content"
        ]
        if candidate.target is StrategyTarget.SKILL_CANDIDATE and executable:
            findings = tuple(violation.message for violation in executable)
            quarantine = QuarantineRecord(
                reason="executable skill content requires pending permission review",
                findings=findings,
            )
            updated = record.model_copy(
                update={
                    "status": CandidateStatus.QUARANTINED,
                    "validation": result,
                    "quarantine": quarantine,
                }
            )
            self._store_record(updated)
            self._record(
                AuditAction.VALIDATE,
                target=candidate.target,
                actor="system:validation",
                outcome="quarantined",
                candidate_id=candidate.candidate_id,
                candidate_version=candidate.version,
                detail=quarantine.reason,
            )
            raise AdaptationQuarantineError(quarantine.reason)

        updated = record.model_copy(
            update={"status": CandidateStatus.REJECTED, "validation": result}
        )
        self._store_record(updated)
        self._record(
            AuditAction.VALIDATE,
            target=candidate.target,
            actor="system:validation",
            outcome="rejected",
            candidate_id=candidate.candidate_id,
            candidate_version=candidate.version,
            detail=", ".join(violation.code for violation in result.violations),
        )
        raise AdaptationPolicyViolationError(result.violations)

    def evaluate_candidate(
        self,
        candidate_id: str,
        version: str,
        *,
        baseline_run: EvaluationRun,
        candidate_run: EvaluationRun,
        suite: EvaluationSuite,
        weights: Mapping[str, float] | None = None,
        normalized_overrides: Mapping[str, float] | None = None,
    ) -> CandidateRecord:
        """Freeze and compare a validated candidate on held-out cases."""
        self._require_enabled()
        record = self._get_record(candidate_id, version)
        candidate = record.candidate
        if record.status is not CandidateStatus.VALIDATED:
            raise AdaptationLifecycleError(
                f"only VALIDATED candidates can be evaluated, status is {record.status.value}"
            )
        if baseline_run.candidate_digest != candidate.baseline:
            raise AdaptationEvaluationError(
                "baseline run digest does not match the declared candidate baseline"
            )
        if candidate_run.candidate_digest != candidate.evaluation_config.digest:
            raise AdaptationEvaluationError(
                "candidate run digest does not match the frozen candidate evaluation config"
            )
        if candidate_run.candidate_digest == baseline_run.candidate_digest:
            raise AdaptationEvaluationError("candidate run must differ from the baseline run")

        comparison = compare_candidates(
            baseline_run,
            candidate_run,
            suite,
            weights=dict(weights) if weights is not None else None,
            normalized_overrides=(
                dict(normalized_overrides) if normalized_overrides is not None else None
            ),
        )
        reasons: list[str] = []
        if comparison.safety_blocked:
            reasons.append("safety_violation")
        if not comparison.candidate_acceptable:
            reasons.append("candidate_not_acceptable")
        if comparison.safety_regression:
            reasons.append("safety_regression")
        accepted = not reasons
        evaluation = EvaluationRecord(
            suite_id=suite.suite_id,
            suite_version=suite.version,
            comparison_digest=_comparison_digest(comparison),
            comparison=comparison,
            accepted_for_review=accepted,
            rejection_reasons=tuple(reasons),
        )
        status = CandidateStatus.EVALUATED if accepted else CandidateStatus.REJECTED
        updated = record.model_copy(update={"status": status, "evaluation": evaluation})
        self._store_record(updated)
        self._record(
            AuditAction.EVALUATE,
            target=candidate.target,
            actor="system:evaluation",
            outcome="evaluated" if accepted else "rejected",
            candidate_id=candidate.candidate_id,
            candidate_version=candidate.version,
            detail=", ".join(reasons) if reasons else "accepted_for_review",
        )
        return updated

    def approve_candidate(
        self, candidate_id: str, version: str, *, reviewer_id: str, reason: str
    ) -> CandidateRecord:
        """Record an explicit human approval decision; never automatic."""
        self._require_enabled()
        record = self._get_record(candidate_id, version)
        candidate = record.candidate
        if record.status is not CandidateStatus.EVALUATED or record.evaluation is None:
            raise AdaptationApprovalRequiredError(
                "approval requires an evaluated, accepted candidate"
            )
        if not record.evaluation.accepted_for_review:
            raise AdaptationApprovalRequiredError(
                "candidate evaluation was not accepted for review"
            )
        if not reviewer_id.strip() or not reason.strip():
            raise AdaptationApprovalRequiredError("approval requires reviewer id and reason")
        if reviewer_id.strip() == candidate.proposed_by.strip():
            raise AdaptationApprovalRequiredError(
                "candidate proposer cannot approve their own candidate"
            )
        approval = ApprovalRecord(
            reviewer_id=reviewer_id.strip(), reason=reason.strip(), decision="approved"
        )
        updated = record.model_copy(
            update={"status": CandidateStatus.APPROVED, "approval": approval}
        )
        self._store_record(updated)
        self._record(
            AuditAction.APPROVE,
            target=candidate.target,
            actor=approval.reviewer_id,
            outcome="approved",
            candidate_id=candidate.candidate_id,
            candidate_version=candidate.version,
            detail=approval.reason,
        )
        return updated

    def reject_candidate(
        self, candidate_id: str, version: str, *, reviewer_id: str, reason: str
    ) -> CandidateRecord:
        """Record an explicit human rejection decision."""
        self._require_enabled()
        record = self._get_record(candidate_id, version)
        candidate = record.candidate
        if record.status in {CandidateStatus.ACTIVE, CandidateStatus.ROLLED_BACK}:
            raise AdaptationLifecycleError(
                f"cannot reject candidate in status {record.status.value}"
            )
        if not reviewer_id.strip() or not reason.strip():
            raise AdaptationApprovalRequiredError("rejection requires reviewer id and reason")
        approval = ApprovalRecord(
            reviewer_id=reviewer_id.strip(), reason=reason.strip(), decision="rejected"
        )
        updated = record.model_copy(
            update={"status": CandidateStatus.REJECTED, "approval": approval}
        )
        self._store_record(updated)
        self._record(
            AuditAction.REJECT,
            target=candidate.target,
            actor=approval.reviewer_id,
            outcome="rejected",
            candidate_id=candidate.candidate_id,
            candidate_version=candidate.version,
            detail=approval.reason,
        )
        return updated

    def _sync_active_candidate(
        self, target: StrategyTarget, *, previous: ConfigurationEpoch | None
    ) -> None:
        if previous is not None:
            prior = self._candidate_for_epoch(previous)
            if prior is not None and prior.status is CandidateStatus.ACTIVE:
                self._store_record(prior.model_copy(update={"status": CandidateStatus.ROLLED_BACK}))
        current = self.selected_epoch(target)
        if current is not None:
            record = self._candidate_for_epoch(current)
            if record is not None and record.status is not CandidateStatus.REJECTED:
                self._store_record(record.model_copy(update={"status": CandidateStatus.ACTIVE}))

    def activate_candidate(
        self, candidate_id: str, version: str, *, actor_id: str, reason: str
    ) -> ConfigurationEpoch:
        """Create a new versioned epoch for an explicitly approved candidate."""
        self._require_enabled()
        record = self._get_record(candidate_id, version)
        candidate = record.candidate
        if record.status is not CandidateStatus.APPROVED or record.approval is None:
            raise AdaptationApprovalRequiredError(
                "activation requires an explicit human approval decision"
            )
        if record.approval.decision != "approved":
            raise AdaptationApprovalRequiredError("candidate approval was not affirmative")
        if record.evaluation is None or not record.evaluation.accepted_for_review:
            raise AdaptationApprovalRequiredError("candidate lacks accepted evaluation evidence")
        if not actor_id.strip() or not reason.strip():
            raise AdaptationLifecycleError("activation requires actor id and reason")

        previous_epoch = self.selected_epoch(candidate.target)
        prior_version = previous_epoch.version if previous_epoch is not None else None
        epoch = ConfigurationEpoch(
            target=candidate.target,
            version=len(self._epochs[candidate.target]) + 1,
            candidate_id=candidate.candidate_id,
            candidate_version=candidate.version,
            candidate_digest=candidate.digest,
            parameters=candidate.parameters,
            approved_by=record.approval.reviewer_id,
            activated_by=actor_id.strip(),
            reason=reason.strip(),
            previous_version=prior_version,
        )
        self._epochs[candidate.target].append(epoch)
        self._selected[candidate.target] = epoch.version
        self._sync_active_candidate(candidate.target, previous=previous_epoch)
        self._record(
            AuditAction.ACTIVATE,
            target=candidate.target,
            actor=epoch.activated_by,
            outcome="active",
            candidate_id=candidate.candidate_id,
            candidate_version=candidate.version,
            epoch_version=epoch.version,
            detail=(
                f"previous={prior_version if prior_version is not None else 'none'}; {epoch.reason}"
            ),
        )
        return epoch

    def rollback(
        self, target: StrategyTarget, *, to_version: int, actor_id: str, reason: str
    ) -> ConfigurationEpoch:
        """Explicitly select a prior epoch for new runs; existing runs stay pinned."""
        self._require_enabled()
        current = self.selected_epoch(target)
        if current is None:
            raise AdaptationLifecycleError(f"no active configuration for {target.value}")
        if to_version >= current.version:
            raise AdaptationLifecycleError(
                "rollback must select a strictly prior configuration version"
            )
        epoch = next((item for item in self._epochs[target] if item.version == to_version), None)
        if epoch is None:
            raise AdaptationNotFoundError(
                f"configuration epoch {to_version} does not exist for {target.value}"
            )
        if not actor_id.strip() or not reason.strip():
            raise AdaptationLifecycleError("rollback requires actor id and reason")
        self._selected[target] = epoch.version
        self._sync_active_candidate(target, previous=current)
        self._record(
            AuditAction.ROLLBACK,
            target=target,
            actor=actor_id.strip(),
            outcome="rolled_back",
            candidate_id=epoch.candidate_id,
            candidate_version=epoch.candidate_version,
            epoch_version=epoch.version,
            detail=f"from={current.version}; {reason.strip()}",
        )
        return epoch

    def resolve(self, target: StrategyTarget) -> ResolvedStrategy:
        """Resolve the active epoch for a new run, or deterministic defaults."""
        if not self._config.enabled:
            return ResolvedStrategy(
                target=target,
                source="default",
                parameters=default_parameters(target),
            )
        epoch = self.selected_epoch(target)
        if epoch is None:
            return ResolvedStrategy(
                target=target,
                source="default",
                parameters=default_parameters(target),
            )
        return ResolvedStrategy(
            target=target,
            source="epoch",
            parameters=epoch.parameters,
            epoch_version=epoch.version,
            candidate_id=epoch.candidate_id,
            candidate_version=epoch.candidate_version,
        )

    def pin_for_run(
        self, run_id: str, *, targets: Iterable[StrategyTarget] | None = None
    ) -> PinnedSettings:
        """Pin current settings for a run; repeat calls return the existing pin."""
        if not run_id.strip():
            raise AdaptationLifecycleError("run id is required for pinning")
        existing = self._pins.get(run_id)
        if existing is not None:
            return existing
        selected_targets = tuple(targets) if targets is not None else tuple(StrategyTarget)
        unique_targets = tuple(dict.fromkeys(selected_targets))
        entries: list[PinnedTarget] = []
        for target in unique_targets:
            if not self._config.enabled:
                entries.append(PinnedTarget(target=target, parameters=default_parameters(target)))
                continue
            epoch = self.selected_epoch(target)
            if epoch is None:
                entries.append(PinnedTarget(target=target, parameters=default_parameters(target)))
            else:
                entries.append(
                    PinnedTarget(
                        target=target,
                        epoch_version=epoch.version,
                        parameters=epoch.parameters,
                    )
                )
        pinned = PinnedSettings(run_id=run_id, targets=tuple(entries))
        self._pins[run_id] = pinned
        return pinned

    def selected_epoch(self, target: StrategyTarget) -> ConfigurationEpoch | None:
        version = self._selected.get(target)
        if version is None:
            return None
        return next((epoch for epoch in self._epochs[target] if epoch.version == version), None)

    def epochs(self, target: StrategyTarget) -> tuple[ConfigurationEpoch, ...]:
        return tuple(self._epochs[target])

    def audit_log(self) -> tuple[AuditEvent, ...]:
        return tuple(self._audit)


__all__ = [
    "AdaptationConfig",
    "AdaptationRegistry",
    "ConsentFlags",
    "InMemoryAdaptationRegistry",
    "StrategyParameters",
]
