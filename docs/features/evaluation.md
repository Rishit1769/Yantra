# Evaluation

## Overview
Reproducible, evidence-based evaluation of YANTRA candidates with deterministic offline mock suites and explicitly opted-in live suites. This implements the YANTRA v1 F17 evaluation contracts for spec sections 24.2-24.4.1.

## Motivation
Model, routing, strategy, skill and tool changes need comparable evidence instead of anecdotal examples. Evaluation must never leak secrets or message bodies, must not fabricate costs or outcomes, and must not disturb production runs.

## Functional requirements
1. `YANTRA-EVAL-001`: Version suites and cases; pin candidate configuration, provider/model version where known, adapter version and case version in a candidate digest.
2. `YANTRA-EVAL-002`: Record normalized outcomes, deterministic verification evidence, rubric scores, latency, usage, estimated cost, safety violations, recovery and uncertainty notes.
3. `YANTRA-EVAL-003`: Keep offline deterministic mock runs separate from live runs; live inference requires explicit `live_opt_in` and a separate credential reference.
4. `YANTRA-EVAL-004`: Report sample sizes, distributions (min/median/p90/max), repeated-run counts and explicit unknowns; compare candidates on held-out cases with identical inputs and budgets.
5. `YANTRA-EVAL-005`: Block candidate acceptance when any safety violation is present regardless of score or latency.
6. `YANTRA-EVAL-006`: Queue evaluation work as deferrable lowest-priority admission work; defer or pause under pressure without failing or modifying production leases.

## Non-functional requirements
Security: exports reuse structured-logging redaction and optional explicit secret scrubbing; results never store message bodies. Performance: per-trial admission leases; bounded budgets. Reliability: deterministic offline digests under fixed seed, mocks and an injected clock. Maintainability: frozen, extra-forbid Pydantic v2 contracts.

## Architecture
- `src/yantra/evaluation/models.py`: `EvaluationCase`, `EvaluationResult`, `EvaluationSuite`, `CandidateConfig` (canonical sha256 digest), `EvaluationConfig`, `JudgeConfig`, aggregate metrics, combined score and candidate comparison.
- `src/yantra/evaluation/verification.py`: deterministic exact-output and required-substring verifier; ambiguity yields unknown, never success.
- `src/yantra/evaluation/fixtures.py`: versioned in-memory fixtures; external writes are confined to fixture storage.
- `src/yantra/evaluation/runner.py`: `EvaluationRunner` using `AdmissionScheduler` and `MockProvider` for offline runs, optional labelled model-as-judge.
- `src/yantra/evaluation/redaction.py`: exported-payload redaction built on `yantra.observability.logging.redact_mapping`.

## Data flow
Version suite and fixtures -> explicit config check (enabled, mode, opt-in, scope, budget) -> scheduler availability check -> admission lease per trial -> mock or authorized live provider -> deterministic verification -> separated metrics and unknown accounting -> redacted export -> held-out candidate comparison.

## Interfaces
Public Python APIs are exported from `yantra.evaluation`. There is no CLI command for evaluation in this feature.

## Persistence
None. Runs return in-memory frozen models; callers may persist redacted exports.

## Configuration
`EvaluationConfig` requires `scope`, `budget` and explicit `enabled=True` (disabled by default), with `mode` defaulting to `offline_mock`. Live mode requires `live_opt_in=True` and `credential_ref`. Model-as-judge is optional and requires explicit `max_tokens` and `max_cost_usd` limits plus a separate `credential_ref`.

## Security
Offline mode accepts only `MockProvider` instances; any other provider is refused with `EvaluationLiveOptInRequiredError` unless live mode and opt-in are explicitly configured. Credential references are not resolved or logged by the harness. Results carry references and codes, not prompt or message bodies. Exported payloads are redacted for sensitive field names, bearer tokens and caller-supplied secret values.

## Error handling
Typed `EvaluationError` subclasses cover disabled evaluation, missing live opt-in, configuration mismatch, budget exceeded, missing fixtures, invalid scoring and invalid held-out comparisons. Scheduler pressure returns `RunStatus.DEFERRED` or `RunStatus.PAUSED` instead of failing.

## Observability
Metrics keep success, quality, cost, latency, recovery and safety separate. Missing usage or cost stays `None` and is counted in `unknown_usage_count`/`unknown_cost_count` and listed in `unknowns`. Any combined score reports its weights, omitted unknown dimensions and limitations.

## Testing
`tests/unit/test_v1_evaluation.py` covers disabled default, live refusal, deterministic offline digests, unknown cost accounting, failed/unknown effect grading, safety-blocked acceptance, saturated-scheduler deferral, redaction and labelled model-as-judge validation.

## Acceptance criteria
- Offline suite reproduces identical result digests with fixed mocks, seed and clock.
- Live suite or live provider cannot run without explicit opt-in and credential reference.
- Unknown costs stay `None` and are counted as unknown.
- Failed or unknown effects cannot be `verified_success`.
- Safety violations block candidate acceptance despite higher scores.
- Exported results are redacted.

## Dependencies
Runtime admission scheduler, core provider contracts, `MockProvider`, observability redaction and Pydantic v2. No new dependencies.

## Priority
P2.

## Implementation status
In Development (offline mock contracts and runner implemented and unit tested on macOS; live provider execution requires caller-supplied authorized providers and has no real adapter integration or CLI; model-as-judge is minimal and uncalibrated; no persistence or resume).

## Open questions
Initial public benchmark datasets, scoring governance and calibrated judge criteria.
