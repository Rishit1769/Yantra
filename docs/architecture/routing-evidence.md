# Evidence-guided routing ranker (YANTRA 6.3-6.5)

`yantra.routing.evidence` orders models that are already eligible. It never
decides eligibility, never grants policy approval and is not yet wired into
gateway dispatch; activation remains a separate integration.

## Contract

`rank_model_routes` first calls `ModelRoutingPolicy.choose_automatic`, so the
existing filter for approved providers/models, required capabilities, cost and
local-only policy still excludes models before any score exists. Candidates
that the filter removes never appear in the result, even when their evidence is
strongest. `rank_eligible_routes` is the lower-level entry point for callers
that already ran that filter and hold the ordered eligible catalog entries.

Inputs are frozen:

- `RoutingEvidence` is scoped to one `task_class` and one held-out `cohort`.
  Entries for another task class, duplicate references, impossible counts
  (successes above held-out outcomes) and malformed references are rejected.
- `RoutingStrategy` carries an explicit `strategy_version`, weights that sum to
  1.0, a minimum held-out sample count (default 20), finite fixed latency and
  cost normalization bounds, and a stable preference order. Duplicate or
  malformed preference entries are rejected.
- `RoutingEvidence | None` describes cold start. `None` (or empty evidence)
  ranks by static preference order and reports every candidate as unknown.

## Scoring

A model is scored only when its evidence matches the snapshot cohort, has at
least the configured held-out samples and supplies quality, latency and cost.
The score is

    0.55 * quality + 0.25 * cost_utility + 0.20 * latency_utility

with utility computed from clipping the observed value to the configured fixed
bounds and inverting it. Weights and bounds are configuration candidates for
evaluation, not policy overrides. Ties break on preference order, then on the
model reference; scores are rounded to 12 decimal places so repeated runs over
frozen inputs produce the same rank and digest.

Success counts are evidence, not a score: the smoothed success fraction is
reported in `metric_provenance` alongside source, cohort, sample count, origin
and the raw metric values. Quality is never derived from success counts, so no
quality score is invented.

## Result

`RoutingEvidenceResult` reports the strategy version, task class, cohort, the
ordered eligible references, `ranked` routes (rank, score, evidence source and
provenance), `unknown` references kept separate and in static order,
`ordered_references` (ranked then unknown), a human reason and a SHA-256
`digest` over the canonical strategy + evidence + outcome payload. Ranking is
descriptive: it never writes policy, fallback or approval state, and fallback
and approval stay with the existing policy paths.

## Verification

`tests/unit/test_v1_routing_evidence.py` uses offline fixtures only: repeated
runs are identical, insufficient/absent evidence follows preference order,
ties obey preference then reference, cohort mismatch stays unknown, extreme
values clip, an ineligible model is never selected despite the best evidence,
and malformed or duplicate evidence is rejected.
