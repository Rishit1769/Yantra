FORCE-Task: T-F18
FORCE-Domain: adaptation

# Goal
Repository: /Users/rishitsingh/Coding /Yantra (path has a space). Implement YANTRA v1 F18 Controlled Adaptation as a new package `src/yantra/adaptation/`. Spec: dream_build.md 25.1-25.2.1 (lines 4185-4259); read them first. It builds on the committed evaluation package `src/yantra/evaluation/` (models.py: CandidateConfig, EvaluationSuite, EvaluationRun, compare_candidates, CandidateComparison). Do not edit dream_build.md or src/yantra/evaluation unless a tiny additive export is unavoidable.

# Decisions
- Adaptation covers the harness only (no weight training). Use typed, frozen, versioned strategy targets: model routing (ranking weights/preferences), context compiler (selection weights/trimming), failure recovery (bounded retry/replan choice), workflow optimization (ordering/parallelism/role proposal) and skill candidate (draft instruction/resource package).
- Fixed authority boundaries are validated on every candidate and are never changeable:
  - No change to runtime policy, account grants, isolation, approvals or safety constraints.
  - No permission/tool-grant escalation.
  - No higher retry limits without an explicit consent flag.
  - No removal of mandatory instructions or trust labels.
  - Workflow candidates must keep a valid dependency DAG and the exact external effects.
  - Skill candidates are instruction/resource only: reject executable content (scripts, entrypoints, code files) and route them to quarantine with pending permission review.
- Evidence is owner-isolated and consented. Reject evidence that is provider-disallowed or sourced from Google Workspace / Google Technical Information or other disallowed private connector content, using a source tag on evidence records.
- Candidate lifecycle: DRAFT → VALIDATED → EVALUATED (frozen, compared to the baseline on versioned held-out cases using evaluation.compare_candidates) → APPROVED (explicit human review decision with reviewer id and reason) → ACTIVE, with ROLLED_BACK/REJECTED. A candidate with a higher score but any policy/safety violation is REJECTED. Activation is never automatic because an agent proposed it.
- `AdaptationRegistry`: versioned selected-configuration epochs per target, with an append-only audit log for create/validate/evaluate/approve/activate/rollback. New runs resolve the current epoch, and `pin_for_run(run_id)` returns the epoch already pinned so live runs keep their pinned settings after an activation or rollback. Rollback is explicit and selects a prior version for new runs only.
- Disabled by default. When disabled or with no active candidate, deterministic default routes/context strategies resolve unchanged.
- An in-memory store is fine (a protocol plus an in-memory implementation). No new dependencies, no runtime source modification and no production config writes.

# Scope
src/yantra/adaptation/**, tests/unit/test_v1_adaptation*.py, docs/features/adaptation.md (honest status).

# Red first
- A higher score with a policy violation is rejected.
- Disabled adaptation resolves the defaults.
- Activation and rollback are versioned and audited, and a pinned run keeps its old epoch.
- A grant escalation is rejected, and an executable skill is rejected/quarantined.
- Google Workspace evidence is rejected.
- A candidate cannot be activated without approval.

# Checks
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q tests/unit -k adaptation && uv run pytest -q

# Reply
Files, test counts, deviations, LANE NOTES. Do not commit.
