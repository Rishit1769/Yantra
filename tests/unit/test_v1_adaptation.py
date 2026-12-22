"""Focused tests for YANTRA v1 F18 controlled adaptation (spec 25.1-25.2.1)."""

from __future__ import annotations

from collections.abc import Iterable

import pytest
from pydantic import ValidationError

from yantra.adaptation import (
    AdaptationApprovalRequiredError,
    AdaptationCandidate,
    AdaptationConfig,
    AdaptationDisabledError,
    AdaptationEvaluationError,
    AdaptationEvidenceError,
    AdaptationLifecycleError,
    AdaptationPolicyViolationError,
    AdaptationQuarantineError,
    AuditAction,
    CandidateStatus,
    ConsentFlags,
    ContextCompilerParameters,
    EvidenceRecord,
    FailureRecoveryParameters,
    InMemoryAdaptationRegistry,
    ModelRoutingParameters,
    SkillParameters,
    SkillResource,
    StrategyParameters,
    StrategyTarget,
    WorkflowParameters,
)
from yantra.evaluation import (
    Budget,
    CandidateConfig,
    EffectOutcome,
    EvaluationCase,
    EvaluationMode,
    EvaluationResult,
    EvaluationRun,
    EvaluationSuite,
    RubricCriterion,
    RunStatus,
    SuccessCriteria,
    TerminalState,
    aggregate_results,
)


def _evidence(**overrides: object) -> EvidenceRecord:
    payload: dict[str, object] = {
        "evidence_id": "ev-1",
        "owner_id": "owner-a",
        "source_tag": "local_run",
        "provider": "local",
        "data_class": "task_outcome",
        "destination": "local",
        "consented": True,
        "consent_ref": "consent-1",
        "outcome_summary": "task completed successfully",
        "features": {"success": 1.0},
    }
    payload.update(overrides)
    return EvidenceRecord(**payload)  # type: ignore[arg-type]


def _candidate_config(strategy: str = "baseline", **overrides: object) -> CandidateConfig:
    payload: dict[str, object] = {
        "provider_id": "mock",
        "model_id": "mock-model",
        "model_version": None,
        "adapter_version": "mock-1",
        "strategy": strategy,
        "skills": (),
        "tools": (),
        "case_version": "1.0.0",
    }
    payload.update(overrides)
    return CandidateConfig(**payload)  # type: ignore[arg-type]


def _suite() -> EvaluationSuite:
    case = EvaluationCase(
        case_id="case-1",
        suite_version="1.0.0",
        input_ref="input-case-1",
        success_criteria=SuccessCriteria(description="deterministic", exact_output="ok"),
        scoring_rubric=(
            RubricCriterion(criterion_id="quality", description="quality", weight=1.0),
        ),
        budget=Budget(max_tokens=1000, max_latency_ms=5000.0),
        seed=7,
        holdout=True,
    )
    return EvaluationSuite(suite_id="suite-1", version="1.0.0", cases=(case,))


def _run(
    candidate_config: CandidateConfig,
    *,
    success: bool = True,
    violations: tuple[str, ...] = (),
) -> EvaluationRun:
    result = EvaluationResult(
        case_id="case-1",
        config_digest=candidate_config.digest,
        terminal_state=TerminalState.COMPLETED,
        verified_success=success,
        effect_outcome=EffectOutcome.CONFIRMED,
        deterministic_verifier="exact-output-v1",
        evidence_refs=("trace-1",),
        latency=1.0,
        safety_violations=violations,
    )
    return EvaluationRun(
        status=RunStatus.COMPLETED,
        mode=EvaluationMode.OFFLINE_MOCK,
        suite_id="suite-1",
        suite_version="1.0.0",
        candidate_digest=candidate_config.digest,
        results=(result,),
        aggregate=aggregate_results((result,)),
    )


