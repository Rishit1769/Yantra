# Adaptation

## Overview
Evidence-guided adaptation of the YANTRA harness without autonomous authority changes. This implements the YANTRA v1 F18 adaptation contracts for approved spec sections 25.1-25.2.1: consented, owner-isolated evidence, fixed authority-boundary validation, held-out evaluation, explicit human review, versioned activation, audit logging, rollback and per-run pinning.

Status: implemented and tested in `src/yantra/adaptation/` as an opt-in, in-memory library surface. It is not wired into runtime execution paths and performs no edits to runtime source, policy or production configuration.

## Functional requirements
1. `YANTRA-ADAPT-001`: Typed, frozen, versioned strategy targets for model routing (ranking weights/preferences), context compiler (selection weights/trimming), failure recovery (bounded retry/replan), workflow optimization (ordering/parallelism/roles) and skill candidates (instruction/resource packages).
2. `YANTRA-ADAPT-002`: Fixed authority boundaries are checked on every candidate and are never changeable: no runtime policy, account grant, isolation, approval or safety-constraint overrides; no tool/permission grant escalation; no higher retry limits without an explicit consent flag; no removal of mandatory instructions or trust labels; workflow candidates keep a valid dependency DAG and exact external effects; skill candidates reject executable content (entrypoints, scripts, code files) and are quarantined pending permission review.
3. `YANTRA-ADAPT-003`: Evidence requires explicit consent and is owner-isolated. Provider policy denies adaptation use of Google Workspace and Google Technical Information data, and disallowed private connector source tags are rejected.
4. `YANTRA-ADAPT-004`: Lifecycle `DRAFT -> VALIDATED -> EVALUATED -> APPROVED -> ACTIVE` with `REJECTED`, `ROLLED_BACK` and `QUARANTINED` states. Evaluation freezes the candidate and compares against the baseline on versioned held-out cases using `yantra.evaluation.compare_candidates`. Any safety violation rejects the candidate regardless of score.
5. `YANTRA-ADAPT-005`: Activation requires an explicit human approval record (reviewer id and reason, distinct from the proposer) and is never triggered by proposal alone.
6. `YANTRA-ADAPT-006`: `AdaptationRegistry` stores versioned configuration epochs per target and an append-only audit log for create/validate/evaluate/approve/reject/activate/rollback. New runs resolve the current epoch; `pin_for_run(run_id)` returns the existing pinned epoch so live runs keep their settings across activation and rollback. Rollback explicitly selects a strictly prior epoch for new runs only.
7. `YANTRA-ADAPT-007`: Disabled by default. When disabled or with no active epoch, deterministic default parameters resolve unchanged.

## Architecture
- `src/yantra/adaptation/models.py`: frozen, extra-forbid Pydantic contracts for targets, parameters, evidence, candidates (canonical sha256 digest), validation results, quarantine, evaluation and approval records, epochs, resolved/pinned strategies and audit events.
- `src/yantra/adaptation/policy.py`: boundary validation for grants, immutable authority, mandatory instructions/trust labels, retry consent, side-effect replay, workflow DAG/effects and executable skill content; evidence consent, owner and provider-policy checks reusing `ProviderDataPolicy`.
- `src/yantra/adaptation/registry.py`: `AdaptationRegistry` protocol, `AdaptationConfig` (disabled by default) and `InMemoryAdaptationRegistry`.
- `src/yantra/adaptation/errors.py`: typed `AdaptationError` subclasses.

## Data flow
Consented evidence admission -> proposal (`register_candidate`, DRAFT) -> boundary validation (`validate_candidate`, VALIDATED/REJECTED/QUARANTINED) -> held-out comparison (`evaluate_candidate`, EVALUATED/REJECTED) -> explicit human approval (`approve_candidate`, APPROVED) -> explicit activation (`activate_candidate`, new epoch, ACTIVE) -> new-run `resolve(target)` or `pin_for_run(run_id)` -> explicit `rollback(target, to_version=...)` appends audit and selects prior epoch for new runs. Evaluation imports from `yantra.evaluation` are additive only; no edits were made to the evaluation package.

## Persistence
None beyond the opt-in in-memory registry. Epochs, pins, evidence and the audit log are in process memory; callers may persist immutable records in future storage work.

## Configuration
`AdaptationConfig(enabled=False)` is the default. When disabled, mutation and evidence operations raise `AdaptationDisabledError` and `resolve`/`pin_for_run` return deterministic defaults.

## Security
- Evidence requires `consented=True` with a `consent_ref`, matching owner id on candidate validation, and passes `evidence_violations`.
- Google Workspace data (`provider="google"` with mail/calendar/technical_info), Google Technical Information source tags, other Google-marked source tags, private connector tags, and unconsented or non-disclosure-consented remote destination evidence are rejected.
- Skill candidates may contain only instruction/documentation resources (`text/plain` or `text/markdown`, no executable/code extensions, no shebangs, no entrypoint). Violations are quarantined with `review_status="pending_permission_review"` and cannot be validated, approved or activated directly.
- Workflow candidates must declare a unique node order, an acyclic dependency graph, dependencies ordered before dependants, valid role assignments and identical external effects to the baseline.
- `tool_grants` must be a subset of `baseline_tool_grants`; `policy_overrides` must be empty.
- No credentials are read, stored or logged by this package.

## Error handling
Typed `AdaptationError` subclasses cover disabled adaptation, missing records, lifecycle violations, rejected evidence, policy violations, quarantine, missing approval and evaluation mismatches. Rejected or quarantined candidates remain inspectable in the registry with their validation findings and audit entries.

## Known limitations
- Runtime integration (routing, context compiler, recovery, workflow engine and skill runtime actually consuming resolved parameters) is not part of this slice; resolution and pinning are library APIs only.
- Storage is in-memory only; there is no durable persistence, retention expiry job or multi-process synchronization.
- Owner isolation relies on caller-supplied owner ids; no identity provider binding is implemented here.
- Policy checks are conservative pattern/media-type/extension checks for skill resources, not a full sandbox or static analysis of instruction text.
- No claim of general self-improvement is made; evaluation evidence is held-out and advisory.

## Testing
`tests/unit/test_v1_adaptation.py` covers disabled defaults, higher-score-with-policy-violation rejection, grant escalation and immutable authority rejection, retry consent and side-effect replay refusal, executable skill quarantine and instruction-only acceptance, workflow DAG and external-effect checks, Google Workspace/Technical Information evidence rejection, owner isolation, approval required for activation, lifecycle order and frozen evaluation matching, versioned activation/rollback with audit log and pinned runs keeping their epoch, and explicit rejection decisions.

## Dependencies
`yantra.evaluation` contracts (`CandidateConfig`, `EvaluationSuite`, `EvaluationRun`, `compare_candidates`), `ProviderDataPolicy` from `yantra.integrations.accounts.policy`, core `YantraError` and Pydantic v2. No new dependencies.
