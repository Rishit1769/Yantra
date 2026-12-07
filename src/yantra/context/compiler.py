"""Pure, bounded, deterministic and immutable context compilation.

Implements the compilation contract of the approved specification (dream_build
7.1-7.5) with no I/O, no retrieval, no provider call and no secret access:

* mandatory material (policy, active objective, unresolved calls, approval
  previews, required tool schemas and the output reserve) must fit or the
  compiler raises :class:`ContextBudgetExceededError` before any provider call;
* optional material is admitted in a deterministic order of
  ``(priority, kind rank, segment id)`` -- lowest priority is discarded first --
  and every discarded segment is recorded in ``omitted_refs``;
* emitted segments are ordered canonically by ``(kind rank, segment id)`` so two
  permutations of the same input produce the same segments and the same
  ``context_hash``;
* tool schemas and all other segments are indivisible: kept whole or omitted
  whole, never truncated into invalid JSON;
* the digest covers the strategy version, the budget, the retained segments,
  the schema refs, the omissions and the output reserve.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from yantra.context.budget import ContextBudget
from yantra.context.errors import ContextBudgetExceededError, ContextContractError
from yantra.context.segments import (
    KIND_RANK,
    MANDATORY_KINDS,
    ContextSegment,
    SegmentKind,
    SegmentSpec,
    ToolSchemaContent,
    build_segment,
)
from yantra.context.tokens import (
    MAX_SEGMENTS,
    ConservativeTokenEstimator,
    TokenEstimator,
)
from yantra.core.serialization import canonical_json_digest

CONTEXT_SCHEMA_VERSION = "yantra.context.compiled.v1"
CONTEXT_STRATEGY_VERSION = "yantra.context.strategy.v1"

_STRATEGY_VERSION_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
_DIGEST_PATTERN = r"^[0-9a-f]{64}$"


def _ordering_key(segment: ContextSegment) -> tuple[int, str]:
    return (KIND_RANK[segment.kind], segment.segment_id)


def _admission_key(segment: ContextSegment) -> tuple[int, int, str]:
    return (segment.priority, KIND_RANK[segment.kind], segment.segment_id)


class CompiledContext(BaseModel):
    """The frozen, digest-bound context handed to a model request builder."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["yantra.context.compiled.v1"] = CONTEXT_SCHEMA_VERSION
    strategy_version: str = Field(pattern=_STRATEGY_VERSION_PATTERN)
    ordered_segments: tuple[ContextSegment, ...] = Field(default=(), max_length=MAX_SEGMENTS)
    tool_schema_refs: tuple[str, ...] = ()
    token_estimate: int = Field(ge=0)
    reserved_output: int = Field(ge=1)
    context_hash: str = Field(pattern=_DIGEST_PATTERN)
    omitted_refs: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _invariants_hold(self) -> CompiledContext:
        identifiers = [segment.segment_id for segment in self.ordered_segments]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("compiled segments must have unique ids")
        if set(identifiers) & set(self.omitted_refs):
            raise ValueError("a segment cannot be both retained and omitted")
        if len(self.omitted_refs) != len(set(self.omitted_refs)):
            raise ValueError("omitted refs must be unique")
        if self.omitted_refs != tuple(sorted(self.omitted_refs)):
            raise ValueError("omitted refs must be canonically ordered")
        if list(self.ordered_segments) != sorted(self.ordered_segments, key=_ordering_key):
            raise ValueError("compiled segments must be canonically ordered")
        if self.tool_schema_refs != tuple(sorted(set(self.tool_schema_refs))):
            raise ValueError("tool schema refs must be unique and canonically ordered")
        expected_refs = sorted(
            cast("ToolSchemaContent", segment.content_ref_or_text).name
            for segment in self.ordered_segments
            if segment.kind is SegmentKind.TOOL_SCHEMA
        )
        if list(self.tool_schema_refs) != expected_refs:
            raise ValueError("tool schema refs must match the retained schema segments")
        if self.token_estimate < self.reserved_output:
            raise ValueError("token estimate must include the reserved output")
        return self


def compile_context(
    segments: Sequence[SegmentSpec],
    *,
    budget: ContextBudget,
    strategy_version: str = CONTEXT_STRATEGY_VERSION,
    estimator: TokenEstimator | None = None,
) -> CompiledContext:
    """Compile ordered, bounded segments or raise a typed compilation error."""
    if len(segments) > MAX_SEGMENTS:
        raise ContextContractError(f"at most {MAX_SEGMENTS} segments may be compiled")
    specs = tuple(segments)
    identifiers = [spec.segment_id for spec in specs]
    if len(identifiers) != len(set(identifiers)):
        raise ContextContractError("context segment ids must be unique")

    token_estimator: TokenEstimator = estimator or ConservativeTokenEstimator()
    compiled = tuple(build_segment(spec, token_estimator) for spec in specs)

    mandatory = tuple(
        segment for segment in compiled if segment.kind in MANDATORY_KINDS or segment.required
    )
    optional = sorted(
        (
            segment
            for segment in compiled
            if segment.kind not in MANDATORY_KINDS and not segment.required
        ),
        key=_admission_key,
    )

    mandatory_tokens = sum(segment.estimated_tokens for segment in mandatory)
    budget.require_input_capacity(mandatory_tokens)

    remaining = budget.input_capacity_tokens - mandatory_tokens
    retained_optional: list[ContextSegment] = []
    omitted: list[str] = []
    for segment in optional:
        if segment.estimated_tokens <= remaining:
            retained_optional.append(segment)
            remaining -= segment.estimated_tokens
        else:
            # Whole-unit admission: a schema or text segment is never truncated.
            omitted.append(segment.segment_id)

    ordered = tuple(sorted(mandatory + tuple(retained_optional), key=_ordering_key))
    token_estimate = sum(segment.estimated_tokens for segment in ordered) + (
        budget.reserved_output_tokens
    )
    tool_schema_refs = tuple(
        sorted(
            cast("ToolSchemaContent", segment.content_ref_or_text).name
            for segment in ordered
            if segment.kind is SegmentKind.TOOL_SCHEMA
        )
    )
    omitted_refs = tuple(sorted(omitted))

    document: dict[str, JsonValue] = {
        "strategy_version": strategy_version,
        "budget": {
            "model_context_tokens": budget.model_context_tokens,
            "reserved_output_tokens": budget.reserved_output_tokens,
            "safety_margin_tokens": budget.safety_margin_tokens,
        },
        "segments": [
            cast("dict[str, JsonValue]", segment.model_dump(mode="json")) for segment in ordered
        ],
        "tool_schema_refs": list(tool_schema_refs),
        "token_estimate": token_estimate,
        "reserved_output": budget.reserved_output_tokens,
        "omitted_refs": list(omitted_refs),
    }
    context_hash = canonical_json_digest(document, schema_version=CONTEXT_SCHEMA_VERSION)

    return CompiledContext(
        strategy_version=strategy_version,
        ordered_segments=ordered,
        tool_schema_refs=tool_schema_refs,
        token_estimate=token_estimate,
        reserved_output=budget.reserved_output_tokens,
        context_hash=context_hash,
        omitted_refs=omitted_refs,
    )


__all__ = [
    "CONTEXT_SCHEMA_VERSION",
    "CONTEXT_STRATEGY_VERSION",
    "CompiledContext",
    "ContextBudgetExceededError",
    "compile_context",
]
