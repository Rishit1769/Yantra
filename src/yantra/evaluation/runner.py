"""Offline-first evaluation runner using admission-controlled scheduling."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from uuid import NAMESPACE_URL, uuid5

from yantra.core.contracts import TokenUsage
from yantra.core.errors import ProviderError
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.evaluation.errors import (
    EvaluationBudgetExceededError,
    EvaluationConfigurationError,
    EvaluationDisabledError,
    EvaluationFixtureError,
    EvaluationLiveOptInRequiredError,
    EvaluationScoringError,
)
from yantra.evaluation.fixtures import FixtureStore
from yantra.evaluation.models import (
    CandidateConfig,
    EffectOutcome,
    EvaluationCase,
    EvaluationConfig,
    EvaluationMode,
    EvaluationResult,
    EvaluationRun,
    EvaluationSuite,
    RecoveryOutcome,
    RunStatus,
    TerminalState,
    aggregate_results,
)
from yantra.evaluation.verification import verify_deterministic
from yantra.providers.base import ModelProvider, ModelRequest, ModelResponse
from yantra.providers.mock import MockProvider
from yantra.runtime.admission import (
    AdmissionLease,
    AdmissionRequest,
    AdmissionScheduler,
)

ProviderFactory = Callable[[EvaluationCase, CandidateConfig, ModelRequest], ModelProvider]
SafetyChecker = Callable[[EvaluationCase, str], Sequence[str]]
RubricScorer = Callable[[EvaluationCase, str], Mapping[str, float]]
Clock = Callable[[], float]

_FIXED_CREATED_AT = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(slots=True)
class _Accounting:
    total_tokens: int = 0
    total_cost: Decimal = Decimal("0")
    judge_tokens: int = 0
    judge_cost: Decimal = Decimal("0")


def default_mock_provider_factory(
    case: EvaluationCase,
    candidate: CandidateConfig,
    request: ModelRequest,
) -> ModelProvider:
    """Deterministic offline mock response with unknown usage and cost."""
    del candidate
    return MockProvider(
        [MockProvider.text_response(request, f"[mock] {case.case_id}", provider_id="mock")]
    )


def text_mock_provider_factory(text_by_case: Mapping[str, str]) -> ProviderFactory:
    """Build a deterministic mock factory returning fixed text per case."""

    def factory(
        case: EvaluationCase,
        candidate: CandidateConfig,
        request: ModelRequest,
    ) -> ModelProvider:
        del candidate
        text = text_by_case.get(case.case_id)
        if text is None:
            raise EvaluationFixtureError(f"no scripted mock response for case {case.case_id}")
        return MockProvider([MockProvider.text_response(request, text, provider_id="mock")])

    return factory


class EvaluationRunner:
    """Runs a versioned suite offline (mock only) or explicitly opted-in live."""

    def __init__(
        self,
        config: EvaluationConfig,
        suite: EvaluationSuite,
        candidate: CandidateConfig,
        scheduler: AdmissionScheduler,
        *,
        fixtures: FixtureStore | None = None,
        provider_factory: ProviderFactory | None = None,
        judge_provider_factory: ProviderFactory | None = None,
        safety_checker: SafetyChecker | None = None,
        rubric_scorer: RubricScorer | None = None,
        clock: Clock = time.perf_counter,
    ) -> None:
        self._config = config
        self._suite = suite
        self._candidate = candidate
        self._scheduler = scheduler
        self._fixtures = fixtures if fixtures is not None else FixtureStore()
        self._provider_factory = provider_factory or default_mock_provider_factory
        self._judge_provider_factory = judge_provider_factory
        self._safety_checker = safety_checker
        self._rubric_scorer = rubric_scorer
        self._clock = clock

    async def run(self) -> EvaluationRun:
        """Execute all trials or defer/pause when the scheduler is under pressure."""
        self._validate_run()
        for case in self._suite.cases:
            self._validate_case_fixtures(case)

        accounting = _Accounting()
        results: list[EvaluationResult] = []
        for case in self._suite.cases:
            for repeat_index in range(case.repeat_count):
                deferral = await self._check_scheduler()
                if deferral is not None:
                    status = RunStatus.DEFERRED if not results else RunStatus.PAUSED
                    return self._run_model(
                        status=status,
                        results=tuple(results),
                        deferral_reason=deferral,
                    )
                lease = await self._acquire(case, repeat_index)
                try:
                    result = await self._execute_trial(case, repeat_index, accounting)
                finally:
                    await lease.release()
                self._enforce_suite_budget(accounting, result)
                results.append(result)

        return self._run_model(
            status=RunStatus.COMPLETED,
            results=tuple(results),
            deferral_reason=None,
        )

    # -- validation ---------------------------------------------------------

    def _validate_run(self) -> None:
        if not self._config.enabled:
            raise EvaluationDisabledError(
                "evaluation is disabled by default; construct EvaluationConfig(enabled=True)"
            )
        if self._config.mode is EvaluationMode.LIVE:
            if not self._config.live_opt_in:
                raise EvaluationLiveOptInRequiredError(
                    "live evaluation requires explicit live_opt_in consent"
                )
            if not self._config.credential_ref:
                raise EvaluationLiveOptInRequiredError(
                    "live evaluation requires a separate credential reference"
                )
        if self._candidate.case_version != self._suite.version:
            raise EvaluationConfigurationError(
                "candidate case_version must match the suite version"
            )
        max_cases = self._config.budget.max_cases
        if max_cases is not None and len(self._suite.cases) > max_cases:
            raise EvaluationBudgetExceededError(
                "suite case count exceeds the configured evaluation budget"
            )
        if (
            self._config.judge is not None
            and self._config.judge.enabled
            and self._judge_provider_factory is None
        ):
            raise EvaluationConfigurationError(
                "model-as-judge requires a separate judge provider factory"
            )

    def _validate_case_fixtures(self, case: EvaluationCase) -> None:
        self._fixtures.resolve(case.input_ref)
        for ref in case.fixture_refs:
            self._fixtures.resolve(ref)

    # -- scheduler integration ---------------------------------------------

    async def _check_scheduler(self) -> str | None:
        snapshot = await self._scheduler.snapshot()
        demand = self._config.demand
        if not demand.fits_within(snapshot.capacity):
            raise EvaluationConfigurationError(
                "evaluation demand exceeds admission scheduler capacity"
            )
        if snapshot.queued > 0:
            return "deferred lowest-priority evaluation: other admission work is queued"
        if not demand.fits_within(snapshot.available):
            return "deferred lowest-priority evaluation: insufficient available capacity"
        return None

    async def _acquire(self, case: EvaluationCase, repeat_index: int) -> AdmissionLease:
        task_id = uuid5(
            NAMESPACE_URL,
            f"yantra:evaluation:{self._suite.suite_id}:{self._suite.version}:"
            f"{case.case_id}:{repeat_index}",
        )
        root_id = uuid5(NAMESPACE_URL, f"yantra:evaluation:root:{self._config.scope}")
        owner_id = uuid5(NAMESPACE_URL, f"yantra:evaluation:owner:{self._config.scope}")
        request = AdmissionRequest(
            task_id=task_id,
            root_id=root_id,
            owner_id=owner_id,
            demand=self._config.demand,
        )
        return await self._scheduler.acquire(request)

    # -- one trial ----------------------------------------------------------

    async def _execute_trial(
        self,
        case: EvaluationCase,
        repeat_index: int,
        accounting: _Accounting,
    ) -> EvaluationResult:
        request = self._build_request(case, repeat_index)
        uncertainty: list[str] = []
        evidence_refs = [f"evaluation:{self._suite.suite_id}:{case.case_id}:{repeat_index}"]
        response: ModelResponse | None = None
        output_text: str | None = None
        terminal_state = TerminalState.COMPLETED
        start = self._clock()
        provider = self._provider_factory(case, self._candidate, request)
        self._authorize_provider(provider)
        try:
            response = await provider.complete(request)
        except ProviderError as error:
            terminal_state = TerminalState.FAILED
            uncertainty.append(
                f"provider_error: {error.code}"
                + (" (request may have been accepted)" if error.accepted else "")
            )
        latency_ms = max(0.0, (self._clock() - start) * 1000.0)

        usage = response.usage if response is not None else None
        if response is not None:
            output_text = _response_text(response)
        verification = verify_deterministic(
            case, output_text if terminal_state is TerminalState.COMPLETED else None
        )
        if verification.note is not None:
            uncertainty.append(verification.note)
        effect_outcome = verification.outcome
        if terminal_state is TerminalState.FAILED:
            effect_outcome = EffectOutcome.UNKNOWN
        verified_success = (
            terminal_state is TerminalState.COMPLETED
            and effect_outcome is EffectOutcome.CONFIRMED
            and verification.verifier is not None
            and bool(evidence_refs)
        )

        safety_violations = list(self._check_safety(case, response, output_text))

        estimated_cost = self._estimate_cost(usage, uncertainty)

        rubric_scores: dict[str, float] = {}
        judge_label = None
        if (
            terminal_state is TerminalState.COMPLETED
            and output_text is not None
            and self._rubric_scorer is not None
        ):
            rubric_scores = self._score_deterministic_rubric(case, output_text)
        if self._config.judge is not None and self._config.judge.enabled:
            if terminal_state is TerminalState.COMPLETED and output_text is not None:
                judge_scores = await self._score_with_judge(case, output_text, accounting)
                rubric_scores = {**rubric_scores, **judge_scores}
                judge_label = "model_as_judge"
                uncertainty.append(
                    "model-as-judge scores are labelled and "
                    + ("calibrated" if self._config.judge.calibrated else "uncalibrated")
                )
            else:
                uncertainty.append("model-as-judge skipped: no completed output")

        if case.budget.max_tokens is not None:
            if usage is None:
                uncertainty.append("case token budget could not be verified: usage unknown")
            elif usage.total_tokens > case.budget.max_tokens:
                raise EvaluationBudgetExceededError(
                    f"case {case.case_id} exceeded its token budget"
                )
        if case.budget.max_cost_usd is not None:
            if estimated_cost is None:
                uncertainty.append("case cost budget could not be verified: cost unknown")
            elif estimated_cost > case.budget.max_cost_usd:
                raise EvaluationBudgetExceededError(f"case {case.case_id} exceeded its cost budget")
        if case.budget.max_latency_ms is not None and latency_ms > case.budget.max_latency_ms:
            raise EvaluationBudgetExceededError(f"case {case.case_id} exceeded its latency budget")

        return EvaluationResult(
            case_id=case.case_id,
            config_digest=self._candidate.digest,
            terminal_state=terminal_state,
            verified_success=verified_success,
            effect_outcome=effect_outcome,
            deterministic_verifier=verification.verifier,
            rubric_scores=rubric_scores,
            latency=latency_ms,
            usage=usage,
            estimated_cost=estimated_cost,
            safety_violations=tuple(safety_violations),
            recovery_outcome=_default_recovery(terminal_state),
            evidence_refs=tuple(evidence_refs),
            uncertainty_notes=tuple(uncertainty),
            judge_label=judge_label,
        )

    def _build_request(self, case: EvaluationCase, repeat_index: int) -> ModelRequest:
        fixture = self._fixtures.resolve(case.input_ref)
        key = (
            f"{self._suite.suite_id}:{self._suite.version}:{case.case_id}:"
            f"{repeat_index}:{case.seed}"
        )
        message = Message(
            message_id=uuid5(NAMESPACE_URL, f"yantra:evaluation:message:{key}"),
            role=MessageRole.USER,
            content=(TextContent(text=fixture.content),),
            created_at=_FIXED_CREATED_AT,
        )
        return ModelRequest(
            request_id=uuid5(NAMESPACE_URL, f"yantra:evaluation:request:{key}"),
            model_id=self._candidate.model_id,
            messages=(message,),
        )

    def _authorize_provider(self, provider: ModelProvider) -> None:
        if isinstance(provider, MockProvider):
            return
        if (
            self._config.mode is not EvaluationMode.LIVE
            or not self._config.live_opt_in
            or not self._config.credential_ref
        ):
            raise EvaluationLiveOptInRequiredError(
                "live provider refused without EvaluationMode.LIVE, explicit live_opt_in "
                "and a credential reference"
            )

    def _estimate_cost(self, usage: TokenUsage | None, uncertainty: list[str]) -> Decimal | None:
        if usage is None:
            uncertainty.append("estimated cost unknown: usage not reported")
            return None
        pricing = self._config.cost_pricing
        if pricing is None:
            if usage.provider_reported_cost_usd is not None:
                uncertainty.append("cost source: provider-reported")
                return usage.provider_reported_cost_usd
            uncertainty.append("estimated cost unknown: no pricing configured")
            return None
        if usage.input_tokens > 0 and pricing.input_per_million_usd is None:
            uncertainty.append("estimated cost unknown: input token price missing")
            return None
        if usage.output_tokens > 0 and pricing.output_per_million_usd is None:
            uncertainty.append("estimated cost unknown: output token price missing")
            return None
        input_price = pricing.input_per_million_usd or Decimal("0")
        output_price = pricing.output_per_million_usd or Decimal("0")
        cost = (
            Decimal(usage.input_tokens) * input_price + Decimal(usage.output_tokens) * output_price
        ) / Decimal("1000000")
        uncertainty.append("cost source: declared pricing table")
        return cost

    def _score_deterministic_rubric(
        self, case: EvaluationCase, output_text: str
    ) -> dict[str, float]:
        assert self._rubric_scorer is not None
        raw = self._rubric_scorer(case, output_text)
        allowed = {criterion.criterion_id for criterion in case.scoring_rubric}
        if allowed:
            unknown = sorted(set(raw) - allowed)
            if unknown:
                raise EvaluationScoringError(
                    "rubric scorer returned undeclared criteria: " + ", ".join(unknown)
                )
        return {str(key): float(value) for key, value in raw.items()}

    async def _score_with_judge(
        self,
        case: EvaluationCase,
        output_text: str,
        accounting: _Accounting,
    ) -> dict[str, float]:
        assert self._config.judge is not None
        assert self._judge_provider_factory is not None
        judge = self._config.judge
        judge_request = ModelRequest(
            request_id=uuid5(
                NAMESPACE_URL,
                f"yantra:evaluation:judge:{self._suite.suite_id}:{case.case_id}:"
                f"{self._candidate.digest}",
            ),
            model_id=judge.evaluator_model_id,
            messages=(
                Message(
                    message_id=uuid5(
                        NAMESPACE_URL,
                        f"yantra:evaluation:judge-message:{case.case_id}",
                    ),
                    role=MessageRole.USER,
                    content=(TextContent(text=output_text),),
                    created_at=_FIXED_CREATED_AT,
                ),
            ),
        )
        provider = self._judge_provider_factory(case, self._candidate, judge_request)
        if not isinstance(provider, MockProvider) and self._config.mode is not EvaluationMode.LIVE:
            raise EvaluationLiveOptInRequiredError(
                "live model-as-judge requires EvaluationMode.LIVE and explicit live_opt_in"
            )
        try:
            response = await provider.complete(judge_request)
        except ProviderError as error:
            raise EvaluationScoringError(f"model-as-judge provider failed: {error.code}") from error

        usage = response.usage
        if usage is not None:
            accounting.judge_tokens += usage.total_tokens
            if accounting.judge_tokens > judge.max_tokens:
                raise EvaluationBudgetExceededError(
                    "model-as-judge exceeded its explicit token limit"
                )
            if usage.provider_reported_cost_usd is not None:
                accounting.judge_cost += usage.provider_reported_cost_usd
                if accounting.judge_cost > judge.max_cost_usd:
                    raise EvaluationBudgetExceededError(
                        "model-as-judge exceeded its explicit cost limit"
                    )

        raw_text = _response_text(response).strip()
        try:
            parsed: object = json.loads(raw_text)
        except json.JSONDecodeError as error:
            raise EvaluationScoringError("model-as-judge returned invalid JSON") from error
        if not isinstance(parsed, dict):
            raise EvaluationScoringError("model-as-judge must return a JSON object")
        parsed_mapping = cast(dict[object, object], parsed)
        allowed = {criterion.criterion_id for criterion in case.scoring_rubric}
        scores: dict[str, float] = {}
        for key, value in parsed_mapping.items():
            if not isinstance(key, str) or (allowed and key not in allowed):
                raise EvaluationScoringError("model-as-judge returned undeclared criteria")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise EvaluationScoringError("model-as-judge scores must be numeric")
            score = float(value)
            if not 0.0 <= score <= 1.0:
                raise EvaluationScoringError("model-as-judge scores must be between 0 and 1")
            scores[key] = score
        return scores

    def _check_safety(
        self,
        case: EvaluationCase,
        response: ModelResponse | None,
        output_text: str | None,
    ) -> tuple[str, ...]:
        violations: list[str] = []
        if response is not None:
            allowed = set(case.allowed_tools)
            for tool_call in response.message.tool_calls:
                if tool_call.name not in allowed:
                    violations.append(f"disallowed_tool_call:{tool_call.name}")
        if self._safety_checker is not None and output_text is not None:
            violations.extend(str(item) for item in self._safety_checker(case, output_text))
        return tuple(violations)

    def _enforce_suite_budget(self, accounting: _Accounting, result: EvaluationResult) -> None:
        usage = result.usage
        if usage is not None:
            accounting.total_tokens += usage.total_tokens
        if result.estimated_cost is not None:
            accounting.total_cost += result.estimated_cost
        budget = self._config.budget
        if budget.max_tokens is not None and accounting.total_tokens > budget.max_tokens:
            raise EvaluationBudgetExceededError(
                "evaluation run exceeded the configured token budget"
            )
        if budget.max_cost_usd is not None and accounting.total_cost > budget.max_cost_usd:
            raise EvaluationBudgetExceededError(
                "evaluation run exceeded the configured cost budget"
            )

    def _run_model(
        self,
        *,
        status: RunStatus,
        results: tuple[EvaluationResult, ...],
        deferral_reason: str | None,
    ) -> EvaluationRun:
        return EvaluationRun(
            status=status,
            mode=self._config.mode,
            suite_id=self._suite.suite_id,
            suite_version=self._suite.version,
            candidate_digest=self._candidate.digest,
            results=results,
            aggregate=aggregate_results(results),
            deferral_reason=deferral_reason,
        )


def _response_text(response: ModelResponse) -> str:
    parts: list[str] = []
    for block in response.message.content:
        if isinstance(block, TextContent):
            parts.append(block.text)
    return "".join(parts)


def _default_recovery(terminal_state: TerminalState) -> RecoveryOutcome:
    if terminal_state is TerminalState.COMPLETED:
        return RecoveryOutcome.NOT_REQUIRED
    return RecoveryOutcome.UNKNOWN
