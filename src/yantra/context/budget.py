"""Validated context budget derived from model capacity, output reserve and margin.

The effective input budget is ``model_context_tokens - reserved_output_tokens -
safety_margin_tokens``. The output reserve is mandatory: it is never trimmed and
is always accounted for before any optional material is admitted.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator

from yantra.context.errors import ContextBudgetExceededError, ContextContractError


class ContextBudget(BaseModel):
    """Finite capacity declaration; enforcement happens in the compiler."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model_context_tokens: int = Field(ge=1)
    reserved_output_tokens: int = Field(ge=1)
    safety_margin_tokens: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _input_capacity_is_positive(self) -> ContextBudget:
        if self.reserved_output_tokens + self.safety_margin_tokens >= self.model_context_tokens:
            raise ValueError("output reserve plus safety margin must leave positive input capacity")
        return self

    @property
    def input_capacity_tokens(self) -> int:
        """Return the tokens available to mandatory and optional input segments."""
        return self.model_context_tokens - self.reserved_output_tokens - self.safety_margin_tokens

    def require_input_capacity(self, tokens: int) -> None:
        """Raise a typed budget error when ``tokens`` cannot fit the input budget."""
        capacity = self.input_capacity_tokens
        if tokens > capacity:
            raise ContextBudgetExceededError(
                f"context requires {tokens} input tokens but the budget allows {capacity}"
            )


__all__ = ["ContextBudget", "ContextBudgetExceededError", "ContextContractError"]
