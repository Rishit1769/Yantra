"""Typed, sanitized failures for pure bounded context compilation.

Messages are bounded by :class:`yantra.core.errors.YantraError` redaction and
never echo segment content, so a rejected request cannot leak user, retrieved or
credential material into logs.
"""

from __future__ import annotations

from yantra.core.errors import YantraError


class ContextCompilationError(YantraError):
    """Base class for context compilation failures."""

    code = "context_compilation_error"


class ContextContractError(ContextCompilationError):
    """A segment, schema or budget violates the context contract."""

    code = "context_contract_error"


class ContextBudgetExceededError(ContextCompilationError):
    """Mandatory context plus output reserve does not fit the model budget."""

    code = "context_budget_exceeded"
