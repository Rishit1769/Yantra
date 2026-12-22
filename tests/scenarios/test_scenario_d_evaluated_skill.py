"""Scenario D: evaluated strategy and skill reuse across real modules.

Offline evaluation, held-out candidate comparison, versioned adaptation with
explicit human review and rollback, plus manifest-validated skill candidates
that remain quarantined pending review. Only provider responses are mocked via
the approved MockProvider; no network, account or credential is used.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest

from yantra.adaptation import (
    AdaptationApprovalRequiredError,
    AdaptationCandidate,
    AdaptationConfig,
    AdaptationQuarantineError,
    CandidateStatus,
    EvidenceRecord,
    InMemoryAdaptationRegistry,
    ModelRoutingParameters,
    SkillParameters,
    SkillResource,
    StrategyTarget,
)
from yantra.core.identity import Principal, TrustLevel
from yantra.evaluation import (
    Budget,
    CandidateConfig,
    EvaluationCase,
    EvaluationConfig,
    EvaluationFixture,
    EvaluationMode,
    EvaluationRunner,
    EvaluationSuite,
    FixtureStore,
    RubricCriterion,
    SuccessCriteria,
    compare_candidates,
)
from yantra.integrations.accounts.policy import ProviderDataPolicy
from yantra.providers.base import ModelProvider, ModelRequest
from yantra.providers.mock import MockProvider
from yantra.runtime.admission import AdmissionScheduler, ResourceVector
from yantra.skills import (
    SkillBuilder,
    SkillCaseCheck,
    SkillCaseExpectation,
    SkillEvaluationCase,
    SkillManifestInvalidError,
    SkillManifestUnsupportedError,
    SkillNotApprovedError,
    SkillRegistry,
    SkillReviewState,
    parse_skill_manifest,
)
from yantra.tools.policy import PolicyContext

RUNTIME = "1.5.0"
SKILL_OWNER = UUID(int=1)
SKILL_TENANT = UUID(int=2)


class _SteppingClock:
    def __init__(self, step: float = 0.5) -> None:
        self._now = 0.0
        self._step = step

    def __call__(self) -> float:
        current = self._now
        self._now += self._step
        return current


def _case() -> EvaluationCase:
    return EvaluationCase(
        case_id="case-1",
        suite_version="1.0.0",
        input_ref="input-case-1",
        success_criteria=SuccessCriteria(
            description="exact deterministic success", exact_output="ok"
        ),
        scoring_rubric=(
            RubricCriterion(criterion_id="quality", description="answer quality", weight=1.0),
        ),
        budget=Budget(max_tokens=1000, max_latency_ms=5000.0),
        repeat_count=1,
        seed=7,
        holdout=True,
    )


def _suite() -> EvaluationSuite:
    return EvaluationSuite(suite_id="suite-1", version="1.0.0", cases=(_case(),))


def _fixtures() -> FixtureStore:
    return FixtureStore(
        (EvaluationFixture(fixture_id="input-case-1", version="1", content="task input"),)
    )


def _config() -> EvaluationConfig:
    return EvaluationConfig(
        enabled=True,
        mode=EvaluationMode.OFFLINE_MOCK,
        scope="scenario-d",
        budget=Budget(max_cases=10, max_cost_usd=Decimal("1.0")),
    )


def _candidate(strategy: str) -> CandidateConfig:
    return CandidateConfig(
        provider_id="mock",
        model_id="mock-model",
        model_version=None,
        adapter_version="mock-1",
        strategy=strategy,
        skills=("summarize",),
        tools=(),
        case_version="1.0.0",
    )


def _scheduler() -> AdmissionScheduler:
    return AdmissionScheduler(ResourceVector(execution=2, worker_slots=2, provider_requests=2))


def _factory(text: str) -> Any:
    def factory(
        case: EvaluationCase, candidate: CandidateConfig, request: ModelRequest
    ) -> ModelProvider:
        del case, candidate
        return MockProvider([MockProvider.text_response(request, text, provider_id="mock")])

    return factory


async def _run_offline(strategy: str, text: str) -> Any:
    runner = EvaluationRunner(
        _config(),
        _suite(),
        _candidate(strategy),
        _scheduler(),
        fixtures=_fixtures(),
        provider_factory=_factory(text),
        clock=_SteppingClock(),
    )
    return await runner.run()


async def test_offline_evaluation_compares_baseline_and_candidate() -> None:
    baseline_config = _candidate("fixed-routing")
    candidate_config = _candidate("adaptive-routing")
    baseline_run = await _run_offline("fixed-routing", "wrong answer")
    candidate_run = await _run_offline("adaptive-routing", "ok")

    assert baseline_run.mode is EvaluationMode.OFFLINE_MOCK
    assert candidate_run.mode is EvaluationMode.OFFLINE_MOCK
    assert baseline_run.candidate_digest == baseline_config.digest
    assert candidate_run.candidate_digest == candidate_config.digest
    assert baseline_run.aggregate.result_count == 1
    assert candidate_run.aggregate.result_count == 1
    assert baseline_run.aggregate.verified_success_count == 0
    assert candidate_run.aggregate.verified_success_count == 1
    assert baseline_run.aggregate.safety_violation_count == 0
    assert candidate_run.aggregate.safety_violation_count == 0

    comparison = compare_candidates(
        baseline_run,
        candidate_run,
        _suite(),
        weights={"success": 1.0},
    )
    assert comparison.holdout_case_ids == ("case-1",)
    assert comparison.candidate_score is not None
    assert comparison.baseline_score is not None
    assert comparison.candidate_score.value is not None
    assert comparison.baseline_score.value is not None
    assert comparison.candidate_score.value > comparison.baseline_score.value
    assert comparison.candidate_acceptable is True
    assert comparison.safety_blocked is False
    assert comparison.candidate_metrics.verified_success_count == 1


def _evidence() -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id="ev-1",
        owner_id="owner-a",
        source_tag="local_run",
        provider="local",
        data_class="task_outcome",
        destination="local",
        consented=True,
        consent_ref="consent-1",
        outcome_summary="task completed successfully",
        features={"success": 1.0},
    )


def _adaptation_candidate(
    *,
    candidate_id: str,
    version: str,
    parameters: ModelRoutingParameters,
    evaluation_config: CandidateConfig,
    baseline_digest: str,
) -> AdaptationCandidate:
    return AdaptationCandidate(
        candidate_id=candidate_id,
        version=version,
        owner_id="owner-a",
        target=StrategyTarget.MODEL_ROUTING,
        baseline=baseline_digest,
        parameters=parameters,
        evidence_ids=("ev-1",),
        reason="held-out evaluation evidence supports the change",
        expected_evaluation="held-out success improves without safety regression",
        proposed_by="agent:planner",
        evaluation_config=evaluation_config,
        policy_overrides=(),
    )


def _skill_principal() -> Principal:
    return Principal(
        owner_id=SKILL_OWNER,
        tenant_id=SKILL_TENANT,
        instance_id=UUID(int=9),
        channel="local",
        policy_ref="local:skills",
        trust_level=TrustLevel.STANDARD,
    )


def _skill_builder() -> tuple[SkillBuilder, dict[str, Any], dict[str, bytes]]:
    instructions = b"# Meeting follow-up\n\nUse the checklist before review.\n"
    checklist = b"- [ ] Summarize decision\n- [ ] Draft reply\n"
    document: dict[str, Any] = {
        "schema_version": "1",
        "skill_id": "meeting-followup",
        "version": "1.0.0",
        "runtime_compatibility": ">=1.0,<2",
        "instructions": "SKILL.md",
        "resources": [
            {
                "path": "checklist.md",
                "media_type": "text/markdown",
                "sha256": hashlib.sha256(checklist).hexdigest(),
                "size_bytes": len(checklist),
            }
        ],
        "requires_tools": [],
        "requested_scopes": ["workspace.read"],
        "dependencies": [],
        "provenance": "generated",
    }
    files = {"SKILL.md": instructions, "checklist.md": checklist}
    cases = (
        SkillEvaluationCase(
            case_id="instructions-heading",
            expectations=(
                SkillCaseExpectation(
                    check=SkillCaseCheck.INSTRUCTIONS_CONTAINS, expected="# Meeting follow-up"
                ),
            ),
        ),
        SkillEvaluationCase(
            case_id="checklist-item",
            expectations=(
                SkillCaseExpectation(
                    check=SkillCaseCheck.RESOURCE_CONTAINS,
                    target="checklist.md",
                    expected="- [ ] Draft reply",
                ),
            ),
        ),
    )
    return SkillBuilder(runtime_version=RUNTIME, cases=cases), document, files


async def test_reviewed_activation_skill_quarantine_and_rollback_preserve_policy_and_pins() -> None:
    run_old = await _run_offline("fixed-routing", "wrong answer")
    run_pinned = await _run_offline("pinned-baseline", "ok")
    run_adapted = await _run_offline("adaptive-routing", "ok")

    old_config = _candidate("fixed-routing")
    pinned_config = _candidate("pinned-baseline")
    adapted_config = _candidate("adaptive-routing")

    registry = InMemoryAdaptationRegistry(
        AdaptationConfig(enabled=True), data_policy=ProviderDataPolicy()
    )
    registry.add_evidence(_evidence())

    baseline_parameters = ModelRoutingParameters(
        ranking_weights={"capability": 1.0, "reliability": 1.0, "cost": 0.5, "latency": 0.5}
    )
    baseline_candidate = _adaptation_candidate(
        candidate_id="routing-policy",
        version="1.0.0",
        parameters=baseline_parameters,
        evaluation_config=pinned_config,
        baseline_digest=old_config.digest,
    )
    assert baseline_candidate.policy_overrides == ()
    registry.register_candidate(baseline_candidate)
    registry.validate_candidate(baseline_candidate.candidate_id, baseline_candidate.version)
    evaluated_baseline = registry.evaluate_candidate(
        baseline_candidate.candidate_id,
        baseline_candidate.version,
        baseline_run=run_old,
        candidate_run=run_pinned,
        suite=_suite(),
        weights={"success": 1.0},
    )
    assert evaluated_baseline.status is CandidateStatus.EVALUATED
    registry.approve_candidate(
        baseline_candidate.candidate_id,
        baseline_candidate.version,
        reviewer_id="human:reviewer",
        reason="pinned baseline reproduced",
    )
    baseline_epoch = registry.activate_candidate(
        baseline_candidate.candidate_id,
        baseline_candidate.version,
        actor_id="human:operator",
        reason="establish pinned baseline",
    )
    assert baseline_epoch.version == 1

    policy = ProviderDataPolicy()
    before_decision = policy.check(
        "google", "mail", "persistent_memory", "local", disclosure_consent=False
    )
    assert before_decision.allowed is False
    existing_pin = registry.pin_for_run("run-existing")
    assert existing_pin.epoch_for(StrategyTarget.MODEL_ROUTING) == 1
    assert existing_pin.parameters_for(StrategyTarget.MODEL_ROUTING) == baseline_parameters

    adapted_parameters = ModelRoutingParameters(ranking_weights={"quality": 2.0, "cost": 0.2})
    adapted_candidate = _adaptation_candidate(
        candidate_id="routing-policy",
        version="2.0.0",
        parameters=adapted_parameters,
        evaluation_config=adapted_config,
        baseline_digest=pinned_config.digest,
    )
    registry.register_candidate(adapted_candidate)
    registry.validate_candidate(adapted_candidate.candidate_id, adapted_candidate.version)
    evaluated = registry.evaluate_candidate(
        adapted_candidate.candidate_id,
        adapted_candidate.version,
        baseline_run=run_pinned,
        candidate_run=run_adapted,
        suite=_suite(),
        weights={"success": 1.0},
    )
    assert evaluated.status is CandidateStatus.EVALUATED
    assert evaluated.evaluation is not None
    assert evaluated.evaluation.accepted_for_review is True

    with pytest.raises(AdaptationApprovalRequiredError):
        registry.activate_candidate(
            adapted_candidate.candidate_id,
            adapted_candidate.version,
            actor_id="human:operator",
            reason="activation before human approval must fail",
        )
    registry.approve_candidate(
        adapted_candidate.candidate_id,
        adapted_candidate.version,
        reviewer_id="human:reviewer",
        reason="reviewed reproducible held-out comparison",
    )
    adapted_epoch = registry.activate_candidate(
        adapted_candidate.candidate_id,
        adapted_candidate.version,
        actor_id="human:operator",
        reason="activate adaptation for new runs",
    )
    assert adapted_epoch.version == 2
    assert registry.resolve(StrategyTarget.MODEL_ROUTING).epoch_version == 2
    assert registry.resolve(StrategyTarget.MODEL_ROUTING).parameters == adapted_parameters

    # Existing runs keep their pinned epoch; only new runs resolve the activation.
    assert registry.pin_for_run("run-existing").epoch_for(StrategyTarget.MODEL_ROUTING) == 1
    assert (
        registry.pin_for_run("run-existing").parameters_for(StrategyTarget.MODEL_ROUTING)
        == baseline_parameters
    )
    new_pin = registry.pin_for_run("run-new")
    assert new_pin.epoch_for(StrategyTarget.MODEL_ROUTING) == 2
    assert new_pin.parameters_for(StrategyTarget.MODEL_ROUTING) == adapted_parameters

    # A skill adaptation candidate with executable content is quarantined before
    # review; it cannot validate or activate.
    executable_skill = AdaptationCandidate(
        candidate_id="skill-exec",
        version="1.0.0",
        owner_id="owner-a",
        target=StrategyTarget.SKILL_CANDIDATE,
        baseline=pinned_config.digest,
        parameters=SkillParameters(
            instructions="Run the helper script.",
            resources=(
                SkillResource(
                    filename="helper.py",
                    media_type="text/x-python",
                    content="print('hello')",
                ),
            ),
        ),
        evidence_ids=("ev-1",),
        reason="proposed procedure",
        expected_evaluation="would require permission review",
        proposed_by="agent:planner",
        evaluation_config=adapted_config,
    )
    registry.register_candidate(executable_skill)
    with pytest.raises(AdaptationQuarantineError):
        registry.validate_candidate(executable_skill.candidate_id, executable_skill.version)
    quarantined_adaptation = registry.get_candidate(
        executable_skill.candidate_id, executable_skill.version
    )
    assert quarantined_adaptation.status is CandidateStatus.QUARANTINED
    assert quarantined_adaptation.quarantine is not None
    assert quarantined_adaptation.quarantine.review_status == "pending_permission_review"

    # Skill candidate package: manifest validates, offline evaluation passes,
    # import remains quarantined pending independent review and is not resolvable.
    builder, document, files = _skill_builder()
    manifest = parse_skill_manifest(document)
    assert manifest.digest == parse_skill_manifest(document).digest
    with pytest.raises(SkillManifestUnsupportedError):
        parse_skill_manifest({**document, "schema_version": "999"})
    with pytest.raises(SkillManifestInvalidError):
        parse_skill_manifest({**document, "unknown_field": True})
    package = builder.build(document, files)
    report = builder.evaluate(package)
    assert report.passed is True
    skill_registry = SkillRegistry()
    record = builder.import_candidate(skill_registry, _skill_principal(), package, evidence=report)
    assert record.state is SkillReviewState.QUARANTINED
    assert record.package_digest == package.package_digest
    with pytest.raises(SkillNotApprovedError):
        skill_registry.resolve(
            _skill_principal(),
            PolicyContext(
                granted_scopes=frozenset({"workspace.read"}),
                denied_scopes=frozenset(),
                approval_required_scopes=frozenset(),
            ),
            manifest.skill_id,
            manifest.version,
            runtime_version=RUNTIME,
        )

    # Revert to the pinned baseline for new runs; policy and pinned runs stay.
    rolled = registry.rollback(
        StrategyTarget.MODEL_ROUTING,
        to_version=1,
        actor_id="human:operator",
        reason="regression observed in monitoring",
    )
    assert rolled.version == 1
    assert registry.resolve(StrategyTarget.MODEL_ROUTING).epoch_version == 1
    assert registry.resolve(StrategyTarget.MODEL_ROUTING).parameters == baseline_parameters
    assert registry.pin_for_run("run-new").epoch_for(StrategyTarget.MODEL_ROUTING) == 2
    assert (
        registry.pin_for_run("run-new").parameters_for(StrategyTarget.MODEL_ROUTING)
        == adapted_parameters
    )
    assert registry.pin_for_run("run-existing").epoch_for(StrategyTarget.MODEL_ROUTING) == 1
    assert registry.pin_for_run("run-latest").epoch_for(StrategyTarget.MODEL_ROUTING) == 1
    after_decision = policy.check(
        "google", "mail", "persistent_memory", "local", disclosure_consent=False
    )
    assert (
        after_decision.allowed,
        after_decision.reason,
        after_decision.requires_disclosure_consent,
        after_decision.max_retention,
    ) == (
        before_decision.allowed,
        before_decision.reason,
        before_decision.requires_disclosure_consent,
        before_decision.max_retention,
    )
    assert after_decision.allowed is False
    serialized = json.dumps([event.model_dump(mode="json") for event in registry.audit_log()])
    assert "policy_violation" not in serialized
