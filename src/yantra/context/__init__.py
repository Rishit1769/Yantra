"""Pure bounded context compilation for YANTRA model requests.

Public surface: segment descriptions (``SegmentSpec``), the frozen compiled
artifact (``CompiledContext``), the capacity declaration (``ContextBudget``) and
the deterministic entry point (``compile_context``). Nothing here performs I/O,
retrieval, provider calls or credential access.
"""

from __future__ import annotations

from yantra.context.budget import ContextBudget
from yantra.context.compiler import (
    CONTEXT_SCHEMA_VERSION,
    CONTEXT_STRATEGY_VERSION,
    CompiledContext,
    compile_context,
)
from yantra.context.errors import (
    ContextBudgetExceededError,
    ContextCompilationError,
    ContextContractError,
)
from yantra.context.segments import (
    ContextSegment,
    ContextTrust,
    SegmentKind,
    SegmentReference,
    SegmentSpec,
    SegmentText,
    ToolSchemaContent,
)
from yantra.context.tokens import (
    ConservativeTokenEstimator,
    TokenEstimator,
    conservative_token_estimate,
)

__all__ = [
    "CONTEXT_SCHEMA_VERSION",
    "CONTEXT_STRATEGY_VERSION",
    "CompiledContext",
    "ConservativeTokenEstimator",
    "ContextBudget",
    "ContextBudgetExceededError",
    "ContextCompilationError",
    "ContextContractError",
    "ContextSegment",
    "ContextTrust",
    "SegmentKind",
    "SegmentReference",
    "SegmentSpec",
    "SegmentText",
    "TokenEstimator",
    "ToolSchemaContent",
    "compile_context",
    "conservative_token_estimate",
]
