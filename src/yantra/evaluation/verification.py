"""Deterministic verification of declared evaluation success criteria."""

from __future__ import annotations

from dataclasses import dataclass

from yantra.evaluation.models import EffectOutcome, EvaluationCase


@dataclass(frozen=True, slots=True)
class VerificationResult:
    """Outcome of deterministic verification; unknown is never success."""

    outcome: EffectOutcome
    verifier: str | None
    note: str | None = None


def verify_deterministic(case: EvaluationCase, output_text: str | None) -> VerificationResult:
    """Grade a case with its declared deterministic criteria.

    Only exact-output and required-substring criteria can confirm success. A
    case without a deterministic criterion yields an unknown outcome.
    """
    if output_text is None:
        return VerificationResult(
            outcome=EffectOutcome.UNKNOWN,
            verifier=None,
            note="no output text available for deterministic verification",
        )
    criteria = case.success_criteria
    if criteria.exact_output is not None:
        matched = output_text == criteria.exact_output
        return VerificationResult(
            outcome=EffectOutcome.CONFIRMED if matched else EffectOutcome.FAILED,
            verifier="exact_output",
            note=None if matched else "exact output verification failed",
        )
    if criteria.required_substrings:
        missing = [
            substring for substring in criteria.required_substrings if substring not in output_text
        ]
        if missing:
            return VerificationResult(
                outcome=EffectOutcome.FAILED,
                verifier="required_substrings",
                note="required substrings missing from output",
            )
        return VerificationResult(
            outcome=EffectOutcome.CONFIRMED,
            verifier="required_substrings",
            note=None,
        )
    return VerificationResult(
        outcome=EffectOutcome.UNKNOWN,
        verifier=None,
        note="no deterministic success criterion declared; outcome unknown",
    )