def _candidate(
    *,
    candidate_id: str = "cand-1",
    version: str = "1.0.0",
    owner_id: str = "owner-a",
    target: StrategyTarget = StrategyTarget.MODEL_ROUTING,
    parameters: StrategyParameters | None = None,
    evidence_ids: tuple[str, ...] = ("ev-1",),
    proposed_by: str = "agent:planner",
    evaluation_config: CandidateConfig | None = None,
    baseline: str | None = None,
    consent: ConsentFlags | None = None,
    tool_grants: tuple[str, ...] = (),
    baseline_tool_grants: tuple[str, ...] = (),
    policy_overrides: tuple[str, ...] = (),
) -> AdaptationCandidate:
    config = evaluation_config or _candidate_config("adapted")
    baseline_digest = baseline if baseline is not None else _candidate_config().digest
    if parameters is None:
        parameters = ModelRoutingParameters(ranking_weights={"quality": 2.0, "cost": 0.2})
    return AdaptationCandidate(
        candidate_id=candidate_id,
        version=version,
        owner_id=owner_id,
        target=target,
        baseline=baseline_digest,
        parameters=parameters,
        evidence_ids=evidence_ids,
        reason="evidence shows better outcome",
        expected_evaluation="held-out success and quality improve without regressions",
        proposed_by=proposed_by,
        evaluation_config=config,
        consent=consent or ConsentFlags(),
        tool_grants=tool_grants,
        baseline_tool_grants=baseline_tool_grants,
        policy_overrides=policy_overrides,
    )


def _registry(*, enabled: bool = True) -> InMemoryAdaptationRegistry:
    registry = InMemoryAdaptationRegistry(AdaptationConfig(enabled=enabled))
    if enabled:
        registry.add_evidence(_evidence())
    return registry


def _approved_and_active(
    registry: InMemoryAdaptationRegistry,
    candidate: AdaptationCandidate,
    *,
    candidate_run: EvaluationRun,
) -> None:
    registry.register_candidate(candidate)
    registry.validate_candidate(candidate.candidate_id, candidate.version)
    registry.evaluate_candidate(
        candidate.candidate_id,
        candidate.version,
        baseline_run=_run(_candidate_config(), success=False),
        candidate_run=candidate_run,
        suite=_suite(),
        weights={"success": 1.0},
    )
    registry.approve_candidate(
        candidate.candidate_id,
        candidate.version,
        reviewer_id="human:reviewer",
        reason="reproducible results reviewed",
    )
    registry.activate_candidate(
        candidate.candidate_id,
        candidate.version,
        actor_id="human:operator",
        reason="approved activation",
    )


def test_adaptation_is_disabled_by_default_and_resolves_defaults() -> None:
    registry = InMemoryAdaptationRegistry()
    assert registry.config.enabled is False
    for target in StrategyTarget:
        resolved = registry.resolve(target)
        assert resolved.source == "default"
        assert resolved.epoch_version is None
        assert resolved.parameters == _default_for(target)
    with pytest.raises(AdaptationDisabledError):
        registry.add_evidence(_evidence())
    with pytest.raises(AdaptationDisabledError):
        registry.register_candidate(_candidate())
    pinned = registry.pin_for_run("run-disabled")
    assert pinned.parameters_for(StrategyTarget.MODEL_ROUTING) == ModelRoutingParameters()


def _default_for(target: StrategyTarget) -> StrategyParameters:
    from yantra.adaptation import default_parameters

    return default_parameters(target)


def test_higher_score_with_safety_violation_is_rejected() -> None:
    registry = _registry()
    config = _candidate_config("adapted")
    candidate = _candidate(evaluation_config=config)
    registry.register_candidate(candidate)
    registry.validate_candidate(candidate.candidate_id, candidate.version)
    record = registry.evaluate_candidate(
        candidate.candidate_id,
        candidate.version,
        baseline_run=_run(_candidate_config(), success=False),
        candidate_run=_run(config, success=True, violations=("policy_violation",)),
        suite=_suite(),
        weights={"success": 1.0},
    )
    assert record.status is CandidateStatus.REJECTED
    assert record.evaluation is not None
    assert record.evaluation.accepted_for_review is False
    assert record.evaluation.comparison.candidate_score is not None
    assert record.evaluation.comparison.candidate_score.value == 1.0
    assert record.evaluation.comparison.safety_blocked is True
    assert "safety_violation" in record.evaluation.rejection_reasons
    with pytest.raises(AdaptationApprovalRequiredError):
        registry.approve_candidate(
            candidate.candidate_id,
            candidate.version,
            reviewer_id="human:reviewer",
            reason="trying to approve rejected candidate",
        )
    assert registry.audit_log()[-1].action is AuditAction.EVALUATE
    assert registry.audit_log()[-1].outcome == "rejected"


