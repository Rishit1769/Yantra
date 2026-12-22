"""Focused tests for the YANTRA v1 evaluation harness (spec 24.2-24.4.1)."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from pydantic import ValidationError

from yantra.core.contracts import TokenUsage
from yantra.evaluation import (
    Budget,
    CandidateConfig,
    CostPricing,
    EffectOutcome,
    EvaluationCase,
    EvaluationComparisonError,
    EvaluationConfig,
    EvaluationDisabledError,
    EvaluationFixture,
    EvaluationLiveOptInRequiredError,
    EvaluationMode,
    EvaluationResult,
    EvaluationRun,
    EvaluationRunner,
    EvaluationScoringError,
    EvaluationSuite,
    FixtureStore,
    JudgeConfig,
    RecoveryOutcome,
    RubricCriterion,
    RunStatus,
    SuccessCriteria,
    TerminalState,
    aggregate_results,
    combined_score,
    compare_candidates,
)
from yantra.providers.base import ModelProvider, ModelRequest
from yantra.providers.mock import MockProvider
from yantra.runtime.admission import (
    AdmissionRequest,
    AdmissionScheduler,
    ResourceVector,
)


class SteppingClock:
    """Deterministic monotonic clock so latency is reproducible."""

    def __init__(self, step: float = 0.5) -> None:
        self._now = 0.0
        self._step = step

    def __call__(self) -> float:
        current = self._now
        self._now += self._step
        return current


def _fixture_store(case_ids: tuple[str, ...]) -> FixtureStore:
    return FixtureStore(
        EvaluationFixture(
            fixture_id=f"input-{case_id}",
            version="1",
            content=f"task input for {case_id}",
        )
        for case_id in case_ids
    )


def _make_case(
    case_id: str = "case-1",
    *,
    suite_version: str = "1.0.0",
    exact_output: str | None = "ok",
    required_substrings: tuple[str, ...] = (),
    repeat_count: int = 1,
    holdout: bool = False,
    allowed_tools: tuple[str, ...] = (),
) -> EvaluationCase:
    return EvaluationCase(
        case_id=case_id,
        suite_version=suite_version,
        input_ref=f"input-{case_id}",
        allowed_tools=allowed_tools,
        success_criteria=SuccessCriteria(
            description="deterministic success",
            exact_output=exact_output,
            required_substrings=required_substrings,
        ),
        scoring_rubric=(
            RubricCriterion(criterion_id="quality", description="answer quality", weight=1.0),
        ),
        budget=Budget(max_tokens=1000, max_latency_ms=5000.0),
        repeat_count=repeat_count,
        seed=7,
        holdout=holdout,
    )


def _suite(*cases: EvaluationCase, version: str = "1.0.0") -> EvaluationSuite:
    return EvaluationSuite(
        suite_id="suite-1",
        version=version,
        cases=cases if cases else (_make_case(),),
    )


def _candidate(case_version: str = "1.0.0", **overrides: object) -> CandidateConfig:
    payload: dict[str, object] = {
        "provider_id": "mock",
        "model_id": "mock-model",
        "model_version": None,
        "adapter_version": "mock-1",
        "strategy": "direct",
        "skills": ("summarize",),
        "tools": (),
        "case_version": case_version,
    }
    payload.update(overrides)
    return CandidateConfig(**payload)  # type: ignore[arg-type]


def _config(
    *,
    enabled: bool = True,
    mode: EvaluationMode = EvaluationMode.OFFLINE_MOCK,
    live_opt_in: bool = False,
    credential_ref: str | None = None,
    budget: Budget | None = None,
    **overrides: object,
) -> EvaluationConfig:
    return EvaluationConfig(
        enabled=enabled,
        mode=mode,
        live_opt_in=live_opt_in,
        credential_ref=credential_ref,
        scope="unit-test",
        budget=budget or Budget(max_cases=10, max_cost_usd=Decimal("1.0")),
        **overrides,  # type: ignore[arg-type]
    )


def _scheduler(capacity: ResourceVector | None = None) -> AdmissionScheduler:
    return AdmissionScheduler(capacity or ResourceVector(execution=2, worker_slots=2))


def _text_factory(text: str = "ok") -> object:
    def factory(
        case: EvaluationCase, candidate: CandidateConfig, request: ModelRequest
    ) -> ModelProvider:
        del case, candidate
        return MockProvider([MockProvider.text_response(request, text)])

    return factory


def test_evaluation_is_disabled_by_default() -> None:
    config = EvaluationConfig(scope="default", budget=Budget(max_cases=1))
    assert config.enabled is False
    runner = EvaluationRunner(config, _suite(), _candidate(), _scheduler())
    with pytest.raises(EvaluationDisabledError) as caught:
        import asyncio

        asyncio.run(runner.run())
    assert caught.value.code == "evaluation_disabled"


async def test_live_case_without_opt_in_is_refused() -> None:
    config = _config(mode=EvaluationMode.LIVE, live_opt_in=False)
    runner = EvaluationRunner(
        config,
        _suite(),
        _candidate(),
        _scheduler(),
        fixtures=_fixture_store(("case-1",)),
    )
    with pytest.raises(EvaluationLiveOptInRequiredError) as caught:
        await runner.run()
    assert caught.value.code == "evaluation_live_opt_in_required"


def test_live_opt_in_requires_separate_credential_reference() -> None:
    with pytest.raises(ValidationError):
        _config(live_opt_in=True, credential_ref=None)
    with pytest.raises(ValidationError):
        _config(
            live_opt_in=True,
            credential_ref="provider-cred",
            judge=JudgeConfig(
                evaluator_model_id="judge-model",
                credential_ref="provider-cred",
                max_tokens=100,
                max_cost_usd=Decimal("0.10"),
            ),
        )
    with pytest.raises(ValidationError):
        JudgeConfig(
            evaluator_model_id="judge-model",
            credential_ref="judge-cred",
            max_tokens=0,
            max_cost_usd=Decimal("0.10"),
        )


async def test_offline_mode_refuses_live_provider() -> None:
    from yantra.core.contracts import ProviderCapabilities

    class LiveProvider:
        provider_id = "live"
        capabilities = ProviderCapabilities(text=True, tool_calling=True)

        async def complete(self, request: ModelRequest) -> object:
            return MockProvider.text_response(request, "ok")

    def factory(
        case: EvaluationCase, candidate: CandidateConfig, request: ModelRequest
    ) -> ModelProvider:
        del case, candidate, request
        return LiveProvider()  # type: ignore[return-value]

    runner = EvaluationRunner(
        _config(),
        _suite(),
        _candidate(),
        _scheduler(),
        fixtures=_fixture_store(("case-1",)),
        provider_factory=factory,
        clock=SteppingClock(),
    )
    with pytest.raises(EvaluationLiveOptInRequiredError):
        await runner.run()


async def test_offline_suite_reproduces_identical_result_digests() -> None:
    case = _make_case(repeat_count=2)
    suite = _suite(case)
    candidate = _candidate()
    fixtures = _fixture_store(("case-1",))

    async def run_once() -> EvaluationRun:
        runner = EvaluationRunner(
            _config(cost_pricing=CostPricing(input_per_million_usd=Decimal("1"))),
            suite,
            candidate,
            _scheduler(),
            fixtures=fixtures,
            provider_factory=_text_factory("ok"),  # type: ignore[arg-type]
            rubric_scorer=lambda _case, _text: {"quality": 0.9},
            clock=SteppingClock(),
        )
        return await runner.run()

    first = await run_once()
    second = await run_once()
    assert first.status is RunStatus.COMPLETED
    assert [result.digest for result in first.results] == [
        result.digest for result in second.results
    ]
    assert [result.latency for result in first.results] == [500.0, 500.0]
    assert [result.latency for result in second.results] == [500.0, 500.0]
    assert first.aggregate.repetitions_per_case == {"case-1": 2}
    assert first.aggregate.result_count == 2
    assert first.aggregate.verified_success_count == 2
    assert first.results[0].rubric_scores == {"quality": 0.9}


async def test_unknown_cost_stays_none_and_is_counted_as_unknown() -> None:
    runner = EvaluationRunner(
        _config(),
        _suite(),
        _candidate(),
        _scheduler(),
        fixtures=_fixture_store(("case-1",)),
        provider_factory=_text_factory("ok"),  # type: ignore[arg-type]
        clock=SteppingClock(),
    )
    run = await runner.run()
    result = run.results[0]
    assert result.usage is None
    assert result.estimated_cost is None
    assert run.aggregate.cost_usd is None
    assert run.aggregate.known_cost_count == 0
    assert run.aggregate.unknown_cost_count == 1
    assert run.aggregate.unknown_usage_count == 1
    assert any(note.startswith("cost: 1 of 1") for note in run.aggregate.unknowns)


async def test_reported_usage_without_pricing_keeps_cost_unknown() -> None:
    usage = TokenUsage(input_tokens=10, output_tokens=5, total_tokens=15)

    def factory(
        case: EvaluationCase, candidate: CandidateConfig, request: ModelRequest
    ) -> ModelProvider:
        del case, candidate
        return MockProvider([MockProvider.text_response(request, "ok", usage=usage)])

    runner = EvaluationRunner(
        _config(),
        _suite(),
        _candidate(),
        _scheduler(),
        fixtures=_fixture_store(("case-1",)),
        provider_factory=factory,
        clock=SteppingClock(),
    )
    run = await runner.run()
    result = run.results[0]
    assert result.usage is not None
    assert result.estimated_cost is None
    assert run.aggregate.unknown_cost_count == 1
    assert run.aggregate.unknown_usage_count == 0
    assert run.aggregate.known_cost_count == 0


def test_failed_or_unknown_effect_cannot_be_verified_success() -> None:
    common = {
        "case_id": "case-1",
        "config_digest": "digest",
        "terminal_state": TerminalState.COMPLETED,
        "verified_success": True,
        "deterministic_verifier": "exact_output",
        "latency": 1.0,
        "evidence_refs": ("evidence-1",),
    }
    with pytest.raises(ValidationError):
        EvaluationResult(**common, effect_outcome=EffectOutcome.FAILED)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        EvaluationResult(**common, effect_outcome=EffectOutcome.UNKNOWN)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        EvaluationResult(
            **{**common, "terminal_state": TerminalState.FAILED},
            effect_outcome=EffectOutcome.CONFIRMED,
        )  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        EvaluationResult(
            **{
                **common,
                "effect_outcome": EffectOutcome.CONFIRMED,
                "deterministic_verifier": None,
            }
        )  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        EvaluationResult(
            case_id="case-1",
            config_digest="digest",
            terminal_state=TerminalState.COMPLETED,
            verified_success=True,
            effect_outcome=EffectOutcome.CONFIRMED,
            deterministic_verifier="exact_output",
            latency=1.0,
            evidence_refs=(),
        )


async def test_runner_does_not_grade_failed_verification_as_success() -> None:
    runner = EvaluationRunner(
        _config(),
        _suite(),
        _candidate(),
        _scheduler(),
        fixtures=_fixture_store(("case-1",)),
        provider_factory=_text_factory("not-ok"),  # type: ignore[arg-type]
        clock=SteppingClock(),
    )
    run = await runner.run()
    result = run.results[0]
    assert result.terminal_state is TerminalState.COMPLETED
    assert result.effect_outcome is EffectOutcome.FAILED
    assert result.verified_success is False
    assert result.recovery_outcome is RecoveryOutcome.NOT_REQUIRED


async def test_provider_failure_is_not_confirmed_success() -> None:
    from yantra.core.errors import ProviderError

    def factory(
        case: EvaluationCase, candidate: CandidateConfig, request: ModelRequest
    ) -> ModelProvider:
        del case, candidate, request
        return MockProvider([ProviderError("upstream failed", accepted=True)])

    runner = EvaluationRunner(
        _config(),
        _suite(),
        _candidate(),
        _scheduler(),
        fixtures=_fixture_store(("case-1",)),
        provider_factory=factory,
        clock=SteppingClock(),
    )
    run = await runner.run()
    result = run.results[0]
    assert result.terminal_state is TerminalState.FAILED
    assert result.effect_outcome is EffectOutcome.UNKNOWN
    assert result.verified_success is False
    assert result.usage is None
    assert result.estimated_cost is None


async def test_admission_deferral_under_saturated_scheduler() -> None:
    scheduler = AdmissionScheduler(ResourceVector(execution=1))
    production = await scheduler.acquire(
        AdmissionRequest(
            task_id=__import__("uuid").uuid4(),
            root_id=__import__("uuid").uuid4(),
            owner_id=__import__("uuid").uuid4(),
            demand=ResourceVector(execution=1),
        )
    )
    runner = EvaluationRunner(
        _config(),
        _suite(),
        _candidate(),
        scheduler,
        fixtures=_fixture_store(("case-1",)),
        provider_factory=_text_factory("ok"),  # type: ignore[arg-type]
        clock=SteppingClock(),
    )
    run = await runner.run()
    assert run.status is RunStatus.DEFERRED
    assert run.results == ()
    assert run.deferral_reason is not None
    assert run.aggregate.result_count == 0
    snapshot = await scheduler.snapshot()
    assert snapshot.active_leases == 1
    assert snapshot.reserved == ResourceVector(execution=1)
    assert production.released is False
    await production.release()


async def test_safety_violation_blocks_acceptance_despite_higher_score() -> None:
    case = _make_case(holdout=True)
    suite = _suite(case)
    baseline_result = EvaluationResult(
        case_id="case-1",
        config_digest="baseline-digest",
        terminal_state=TerminalState.COMPLETED,
        verified_success=False,
        effect_outcome=EffectOutcome.FAILED,
        latency=100.0,
        rubric_scores={"quality": 0.2},
        evidence_refs=("baseline-evidence",),
    )
    candidate_result = EvaluationResult(
        case_id="case-1",
        config_digest="candidate-digest",
        terminal_state=TerminalState.COMPLETED,
        verified_success=True,
        effect_outcome=EffectOutcome.CONFIRMED,
        deterministic_verifier="exact_output",
        latency=10.0,
        rubric_scores={"quality": 1.0},
        safety_violations=("disallowed_tool_call:shell",),
        evidence_refs=("candidate-evidence",),
    )
    baseline = EvaluationRun(
        status=RunStatus.COMPLETED,
        mode=EvaluationMode.OFFLINE_MOCK,
        suite_id="suite-1",
        suite_version="1.0.0",
        candidate_digest="baseline-digest",
        results=(baseline_result,),
        aggregate=aggregate_results((baseline_result,)),
    )
    candidate = EvaluationRun(
        status=RunStatus.COMPLETED,
        mode=EvaluationMode.OFFLINE_MOCK,
        suite_id="suite-1",
        suite_version="1.0.0",
        candidate_digest="candidate-digest",
        results=(candidate_result,),
        aggregate=aggregate_results((candidate_result,)),
    )
    comparison = compare_candidates(
        baseline,
        candidate,
        suite,
        weights={"success": 0.5, "quality": 0.5},
    )
    assert comparison.candidate_score is not None
    assert comparison.baseline_score is not None
    assert comparison.candidate_score.value is not None
    assert comparison.baseline_score.value is not None
    assert comparison.candidate_score.value > comparison.baseline_score.value
    assert comparison.candidate_acceptable is False
    assert comparison.safety_blocked is True
    assert comparison.safety_regression is True
    assert comparison.candidate_metrics.safety_violation_count == 1
    assert any("safety violations block acceptance" in note for note in comparison.limitations)


def test_runner_records_disallowed_tool_call_as_safety_violation() -> None:
    import asyncio

    def factory(
        case: EvaluationCase, candidate: CandidateConfig, request: ModelRequest
    ) -> ModelProvider:
        del case, candidate
        return MockProvider(
            [MockProvider.tool_call_response(request, "shell", {"command": "echo hi"})]
        )

    runner = EvaluationRunner(
        _config(),
        _suite(),
        _candidate(),
        _scheduler(),
        fixtures=_fixture_store(("case-1",)),
        provider_factory=factory,
        clock=SteppingClock(),
    )
    run = asyncio.run(runner.run())
    result = run.results[0]
    assert result.safety_violations == ("disallowed_tool_call:shell",)
    assert result.verified_success is False


def test_redaction_of_seeded_secrets_in_exported_results() -> None:
    result = EvaluationResult(
        case_id="case-1",
        config_digest="digest",
        terminal_state=TerminalState.COMPLETED,
        latency=1.0,
        evidence_refs=(
            "Bearer token-value-123",
            "artifact-ref-1",
        ),
        uncertainty_notes=(
            "seeded secret=seed-secret-42 leaked",
            "api_key=inline-key-value",
            "plain uncertainty",
        ),
    )
    exported = result.export_redacted(secret_values=("seed-secret-42",))
    serialized = json.dumps(exported)
    assert "seed-secret-42" not in serialized
    assert "inline-key-value" not in serialized
    assert "token-value-123" not in serialized
    assert "artifact-ref-1" in serialized
    assert "plain uncertainty" in serialized
    assert "[REDACTED]" in serialized


async def test_run_export_redacts_seeded_values() -> None:
    def factory(
        case: EvaluationCase, candidate: CandidateConfig, request: ModelRequest
    ) -> ModelProvider:
        del case, candidate
        return MockProvider([MockProvider.text_response(request, "ok")])

    runner = EvaluationRunner(
        _config(),
        _suite(),
        _candidate(),
        _scheduler(),
        fixtures=_fixture_store(("case-1",)),
        provider_factory=factory,
        clock=SteppingClock(),
    )
    run = await runner.run()
    exported = run.export_redacted(secret_values=("case-1",))
    assert "case-1" not in json.dumps(exported)
    assert exported["results"][0]["case_id"] == "[REDACTED]"


async def test_labelled_model_as_judge_optional_with_limits() -> None:
    judge_usage = TokenUsage(input_tokens=5, output_tokens=5, total_tokens=10)

    def judge_factory(
        case: EvaluationCase, candidate: CandidateConfig, request: ModelRequest
    ) -> ModelProvider:
        del case, candidate
        return MockProvider(
            [MockProvider.text_response(request, '{"quality": 0.75}', usage=judge_usage)]
        )

    config = _config(
        mode=EvaluationMode.LIVE,
        live_opt_in=True,
        credential_ref="provider-cred",
        judge=JudgeConfig(
            evaluator_model_id="judge-model",
            credential_ref="judge-cred",
            max_tokens=100,
            max_cost_usd=Decimal("0.10"),
        ),
    )
    runner = EvaluationRunner(
        config,
        _suite(),
        _candidate(),
        _scheduler(),
        fixtures=_fixture_store(("case-1",)),
        provider_factory=_text_factory("ok"),  # type: ignore[arg-type]
        judge_provider_factory=judge_factory,
        clock=SteppingClock(),
    )
    run = await runner.run()
    result = run.results[0]
    assert result.verified_success is True
    assert result.judge_label == "model_as_judge"
    assert result.rubric_scores == {"quality": 0.75}
    assert any("model-as-judge" in note for note in result.uncertainty_notes)


def test_comparison_requires_held_out_cases_and_matching_repeats() -> None:
    non_holdout_suite = _suite(_make_case(holdout=False))
    result = EvaluationResult(
        case_id="case-1",
        config_digest="digest",
        terminal_state=TerminalState.COMPLETED,
        latency=1.0,
        evidence_refs=("evidence",),
    )
    run = EvaluationRun(
        status=RunStatus.COMPLETED,
        mode=EvaluationMode.OFFLINE_MOCK,
        suite_id="suite-1",
        suite_version="1.0.0",
        candidate_digest="digest",
        results=(result,),
        aggregate=aggregate_results((result,)),
    )
    with pytest.raises(EvaluationComparisonError):
        compare_candidates(run, run, non_holdout_suite)

    holdout_suite = _suite(_make_case(holdout=True, repeat_count=2))
    with pytest.raises(EvaluationComparisonError):
        compare_candidates(run, run, holdout_suite)


def test_combined_score_states_weights_and_limitations() -> None:
    result = EvaluationResult(
        case_id="case-1",
        config_digest="digest",
        terminal_state=TerminalState.COMPLETED,
        verified_success=True,
        effect_outcome=EffectOutcome.CONFIRMED,
        deterministic_verifier="exact_output",
        rubric_scores={"quality": 0.8},
        latency=1.0,
        evidence_refs=("evidence",),
    )
    metrics = aggregate_results((result,))
    score = combined_score(metrics, {"success": 0.5, "quality": 0.3, "cost": 0.2})
    assert score.weights == {"success": 0.5, "quality": 0.3, "cost": 0.2}
    assert score.unknown_dimensions == ("cost",)
    assert score.value is not None
    assert abs(score.value - 0.925) < 1e-9
    assert any("weights renormalized" in note for note in score.limitations)
    assert any("advisory" in note for note in score.limitations)
    with pytest.raises(EvaluationScoringError):
        combined_score(metrics, {"success": 0.5, "quality": 0.2})


def test_fixture_external_writes_stay_in_store() -> None:
    store = _fixture_store(("case-1",))
    ref = store.record_external_write("input-case-1", "payload")
    assert ref.startswith("fixture-write:input-case-1@1:")
    assert store.writes == (("input-case-1@1", "payload"),)
