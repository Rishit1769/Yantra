"""Typed errors for evidence-guided adaptation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from yantra.core.errors import YantraError

if TYPE_CHECKING:
    from yantra.adaptation.models import PolicyViolation


class AdaptationError(YantraError):
    """Base class for adaptation failures."""

    code = "adaptation_error"


class AdaptationDisabledError(AdaptationError):
    """Adaptation is disabled by default and requires explicit configuration."""

    code = "adaptation_disabled"


class AdaptationNotFoundError(AdaptationError):
    """The requested evidence, candidate or configuration epoch does not exist."""

    code = "adaptation_not_found"


class AdaptationLifecycleError(AdaptationError):
    """A candidate transition or configuration selection is not permitted."""

    code = "adaptation_lifecycle_error"


class AdaptationEvidenceError(AdaptationError):
    """Evidence lacks consent, violates owner isolation or provider policy."""

    code = "adaptation_evidence_rejected"


class AdaptationPolicyViolationError(AdaptationError):
    """A candidate violates a fixed authority boundary or safety constraint."""

    code = "adaptation_policy_violation"

    def __init__(self, violations: tuple[PolicyViolation, ...]) -> None:
        self.violations = violations
        codes = ", ".join(violation.code for violation in violations)
        super().__init__(f"Adaptation candidate rejected by fixed policy constraints: {codes}")


class AdaptationQuarantineError(AdaptationError):
    """An executable skill candidate was quarantined pending permission review."""

    code = "adaptation_quarantined"


class AdaptationApprovalRequiredError(AdaptationError):
    """Explicit human approval is required before activation."""

    code = "adaptation_approval_required"


class AdaptationEvaluationError(AdaptationError):
    """Candidate or baseline evaluation runs do not match the frozen candidate."""

    code = "adaptation_evaluation_error"