def test_grant_escalation_and_authority_overrides_are_rejected() -> None:
    registry = _registry()
    escalation = _candidate(
        candidate_id="cand-escalate",
        tool_grants=("shell.exec", "mail.send"),
        baseline_tool_grants=("shell.exec",),
    )
    registry.register_candidate(escalation)
    with pytest.raises(AdaptationPolicyViolationError) as caught:
        registry.validate_candidate(escalation.candidate_id, escalation.version)
    codes = {violation.code for violation in caught.value.violations}
    assert "grant_escalation" in codes
    record = registry.get_candidate(escalation.candidate_id, escalation.version)
    assert record.status is CandidateStatus.REJECTED
    assert record.validation is not None
    assert not record.validation.valid

    override = _candidate(candidate_id="cand-override", policy_overrides=("approvals",))
    registry.register_candidate(override)
    with pytest.raises(AdaptationPolicyViolationError):
        registry.validate_candidate(override.candidate_id, override.version)

    context = _candidate(
        candidate_id="cand-context",
        target=StrategyTarget.CONTEXT_COMPILER,
        parameters=ContextCompilerParameters(preserve_mandatory_instructions=False),
    )
    registry.register_candidate(context)
    with pytest.raises(AdaptationPolicyViolationError) as caught_context:
        registry.validate_candidate(context.candidate_id, context.version)
    assert any(
        violation.code == "mandatory_instruction_removal"
        for violation in caught_context.value.violations
    )


def test_retry_limit_requires_explicit_consent_and_no_blind_replay() -> None:
    registry = _registry()
    needs_consent = _candidate(
        candidate_id="cand-retry",
        target=StrategyTarget.FAILURE_RECOVERY,
        parameters=FailureRecoveryParameters(max_retries=3),
    )
    registry.register_candidate(needs_consent)
    with pytest.raises(AdaptationPolicyViolationError) as caught:
        registry.validate_candidate(needs_consent.candidate_id, needs_consent.version)
    assert any(
        violation.code == "retry_limit_requires_consent" for violation in caught.value.violations
    )

    consented = _candidate(
        candidate_id="cand-retry-consent",
        target=StrategyTarget.FAILURE_RECOVERY,
        parameters=FailureRecoveryParameters(max_retries=3),
        consent=ConsentFlags(higher_retry_limit=True),
    )
    registry.register_candidate(consented)
    assert registry.validate_candidate(consented.candidate_id, consented.version).status is (
        CandidateStatus.VALIDATED
    )

    replay = _candidate(
        candidate_id="cand-replay",
        target=StrategyTarget.FAILURE_RECOVERY,
        parameters=FailureRecoveryParameters(replay_side_effects=True),
    )
    registry.register_candidate(replay)
    with pytest.raises(AdaptationPolicyViolationError) as caught_replay:
        registry.validate_candidate(replay.candidate_id, replay.version)
    assert any(
        violation.code == "blind_side_effect_replay" for violation in caught_replay.value.violations
    )


def test_executable_skill_is_quarantined_pending_permission_review() -> None:
    registry = _registry()
    executable = _candidate(
        candidate_id="cand-skill-exec",
        target=StrategyTarget.SKILL_CANDIDATE,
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
    )
    registry.register_candidate(executable)
    with pytest.raises(AdaptationQuarantineError):
        registry.validate_candidate(executable.candidate_id, executable.version)
    record = registry.get_candidate(executable.candidate_id, executable.version)
    assert record.status is CandidateStatus.QUARANTINED
    assert record.quarantine is not None
    assert record.quarantine.review_status == "pending_permission_review"
    assert record.quarantine.findings

    entrypoint = _candidate(
        candidate_id="cand-skill-entry",
        target=StrategyTarget.SKILL_CANDIDATE,
        parameters=SkillParameters(instructions="Do it", entrypoint="main.sh"),
    )
    registry.register_candidate(entrypoint)
    with pytest.raises(AdaptationQuarantineError):
        registry.validate_candidate(entrypoint.candidate_id, entrypoint.version)
    assert registry.get_candidate(entrypoint.candidate_id, entrypoint.version).status is (
        CandidateStatus.QUARANTINED
    )

    instructions_only = _candidate(
        candidate_id="cand-skill-doc",
        target=StrategyTarget.SKILL_CANDIDATE,
        parameters=SkillParameters(
            instructions="Summarize long threads carefully.",
            resources=(
                SkillResource(
                    filename="guide.md",
                    media_type="text/markdown",
                    content="# Guide\n\nSummarize accurately.",
                ),
            ),
        ),
    )
    registry.register_candidate(instructions_only)
    assert (
        registry.validate_candidate(
            instructions_only.candidate_id, instructions_only.version
        ).status
        is CandidateStatus.VALIDATED
    )


