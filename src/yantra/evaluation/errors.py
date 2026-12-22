"""Typed errors for the YANTRA evaluation harness."""

from __future__ import annotations

from yantra.core.errors import YantraError


class EvaluationError(YantraError):
    """Base class for evaluation harness failures."""

    code = "evaluation_error"


class EvaluationDisabledError(EvaluationError):
    """Evaluation is disabled by default and requires explicit configuration."""

    code = "evaluation_disabled"


class EvaluationLiveOptInRequiredError(EvaluationError):
    """Live inference was requested without explicit opt-in and credentials."""

    code = "evaluation_live_opt_in_required"


class EvaluationConfigurationError(EvaluationError):
    """The evaluation configuration, candidate or suite is inconsistent."""

    code = "evaluation_configuration_error"


class EvaluationBudgetExceededError(EvaluationError):
    """A declared evaluation or judge budget limit was exceeded."""

    code = "evaluation_budget_exceeded"


class EvaluationFixtureError(EvaluationError):
    """A fixture or input reference could not be resolved."""

    code = "evaluation_fixture_error"


class EvaluationComparisonError(EvaluationError):
    """Two candidate runs cannot be compared on the same held-out cases."""

    code = "evaluation_comparison_error"


class EvaluationScoringError(EvaluationError):
    """Rubric, judge or combined scoring input is invalid."""

    code = "evaluation_scoring_error"
