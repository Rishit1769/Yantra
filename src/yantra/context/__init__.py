"""Pure bounded context compilation for YANTRA model requests.

Public surface: segment descriptions (``SegmentSpec``), the frozen compiled
artifact (``CompiledContext``), the capacity declaration (``ContextBudget``) and
the deterministic entry point (``compile_context``). Nothing here performs I/O,
retrieval, provider calls or credential access.
"""

from __future__ import annotations

from yantra.context.assembly import (
    AssembledRequest,
    HostSupplement,
    RuntimeContextSettings,
    assemble_host_request_context,
    assemble_request_context,
)
from yantra.context.budget import ContextBudget
from yantra.context.compiler import (
    CONTEXT_SCHEMA_VERSION,
    CONTEXT_STRATEGY_VERSION,
    CompiledContext,
    compile_context,
)
from yantra.context.definitions import (
    DEFINITION_SCHEMA_VERSION,
    DefinitionAccessAuthority,
    DefinitionAdmission,
    DefinitionBinding,
    DefinitionCache,
    DefinitionEntry,
    DefinitionKey,
    DefinitionKind,
    DefinitionPayload,
    ScopedDefinitionCache,
    definition_digest,
)
from yantra.context.errors import (
    ContextBudgetExceededError,
    ContextCompilationError,
    ContextContractError,
    ContextModelLimitUnavailableError,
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
from yantra.context.summaries import (
    MAX_SUMMARY_BYTES,
    MAX_SUMMARY_REFERENCES,
    MAX_SUMMARY_TEXT_BYTES,
    SUMMARY_SCHEMA_VERSION,
    DerivedSummary,
    SummaryAccessAuthority,
    SummaryAuthorizationBinding,
    SummaryRecord,
    SummaryReference,
    SummarySupplementAdapter,
    summary_digest,
    summary_references_digest,
)
from yantra.context.tokens import (
    ConservativeTokenEstimator,
    TokenEstimator,
    conservative_token_estimate,
)

__all__ = [
    "CONTEXT_SCHEMA_VERSION",
    "CONTEXT_STRATEGY_VERSION",
    "DEFINITION_SCHEMA_VERSION",
    "MAX_SUMMARY_BYTES",
    "MAX_SUMMARY_REFERENCES",
    "MAX_SUMMARY_TEXT_BYTES",
    "SUMMARY_SCHEMA_VERSION",
    "AssembledRequest",
    "CompiledContext",
    "ConservativeTokenEstimator",
    "ContextBudget",
    "ContextBudgetExceededError",
    "ContextCompilationError",
    "ContextContractError",
    "ContextModelLimitUnavailableError",
    "ContextSegment",
    "ContextTrust",
    "DefinitionAccessAuthority",
    "DefinitionAdmission",
    "DefinitionBinding",
    "DefinitionCache",
    "DefinitionEntry",
    "DefinitionKey",
    "DefinitionKind",
    "DefinitionPayload",
    "DerivedSummary",
    "HostSupplement",
    "RuntimeContextSettings",
    "ScopedDefinitionCache",
    "SegmentKind",
    "SegmentReference",
    "SegmentSpec",
    "SegmentText",
    "SummaryAccessAuthority",
    "SummaryAuthorizationBinding",
    "SummaryRecord",
    "SummaryReference",
    "SummarySupplementAdapter",
    "TokenEstimator",
    "ToolSchemaContent",
    "assemble_host_request_context",
    "assemble_request_context",
    "compile_context",
    "conservative_token_estimate",
    "definition_digest",
    "summary_digest",
    "summary_references_digest",
]