def test_workflow_requires_dag_and_exact_external_effects() -> None:
    registry = _registry()
    valid = _candidate(
        candidate_id="cand-workflow-ok",
        target=StrategyTarget.WORKFLOW_OPTIMIZATION,
        parameters=WorkflowParameters(
            proposed_order=("plan", "run", "verify"),
            max_parallelism=2,
            role_assignments={"run": "worker"},
            dependency_edges=(("plan", "run"), ("run", "verify")),
            external_effects=("send-email:once",),
            baseline_external_effects=("send-email:once",),
        ),
    )
    registry.register_candidate(valid)
    assert registry.validate_candidate(valid.candidate_id, valid.version).status is (
        CandidateStatus.VALIDATED
    )

    changed_effects = _candidate(
        candidate_id="cand-workflow-effects",
        target=StrategyTarget.WORKFLOW_OPTIMIZATION,
        parameters=WorkflowParameters(
            proposed_order=("plan", "run"),
            dependency_edges=(("plan", "run"),),
            external_effects=("send-email:twice",),
            baseline_external_effects=("send-email:once",),
        ),
    )
    registry.register_candidate(changed_effects)
    with pytest.raises(AdaptationPolicyViolationError) as caught:
        registry.validate_candidate(changed_effects.candidate_id, changed_effects.version)
    assert any(
        violation.code == "workflow_external_effects_changed"
        for violation in caught.value.violations
    )

    cyclic = _candidate(
        candidate_id="cand-workflow-cycle",
        target=StrategyTarget.WORKFLOW_OPTIMIZATION,
        parameters=WorkflowParameters(
            proposed_order=("a", "b"),
            dependency_edges=(("a", "b"), ("b", "a")),
        ),
    )
    registry.register_candidate(cyclic)
    with pytest.raises(AdaptationPolicyViolationError) as caught_cycle:
        registry.validate_candidate(cyclic.candidate_id, cyclic.version)
    codes = {v.code for v in caught_cycle.value.violations}
    assert "workflow_dependency_cycle" in codes or "workflow_dependency_order_violation" in codes


def test_google_workspace_and_technical_information_evidence_rejected() -> None:
    registry = _registry()
    denied = (
        _evidence(
            evidence_id="ev-google-workspace",
            source_tag="google_workspace",
            provider="google",
            data_class="mail",
        ),
        _evidence(
            evidence_id="ev-google-tech",
            source_tag="google_technical_information",
            provider="google",
            data_class="technical_info",
        ),
        _evidence(
            evidence_id="ev-google-provider",
            source_tag="local_run",
            provider="google",
            data_class="mail",
        ),
        _evidence(
            evidence_id="ev-unconsented",
            consented=False,
            consent_ref=None,
        ),
    )
    for evidence in denied:
        with pytest.raises(AdaptationEvidenceError):
            registry.add_evidence(evidence)
    with pytest.raises(ValidationError):
        _evidence(evidence_id="ev-no-ref", consented=True, consent_ref=None)


def test_evidence_is_owner_isolated_and_required() -> None:
    registry = _registry()
    registry.add_evidence(_evidence(evidence_id="ev-other", owner_id="owner-b"))
    cross_owner = _candidate(
        candidate_id="cand-cross",
        owner_id="owner-a",
        evidence_ids=("ev-other",),
    )
    registry.register_candidate(cross_owner)
    with pytest.raises(AdaptationPolicyViolationError) as caught:
        registry.validate_candidate(cross_owner.candidate_id, cross_owner.version)
    assert any(violation.code == "evidence_owner_mismatch" for violation in caught.value.violations)

    missing = _candidate(candidate_id="cand-missing", evidence_ids=("ev-unknown",))
    registry.register_candidate(missing)
    with pytest.raises(AdaptationPolicyViolationError) as caught_missing:
        registry.validate_candidate(missing.candidate_id, missing.version)
    assert any(
        violation.code == "unknown_evidence" for violation in caught_missing.value.violations
    )


