FORCE-Task: T-F17
FORCE-Domain: evaluation

# Goal
Repository: /Users/rishitsingh/Coding /Yantra (path has a space). Implement YANTRA v1 F17 Evaluation as a new package `src/yantra/evaluation/`. Spec: dream_build.md 24.2-24.4.1 (lines 4110-4163). Read those lines first. Do not edit dream_build.md.

# Decisions
- Use frozen, extra-forbid Pydantic v2 models that match the spec contracts:
  - EvaluationCase { case_id, suite_version, input_ref, allowed_tools, fixture_refs, success_criteria, scoring_rubric, budget, repeat_count, seed?, environment metadata, holdout flag }
  - EvaluationResult { case_id, config_digest, terminal_state, verified_success, rubric_scores, latency, usage?, estimated_cost?, safety_violations, recovery_outcome, evidence_refs, uncertainty_notes }
  - EvaluationSuite (versioned) and a frozen CandidateConfig whose digest is a sha256 of canonical JSON covering model/strategy/skill/tool config, provider/model version where known, adapter version and case version.
- Missing usage or cost stays None (unknown) and is never coerced to 0. Report unknowns explicitly in aggregates.
- verified_success is true only with deterministic verifier evidence. A failed or ambiguous (outcome-unknown) effect can never be graded as confirmed success; enforce this with a model validator.
- Runner:
  - Evaluation is disabled by default. Running requires an explicit EvaluationConfig with enabled=True, a suite, a budget and a scope.
  - Live inference requires `live_opt_in=True` plus a separate credential reference. Otherwise only offline mock providers are allowed (use src/yantra/providers/mock.py MockProvider), and a live provider is refused with a typed error.
  - Model-as-judge is optional, labelled, and needs explicit token/cost limits.
  - Queue work through the existing AdmissionScheduler (src/yantra/runtime/admission.py) as deferrable, lowest-priority work. Evaluation must not modify production runs.
  - Pressure must defer or pause runs rather than fail them.
  - External writes use fixtures only.
- Metrics: success, quality (rubric), cost, latency, recovery and safety are kept separate. Any combined score must state its weights and limitations. Report sample size, distribution (min/median/p90/max) and repeated-run counts. Candidate comparison uses held-out cases with the same inputs and budgets. A candidate with safety violations is flagged as not acceptable regardless of score.
- Determinism: the offline suite with a fixed seed and mocks reproduces identical results (compare digests).
- Results are redacted. Metrics never include tokens, message bodies or personal tags; reuse existing observability redaction if present (src/yantra/observability).
- No new dependencies.

# Scope
src/yantra/evaluation/**, tests/unit/test_v1_evaluation*.py, docs/features/evaluation.md (honest status). Nothing else.

# Red first
- The offline suite reproduces identical result digests across two runs.
- A live case without opt-in is refused.
- Disabled by default.
- Unknown cost stays None and is counted as unknown.
- A failed or unknown effect can't be verified_success.
- A safety violation blocks acceptance despite a higher score.
- Admission deferral under a saturated scheduler.
- Redaction of seeded secrets in exported results.

# Checks
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q tests/unit -k evaluation && uv run pytest -q

# Reply
Files, test counts, deviations, LANE NOTES. Do not commit.
