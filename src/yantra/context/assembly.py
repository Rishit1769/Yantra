"""Narrow host-side assembly of a compiled model request.

The assembler is the only bridge between typed runtime messages and the pure
bounded compiler. Roles and provenance come from the typed messages themselves,
never from text:

* host-authored ``system``/``developer`` messages become trusted mandatory
  policy segments;
* the most recent user message becomes the mandatory active objective;
* every other message becomes optional history, grouped so an assistant
  tool-call message and its tool results stay one indivisible unit (exact
  ``call_id`` linkage is therefore never broken by trimming), and a unit with
  an as-yet-unanswered call is marked required so pending evidence cannot be
  dropped;
* already-authorized provider tool schemas become mandatory schema segments for
  budget accounting only; they are still delivered to the provider through the
  gateway's typed ``tools`` channel.

No retrieval, provider call, credential access or secret field appears here.
Units larger than the inline segment cap are refused rather than truncated;
the host must split or reference them (pagination parity work).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import cast

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from yantra.context.budget import ContextBudget
from yantra.context.compiler import CONTEXT_STRATEGY_VERSION, CompiledContext, compile_context
from yantra.context.errors import ContextBudgetExceededError, ContextContractError
from yantra.context.segments import (
    SegmentKind,
    SegmentSpec,
    SegmentText,
    ToolSchemaContent,
)
from yantra.context.tokens import MAX_SEGMENT_CONTENT_BYTES, TokenEstimator
from yantra.core.lineage import Classification
from yantra.core.messages import Message, MessageRole, ProvenanceSource
from yantra.core.serialization import CanonicalJSONError, canonical_json_dumps
from yantra.core.tools_schema import ProviderToolSchema

MESSAGE_UNIT_SCHEMA_VERSION = "yantra.context.message-unit.v1"

_TRUSTED_ROLES = frozenset({MessageRole.SYSTEM, MessageRole.DEVELOPER})
_MAX_STRATEGY_VERSION_LENGTH = 64


class RuntimeContextSettings(BaseModel):
    """Explicit opt-in settings for compiler-backed runtime requests."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy_version: str = Field(
        default=CONTEXT_STRATEGY_VERSION, min_length=1, max_length=_MAX_STRATEGY_VERSION_LENGTH
    )
    default_output_reserve_tokens: int = Field(default=1024, ge=1)
    safety_margin_tokens: int = Field(default=0, ge=0)


class AssembledRequest(BaseModel):
    """Provider-ready messages plus the compiled artifact that bounded them."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    messages: tuple[Message, ...] = Field(min_length=1)
    tool_schemas: tuple[ProviderToolSchema, ...] = ()
    compiled: CompiledContext
    input_tokens: int = Field(ge=0)


class _Unit(BaseModel):
    """One indivisible message unit awaiting compilation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    segment_id: str
    kind: SegmentKind
    role: MessageRole
    provenance: ProvenanceSource
    messages: tuple[Message, ...] = Field(min_length=1)
    index: int = Field(ge=0)
    priority: int = Field(ge=0, le=100)
    required: bool = False


def _message_document(message: Message) -> dict[str, JsonValue]:
    """Render only transport-relevant fields; ids and timestamps add no tokens."""
    document: dict[str, JsonValue] = {"role": message.role.value}
    if message.content:
        document["content"] = [
            cast("dict[str, JsonValue]", block.model_dump(mode="json")) for block in message.content
        ]
    if message.tool_calls:
        document["tool_calls"] = [
            cast("dict[str, JsonValue]", call.model_dump(mode="json"))
            for call in message.tool_calls
        ]
    if message.tool_result is not None:
        document["tool_result"] = cast(
            "dict[str, JsonValue]", message.tool_result.model_dump(mode="json")
        )
    if message.provenance is not None:
        document["provenance"] = message.provenance.value
    if message.provider_extensions:
        document["provider_extensions"] = cast("dict[str, JsonValue]", message.provider_extensions)
    return document


def _render(messages: Sequence[Message]) -> str:
    """Render one unit as bounded canonical JSON for estimation and digesting."""
    document: dict[str, JsonValue] = {
        "messages": [_message_document(message) for message in messages]
    }
    try:
        return canonical_json_dumps(
            document,
            schema_version=MESSAGE_UNIT_SCHEMA_VERSION,
            max_bytes=MAX_SEGMENT_CONTENT_BYTES,
        )
    except CanonicalJSONError:
        raise ContextContractError("a message unit exceeds the inline context cap") from None