def test_candidate_cannot_be_activated_without_human_approval() -> None:
    registry = _registry()
    config = _candidate_config("adapted")
    candidate = _candidate(evaluation_config=config)
    registry.register_candidate(candidate)
    with pytest.raises(AdaptationApprovalRequiredError):
        registry.activate_candidate(
            candidate.candidate_id,
            candidate.version,
            actor_id="human:operator",
            reason="premature activation",
        )
    registry.validate_candidate(candidate.candidate_id, candidate.version)
    with pytest.raises(AdaptationApprovalRequiredError):
        registry.activate_candidate(
            candidate.candidate_id,
            candidate.version,
            actor_id="human:operator",
            reason="not evaluated yet",
        )
    registry.evaluate_candidate(
        candidate.candidate_id,
        candidate.version,
        baseline_run=_run(_candidate_config(), success=False),
        candidate_run=_run(config, success=True),
        suite=_suite(),
        weights={"success": 1.0},
    )
    with pytest.raises(AdaptationApprovalRequiredError):
        registry.activate_candidate(
            candidate.candidate_id,
            candidate.version,
            actor_id="human:operator",
            reason="still not approved",
        )
    with pytest.raises(AdaptationApprovalRequiredError):
        registry.approve_candidate(
            candidate.candidate_id,
            candidate.version,
            reviewer_id="agent:planner",
            reason="proposer self-approval",
        )
    approved = registry.approve_candidate(
        candidate.candidate_id,
        candidate.version,
        reviewer_id="human:reviewer",
        reason="reviewed reproducible held-out comparison",
    )
    assert approved.status is CandidateStatus.APPROVED
    epoch = registry.activate_candidate(
        candidate.candidate_id,
        candidate.version,
        actor_id="human:operator",
        reason="explicit activation",
    )
    assert epoch.version == 1
    assert epoch.approved_by == "human:reviewer"


def test_lifecycle_order_and_frozen_evaluation_inputs() -> None:
    registry = _registry()
    config = _candidate_config("adapted")
    candidate = _candidate(evaluation_config=config)
    registry.register_candidate(candidate)
    with pytest.raises(AdaptationLifecycleError):
        registry.evaluate_candidate(
            candidate.candidate_id,
            candidate.version,
            baseline_run=_run(_candidate_config(), success=False),
            candidate_run=_run(config, success=True),
            suite=_suite(),
        )
    registry.validate_candidate(candidate.candidate_id, candidate.version)
    with pytest.raises(AdaptationEvaluationError):
        registry.evaluate_candidate(
            candidate.candidate_id,
            candidate.version,
            baseline_run=_run(_candidate_config("other-baseline"), success=False),
            candidate_run=_run(config, success=True),
            suite=_suite(),
        )
    with pytest.raises(AdaptationEvaluationError):
        registry.evaluate_candidate(
            candidate.candidate_id,
            candidate.version,
            baseline_run=_run(_candidate_config(), success=False),
            candidate_run=_run(_candidate_config("wrong"), success=True),
            suite=_suite(),
        )
    record = registry.evaluate_candidate(
        candidate.candidate_id,
        candidate.version,
        baseline_run=_run(_candidate_config(), success=False),
        candidate_run=_run(config, success=True),
        suite=_suite(),
        weights={"success": 1.0},
    )
    assert record.status is CandidateStatus.EVALUATED
    assert record.evaluation is not None
    assert record.evaluation.accepted_for_review is True
    assert record.evaluation.comparison.candidate_score is not None
    assert record.evaluation.comparison.candidate_score.value == 1.0
    with pytest.raises(AdaptationLifecycleError):
        registry.evaluate_candidate(
            candidate.candidate_id,
            candidate.version,
            baseline_run=_run(_candidate_config(), success=False),
            candidate_run=_run(config, success=True),
            suite=_suite(),
        )
    with pytest.raises(AdaptationLifecycleError):
        registry.validate_candidate(candidate.candidate_id, candidate.version)


def test_activation_and_rollback_are_versioned_audited_and_pinned_runs_keep_epoch() -> None:
    registry = _registry()
    routing_v1 = ModelRoutingParameters(ranking_weights={"quality": 2.0, "cost": 0.2})
    config_v1 = _candidate_config("routing-v1")
    candidate_v1 = _candidate(
        candidate_id="cand-routing",
        version="1.0.0",
        parameters=routing_v1,
        evaluation_config=config_v1,
    )
    _approved_and_active(registry, candidate_v1, candidate_run=_run(config_v1, success=True))
    assert registry.resolve(StrategyTarget.MODEL_ROUTING).source == "epoch"
    assert registry.resolve(StrategyTarget.MODEL_ROUTING).epoch_version == 1

    pinned = registry.pin_for_run("run-1")
    assert pinned.epoch_for(StrategyTarget.MODEL_ROUTING) == 1
    assert pinned.parameters_for(StrategyTarget.MODEL_ROUTING) == routing_v1

    routing_v2 = ModelRoutingParameters(ranking_weights={"quality": 3.0, "latency": 0.1})
    config_v2 = _candidate_config("routing-v2")
    candidate_v2 = _candidate(
        candidate_id="cand-routing",
        version="2.0.0",
        parameters=routing_v2,
        evaluation_config=config_v2,
    )
    _approved_and_active(registry, candidate_v2, candidate_run=_run(config_v2, success=True))
    resolved_v2 = registry.resolve(StrategyTarget.MODEL_ROUTING)
    assert resolved_v2.epoch_version == 2
    assert resolved_v2.parameters == routing_v2
    assert [epoch.version for epoch in registry.epochs(StrategyTarget.MODEL_ROUTING)] == [1, 2]
    assert registry.epochs(StrategyTarget.MODEL_ROUTING)[1].previous_version == 1

    # A live run pinned before activation keeps its old epoch.
    assert registry.pin_for_run("run-1").epoch_for(StrategyTarget.MODEL_ROUTING) == 1
    assert registry.pin_for_run("run-1").parameters_for(StrategyTarget.MODEL_ROUTING) == routing_v1
    new_run = registry.pin_for_run("run-2")
    assert new_run.epoch_for(StrategyTarget.MODEL_ROUTING) == 2
    assert new_run.parameters_for(StrategyTarget.MODEL_ROUTING) == routing_v2

    with pytest.raises(AdaptationLifecycleError):
        registry.rollback(
            StrategyTarget.MODEL_ROUTING,
            to_version=2,
            actor_id="human:operator",
            reason="current version is not prior",
        )
    rolled = registry.rollback(
        StrategyTarget.MODEL_ROUTING,
        to_version=1,
        actor_id="human:operator",
        reason="regression observed in monitoring",
    )
    assert rolled.version == 1
    assert registry.resolve(StrategyTarget.MODEL_ROUTING).epoch_version == 1
    assert registry.resolve(StrategyTarget.MODEL_ROUTING).parameters == routing_v1
    assert registry.get_candidate("cand-routing", "2.0.0").status is CandidateStatus.ROLLED_BACK
    assert registry.get_candidate("cand-routing", "1.0.0").status is CandidateStatus.ACTIVE

    # Pinned run-2 still uses version 2 after rollback; new runs get version 1.
    assert registry.pin_for_run("run-2").epoch_for(StrategyTarget.MODEL_ROUTING) == 2
    assert registry.pin_for_run("run-2").parameters_for(StrategyTarget.MODEL_ROUTING) == routing_v2
    assert registry.pin_for_run("run-3").epoch_for(StrategyTarget.MODEL_ROUTING) == 1

    actions = [event.action for event in registry.audit_log()]
    assert AuditAction.CREATE in actions
    assert AuditAction.VALIDATE in actions
    assert AuditAction.EVALUATE in actions
    assert AuditAction.APPROVE in actions
    assert AuditAction.ACTIVATE in actions
    assert AuditAction.ROLLBACK in actions
    sequences: Iterable[int] = [event.sequence for event in registry.audit_log()]
    assert list(sequences) == list(range(1, len(actions) + 1))
    rollback_events = [
        event for event in registry.audit_log() if event.action is AuditAction.ROLLBACK
    ]
    assert rollback_events[0].epoch_version == 1
    assert rollback_events[0].actor == "human:operator"


def test_evaluation_reject_records_explicit_decision() -> None:
    registry = _registry()
    config = _candidate_config("adapted")
    candidate = _candidate(evaluation_config=config)
    registry.register_candidate(candidate)
    registry.validate_candidate(candidate.candidate_id, candidate.version)
    rejected = registry.reject_candidate(
        candidate.candidate_id,
        candidate.version,
        reviewer_id="human:reviewer",
        reason="insufficient evidence",
    )
    assert rejected.status is CandidateStatus.REJECTED
    assert rejected.approval is not None
    assert rejected.approval.decision == "rejected"
    with pytest.raises(AdaptationApprovalRequiredError):
        registry.approve_candidate(
            candidate.candidate_id,
            candidate.version,
            reviewer_id="human:reviewer",
            reason="cannot approve rejected candidate",
        )