def _units(messages: Sequence[Message]) -> tuple[_Unit, ...]:
    """Classify typed messages into policy, objective and linked history units."""
    if not messages:
        raise ContextContractError("context requires at least one message")
    user_indices = [
        index for index, message in enumerate(messages) if message.role is MessageRole.USER
    ]
    if not user_indices:
        raise ContextContractError("context requires an active user objective")
    objective_index = user_indices[-1]

    history_units: list[_Unit] = []
    policy_units: list[_Unit] = []
    objective_unit: _Unit | None = None

    index = 0
    while index < len(messages):
        message = messages[index]
        if index == objective_index:
            objective_unit = _Unit(
                segment_id=f"o{index:04d}",
                kind=SegmentKind.OBJECTIVE,
                role=MessageRole.USER,
                provenance=ProvenanceSource.USER,
                messages=(message,),
                index=index,
                priority=0,
                required=True,
            )
            index += 1
            continue
        if message.role in _TRUSTED_ROLES:
            policy_units.append(
                _Unit(
                    segment_id=f"p{index:04d}",
                    kind=SegmentKind.POLICY,
                    role=message.role,
                    provenance=ProvenanceSource.HOST,
                    messages=(message,),
                    index=index,
                    priority=0,
                    required=True,
                )
            )
            index += 1
            continue

        unit_messages = [message]
        expected_calls: set[str] = set()
        if message.role is MessageRole.ASSISTANT and message.tool_calls:
            expected_calls = {call.call_id for call in message.tool_calls}
        resolved: set[str] = set()
        next_index = index + 1
        while expected_calls - resolved and next_index < len(messages):
            candidate = messages[next_index]
            if (
                candidate.role is not MessageRole.TOOL
                or candidate.tool_result is None
                or candidate.tool_result.call_id not in expected_calls - resolved
            ):
                break
            unit_messages.append(candidate)
            resolved.add(candidate.tool_result.call_id)
            next_index += 1
        history_units.append(
            _Unit(
                segment_id=f"h{index:04d}",
                kind=SegmentKind.HISTORY,
                role=message.role,
                provenance=message.provenance or ProvenanceSource.USER,
                messages=tuple(unit_messages),
                index=index,
                priority=0,
                # Pending call evidence must fit; resolved pairs remain trimmable.
                required=bool(expected_calls - resolved),
            )
        )
        index = next_index

    total_history = len(history_units)
    normalized = tuple(
        unit.model_copy(update={"priority": min(100, total_history - 1 - position)})
        for position, unit in enumerate(history_units)
    )
    # Newest units get the smallest priority (kept first); oldest the largest.
    return (*policy_units, *((objective_unit,) if objective_unit else ()), *normalized)


def assemble_request_context(
    messages: Sequence[Message],
    *,
    model_context_tokens: int,
    reserved_output_tokens: int,
    tool_schemas: Sequence[ProviderToolSchema] = (),
    settings: RuntimeContextSettings | None = None,
    safety_margin_tokens: int | None = None,
    estimator: TokenEstimator | None = None,
) -> AssembledRequest:
    """Compile a bounded provider-ready request or raise a typed context error."""
    resolved_settings = settings or RuntimeContextSettings()
    margin = (
        resolved_settings.safety_margin_tokens
        if safety_margin_tokens is None
        else safety_margin_tokens
    )
    if model_context_tokens < 1:
        raise ContextContractError("model context capacity must be positive")
    if reserved_output_tokens < 1:
        raise ContextContractError("an output reserve of at least one token is required")
    if reserved_output_tokens + margin >= model_context_tokens:
        raise ContextBudgetExceededError(
            "output reserve plus safety margin leaves no input capacity"
        )

    units = _units(tuple(messages))
    specs: list[SegmentSpec] = []
    order: dict[str, tuple[int, tuple[Message, ...]]] = {}
    try:
        for unit in units:
            sensitivity = (
                Classification.SENSITIVE
                if unit.kind is SegmentKind.POLICY
                else Classification.USER_PRIVATE
            )
            specs.append(
                SegmentSpec(
                    segment_id=unit.segment_id,
                    kind=unit.kind,
                    role=unit.role,
                    provenance=unit.provenance,
                    sensitivity=sensitivity,
                    content_ref_or_text=SegmentText(text=_render(unit.messages)),
                    priority=unit.priority,
                    required=unit.required,
                )
            )
            order[unit.segment_id] = (unit.index, unit.messages)

        for schema_index, schema in enumerate(tool_schemas):
            segment_id = f"s{schema_index:04d}"
            specs.append(
                SegmentSpec(
                    segment_id=segment_id,
                    kind=SegmentKind.TOOL_SCHEMA,
                    role=MessageRole.SYSTEM,
                    provenance=ProvenanceSource.HOST,
                    sensitivity=Classification.SENSITIVE,
                    content_ref_or_text=ToolSchemaContent(
                        name=schema.name,
                        description=schema.description,
                        parameters=schema.parameters,
                    ),
                    priority=0,
                    required=True,
                )
            )
    except ValidationError:
        raise ContextContractError(
            "a runtime message or tool schema is not context-compatible"
        ) from None

    compiled = compile_context(
        specs,
        budget=ContextBudget(
            model_context_tokens=model_context_tokens,
            reserved_output_tokens=reserved_output_tokens,
            safety_margin_tokens=margin,
        ),
        strategy_version=resolved_settings.strategy_version,
        estimator=estimator,
    )

    retained = {segment.segment_id for segment in compiled.ordered_segments}
    rendered: list[tuple[int, tuple[Message, ...]]] = sorted(
        (value for key, value in order.items() if key in retained), key=lambda item: item[0]
    )
    if not rendered:
        raise ContextContractError("compiled context retained no provider messages")
    compiled_messages = tuple(
        message for _index, unit_messages in rendered for message in unit_messages
    )
    retained_schemas = tuple(
        schema
        for schema_index, schema in enumerate(tool_schemas)
        if f"s{schema_index:04d}" in retained
    )
    if len(retained_schemas) != len(tool_schemas):
        # Tool schemas are mandatory and individually required.
        raise ContextContractError("a required tool schema was not retained")
    return AssembledRequest(
        messages=compiled_messages,
        tool_schemas=retained_schemas,
        compiled=compiled,
        input_tokens=compiled.token_estimate - compiled.reserved_output,
    )


__all__ = [
    "AssembledRequest",
    "MESSAGE_UNIT_SCHEMA_VERSION",
    "RuntimeContextSettings",
    "assemble_request_context",
]
