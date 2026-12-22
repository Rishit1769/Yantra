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

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, field_validator

from yantra.context._dependencies import (
    ToolDependencyGraphError,
    tool_dependency_closure,
    validated_tool_dependencies,
)
from yantra.context.budget import ContextBudget
from yantra.context.compiler import CONTEXT_STRATEGY_VERSION, CompiledContext, compile_context
from yantra.context.errors import ContextBudgetExceededError, ContextContractError
from yantra.context.segments import (
    SegmentKind,
    SegmentSpec,
    SegmentText,
    ToolSchemaContent,
    content_estimate_text,
)
from yantra.context.tokens import (
    MAX_SEGMENT_CONTENT_BYTES,
    MAX_SEGMENTS,
    ConservativeTokenEstimator,
    TokenEstimator,
    utf8_length,
)
from yantra.core.identity import Principal
from yantra.core.lineage import Classification
from yantra.core.messages import Message, MessageRole, ProvenanceSource, TextContent
from yantra.core.serialization import CanonicalJSONError, canonical_json_dumps
from yantra.core.tools_schema import ProviderToolSchema

MESSAGE_UNIT_SCHEMA_VERSION = "yantra.context.message-unit.v1"

_TRUSTED_ROLES = frozenset({MessageRole.SYSTEM, MessageRole.DEVELOPER})
_MAX_STRATEGY_VERSION_LENGTH = 64
_TOOL_NAME_PATTERN = r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$"
_SOURCE_REF_PATTERN = r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$"
_SOURCE_VERSION_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}$"
_WORD_PATTERN = re.compile(r"[a-z0-9]+")
_TOOL_CAPABILITY_TAG_PATTERN = r"^[a-z0-9][a-z0-9_.-]{0,63}$"
#: Bounded optional host-owned tool capability tag metadata.
MAX_TOOL_CAPABILITY_TAGGED_TOOLS = 128
MAX_TOOL_CAPABILITY_TAGS_PER_TOOL = 16
MAX_TOOL_CAPABILITY_TAG_LENGTH = 64

#: Maximum number of host-supplied supplemental segments per request.
MAX_HOST_SUPPLEMENTS = 32
#: Maximum UTF-8 bytes of one supplemental body, checked before tokenization.
MAX_SUPPLEMENT_TEXT_BYTES = 16_384
#: Maximum combined UTF-8 bytes of supplemental bodies per request.
MAX_SUPPLEMENT_TOTAL_TEXT_BYTES = 131_072
#: Hard pre-render ceiling on the total UTF-8 text of one raw message list.
#: Canonical rendering only adds transport framing, so a list above the product
#: of the inline segment cap and the segment cap can never compile; refusing it
#: early keeps hostile payloads away from rendering and estimation.
MAX_INPUT_TEXT_BYTES = MAX_SEGMENT_CONTENT_BYTES * MAX_SEGMENTS
# A raw window can have more messages than compiled segments because linked
# tool calls and their results occupy one segment.
MAX_INPUT_MESSAGES = MAX_SEGMENTS * 16

_SUPPLEMENT_KINDS = frozenset(
    {SegmentKind.SKILL, SegmentKind.MEMORY, SegmentKind.SUMMARY, SegmentKind.HISTORY}
)
#: Supplemental data never carries host trust or private model reasoning.
_ALLOWED_SUPPLEMENT_PROVENANCE = frozenset(
    {ProvenanceSource.USER, ProvenanceSource.TOOL, ProvenanceSource.EXTERNAL}
)


class HostSupplement(BaseModel):
    """One explicitly host-supplied optional skill, memory, summary or history body.

    This is a boundary record, not a loader: the host has already resolved,
    authorized and bounded the source. The assembler only re-checks ownership,
    provenance, kind and size before placing the body as untrusted user data.
    """

    model_config = ConfigDict(
        extra="forbid", frozen=True, hide_input_in_errors=True, revalidate_instances="always"
    )

    kind: SegmentKind
    owner_id: UUID
    tenant_id: UUID
    source_ref: str = Field(pattern=_SOURCE_REF_PATTERN)
    source_version: str = Field(pattern=_SOURCE_VERSION_PATTERN)
    retrieved_at: datetime
    sensitivity: Classification = Classification.USER_PRIVATE
    provenance: ProvenanceSource
    text: str = Field(min_length=1)

    @field_validator("kind")
    @classmethod
    def _kind_is_supplemental(cls, value: SegmentKind) -> SegmentKind:
        if value not in _SUPPLEMENT_KINDS:
            raise ValueError("supplements may only be skill, memory, summary or history segments")
        return value

    @field_validator("provenance")
    @classmethod
    def _provenance_is_untrusted(cls, value: ProvenanceSource) -> ProvenanceSource:
        if value not in _ALLOWED_SUPPLEMENT_PROVENANCE:
            raise ValueError("supplemental data must carry user, tool or external provenance")
        return value

    @field_validator("sensitivity")
    @classmethod
    def _sensitivity_is_disclosable(cls, value: Classification) -> Classification:
        if value is Classification.CREDENTIAL:
            raise ValueError("credential-class supplements cannot enter model context")
        return value

    @field_validator("retrieved_at")
    @classmethod
    def _retrieved_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("retrieved_at must be timezone-aware")
        return value

    @field_validator("text")
    @classmethod
    def _text_is_bounded(cls, value: str) -> str:
        if utf8_length(value) > MAX_SUPPLEMENT_TEXT_BYTES:
            raise ValueError(f"supplement text exceeds the {MAX_SUPPLEMENT_TEXT_BYTES}-byte cap")
        return value


class _PreparedSupplement(BaseModel):
    """A validated supplement with its deterministic segment identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    segment_id: str
    kind: SegmentKind
    owner_id: UUID
    source_ref: str
    source_version: str
    retrieved_at: datetime
    sensitivity: Classification
    provenance: ProvenanceSource
    text: str


def _require_principal(value: object) -> Principal:
    if not isinstance(value, Principal):
        raise ContextContractError("an authenticated Principal is required")
    return value


def _prepare_supplements(
    supplements: Sequence[HostSupplement], principal: Principal
) -> tuple[_PreparedSupplement, ...]:
    """Validate count, ownership and size before any segment or message exists."""
    if len(supplements) > MAX_HOST_SUPPLEMENTS:
        raise ContextContractError(
            f"at most {MAX_HOST_SUPPLEMENTS} supplemental segments may be assembled"
        )
    prepared: list[_PreparedSupplement] = []
    total_bytes = 0
    for position, supplement in enumerate(supplements):
        try:
            supplement = HostSupplement.model_validate(supplement)
        except ValidationError:
            raise ContextContractError("supplemental content is not context-compatible") from None
        if supplement.owner_id != principal.owner_id or supplement.tenant_id != principal.tenant_id:
            raise ContextContractError("supplemental content is outside the principal scope")
        total_bytes += utf8_length(supplement.text)
        if total_bytes > MAX_SUPPLEMENT_TOTAL_TEXT_BYTES:
            raise ContextContractError("supplemental content exceeds the request byte cap")
        prepared.append(
            _PreparedSupplement(
                segment_id=f"c{position:04d}",
                kind=supplement.kind,
                owner_id=supplement.owner_id,
                source_ref=supplement.source_ref,
                source_version=supplement.source_version,
                retrieved_at=supplement.retrieved_at,
                sensitivity=supplement.sensitivity,
                provenance=supplement.provenance,
                text=supplement.text,
            )
        )
    return tuple(prepared)


class RuntimeContextSettings(BaseModel):
    """Explicit opt-in settings for compiler-backed runtime requests."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy_version: str = Field(
        default=CONTEXT_STRATEGY_VERSION, min_length=1, max_length=_MAX_STRATEGY_VERSION_LENGTH
    )
    default_output_reserve_tokens: int = Field(default=1024, ge=1)
    safety_margin_tokens: int = Field(default=0, ge=0)
    #: Host-designated tool names that must fit the request. Authorized schemas
    #: not listed here are optional and ranked by task match and cost.
    required_tool_names: frozenset[str] = frozenset()
    #: Optional host-owned capability tags for already-authorized tool names.
    #: Tags only refine optional ranking; they never grant authorization or
    #: cross the provider boundary.
    tool_capability_tags: Mapping[str, tuple[str, ...]] = Field(default_factory=dict)
    #: Optional trusted host-owned dependency metadata: direct required tool
    #: names per already-authorized tool name. Dependencies never authorize a
    #: tool; they constrain atomic optional closure admission.
    tool_dependencies: Mapping[str, tuple[str, ...]] = Field(default_factory=dict)

    @field_validator("required_tool_names")
    @classmethod
    def _required_tool_names_are_bounded(cls, values: frozenset[str]) -> frozenset[str]:
        for name in values:
            if re.fullmatch(_TOOL_NAME_PATTERN, name) is None:
                raise ValueError("required tool names must be bounded tool identifiers")
        return values

    @field_validator("tool_capability_tags", mode="before")
    @classmethod
    def _tool_capability_tags_are_bounded(cls, value: object) -> dict[str, tuple[str, ...]]:
        return _validated_tool_tags(value)

    @field_validator("tool_dependencies", mode="before")
    @classmethod
    def _tool_dependencies_are_bounded(cls, value: object) -> dict[str, tuple[str, ...]]:
        return validated_tool_dependencies(value)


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


def _bounded_units(
    messages: Sequence[Message],
    *,
    tool_schema_count: int,
    supplement_count: int,
) -> tuple[_Unit, ...]:
    """Classify raw messages into bounded units before any expensive work.

    The returned tuple is the explicit bounded history shape: trusted policy,
    the mandatory recent objective and indivisible assistant/tool groups, with
    no truncation. It refuses, with typed errors, any input that could never
    compile:

    * classified units plus supplied schemas plus supplements above
      ``MAX_SEGMENTS`` — the compiler would reject the same request after
      rendering and estimation;
    * one message body above ``MAX_SEGMENT_CONTENT_BYTES`` — its rendered unit
      could never fit the inline segment cap;
    * total raw text above ``MAX_INPUT_TEXT_BYTES``.

    Counting characters/bytes is cheap and allocation-light; canonical JSON
    rendering, regex tokenization and estimator calls happen only after this
    guard passes.
    """
    units = _units(messages)
    if len(units) + tool_schema_count + supplement_count > MAX_SEGMENTS:
        raise ContextContractError(f"at most {MAX_SEGMENTS} segments may be compiled")
    total_text = 0
    for message in messages:
        message_text = 0
        for block in message.content:
            if not isinstance(block, TextContent):
                continue
            # Characters never outnumber UTF-8 bytes, so oversized strings are
            # refused before they are encoded.
            if len(block.text) > MAX_SEGMENT_CONTENT_BYTES:
                raise ContextContractError("a message body exceeds the inline context cap")
            message_text += utf8_length(block.text)
        if message_text > MAX_SEGMENT_CONTENT_BYTES:
            raise ContextContractError("a message body exceeds the inline context cap")
        total_text += message_text
        if total_text > MAX_INPUT_TEXT_BYTES:
            raise ContextContractError("raw context exceeds the pre-render byte cap")
    return units


def _objective_tokens(messages: Sequence[Message]) -> frozenset[str]:
    """Return the trusted-as-data word set of the active user objective."""
    for message in reversed(messages):
        if message.role is MessageRole.USER:
            text = " ".join(
                block.text for block in message.content if isinstance(block, TextContent)
            )
            return frozenset(_WORD_PATTERN.findall(text.casefold()))
    return frozenset()


def _schema_content(schema: ProviderToolSchema) -> ToolSchemaContent:
    return ToolSchemaContent(
        name=schema.name,
        description=schema.description,
        parameters=schema.parameters,
    )


def _validated_tool_tags(value: object) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, Mapping):
        raise ValueError("tool capability tags must be a mapping of tool names to tags")
    raw_mapping = cast("Mapping[object, object]", value)
    if len(raw_mapping) > MAX_TOOL_CAPABILITY_TAGGED_TOOLS:
        raise ValueError("tool capability tags exceed the host metadata bound")
    normalized: dict[str, tuple[str, ...]] = {}
    for raw_name, raw_tags in raw_mapping.items():
        if not isinstance(raw_name, str) or re.fullmatch(_TOOL_NAME_PATTERN, raw_name) is None:
            raise ValueError("capability tag keys must be bounded tool identifiers")
        if isinstance(raw_tags, (str, bytes)) or not isinstance(
            raw_tags, (list, tuple, set, frozenset)
        ):
            raise ValueError("capability tags must be a bounded sequence of tags")
        raw_sequence = cast(
            "list[object] | tuple[object, ...] | set[object] | frozenset[object]",
            raw_tags,
        )
        if len(raw_sequence) > MAX_TOOL_CAPABILITY_TAGS_PER_TOOL:
            raise ValueError("capability tags exceed the per-tool bound")
        tags: list[str] = []
        for raw_tag in raw_sequence:
            if not isinstance(raw_tag, str):
                raise ValueError("capability tags must be strings")
            if len(raw_tag) > MAX_TOOL_CAPABILITY_TAG_LENGTH:
                raise ValueError("a capability tag exceeds the length bound")
            tag = raw_tag.strip().casefold()
            if len(tag) > MAX_TOOL_CAPABILITY_TAG_LENGTH:
                raise ValueError("a capability tag exceeds the length bound")
            if re.fullmatch(_TOOL_CAPABILITY_TAG_PATTERN, tag) is None:
                raise ValueError("capability tags must be normalized bounded identifiers")
            tags.append(tag)
        normalized[raw_name] = tuple(sorted(set(tags)))
    return normalized


def _capability_tag_index(
    tag_mapping: Mapping[str, tuple[str, ...]],
    authorized_candidates: frozenset[str],
) -> dict[str, frozenset[str]]:
    """Index normalized host tags for only currently authorized candidates."""
    index: dict[str, frozenset[str]] = {}
    for name in authorized_candidates:
        tags = tag_mapping.get(name)
        if not tags:
            continue
        terms = frozenset(term for tag in tags for term in _WORD_PATTERN.findall(tag.casefold()))
        if terms:
            index[name] = terms
    return index


def _optional_schema_key(
    schema: ProviderToolSchema,
    objective_tokens: frozenset[str],
    estimator: TokenEstimator,
    capability_terms: frozenset[str] = frozenset(),
) -> tuple[int, int, str]:
    """Deterministic ranking: task match, then cost, then name.

    Task match is the count of shared words between the trusted catalogue
    metadata (name, host description and optional indexed capability tags) and
    the current objective. Cost is the complete-schema token estimate. Tags
    only refine match for already-authorized candidates and are absent from the
    provider schema itself; no dimension reads retrieved or model text for
    authority and the objective only orders optional disclosure.
    """
    metadata_tokens = frozenset(
        _WORD_PATTERN.findall(f"{schema.name} {schema.description}".casefold())
    )
    match = len((metadata_tokens | capability_terms) & objective_tokens)
    cost = estimator.estimate(content_estimate_text(_schema_content(schema)))
    return (-match, cost, schema.name)


def _supplement_message(supplement: _PreparedSupplement) -> Message:
    """Render one retained supplement as untrusted user data.

    Role is always ``user`` with plain text: the representation cannot create a
    system/developer instruction or a tool call/result. ``created_at`` reuses the
    host retrieval timestamp so the rendered request is deterministic.
    """
    return Message(
        role=MessageRole.USER,
        content=(TextContent(text=supplement.text),),
        provenance=supplement.provenance,
        created_at=supplement.retrieved_at,
    )


def _assemble_request_context(
    messages: Sequence[Message],
    *,
    model_context_tokens: int,
    reserved_output_tokens: int,
    tool_schemas: Sequence[ProviderToolSchema] = (),
    required_tool_names: Sequence[str] | None = None,
    settings: RuntimeContextSettings | None = None,
    safety_margin_tokens: int | None = None,
    estimator: TokenEstimator | None = None,
    supplements: tuple[_PreparedSupplement, ...] = (),
) -> AssembledRequest:
    """Shared implementation for the plain and host-supplemented entry points."""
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

    if len(messages) > MAX_INPUT_MESSAGES:
        raise ContextContractError("raw message window exceeds the context count cap")
    if len(tool_schemas) + len(supplements) >= MAX_SEGMENTS:
        raise ContextContractError(f"at most {MAX_SEGMENTS} segments may be compiled")
    bounded_messages = tuple(messages)

    names = [schema.name for schema in tool_schemas]
    if len(names) != len(set(names)):
        raise ContextContractError("tool schema names must be unique")
    available_names = frozenset(names)
    if required_tool_names is None:
        # Legacy standalone callers: every supplied schema is required.
        required_names = available_names
    else:
        requested = frozenset(required_tool_names)
        for name in requested:
            if re.fullmatch(_TOOL_NAME_PATTERN, name) is None:
                raise ContextContractError("required tool names must be bounded tool identifiers")
        # Policy wins: a required name that was not authorized stays undisclosed.
        required_names = requested & available_names

    # Bounded history is classified and checked before estimator injection,
    # objective tokenization, schema ranking or canonical rendering.
    units = _bounded_units(
        bounded_messages,
        tool_schema_count=len(tool_schemas),
        supplement_count=len(supplements),
    )
    resolved_estimator: TokenEstimator = estimator or ConservativeTokenEstimator()
    objective_tokens = _objective_tokens(bounded_messages)
    try:
        # Snapshot and validate nested host settings that may have changed.
        tag_mapping = _validated_tool_tags(resolved_settings.tool_capability_tags)
    except ValueError:
        raise ContextContractError(
            "tool capability tags exceed the host metadata contract"
        ) from None
    try:
        dependency_mapping = validated_tool_dependencies(resolved_settings.tool_dependencies)
    except ValueError:
        raise ContextContractError("tool dependencies exceed the host metadata contract") from None
    # Only schemas currently authorized for this request are relevant to the
    # dependency graph; unrelated metadata entries are neither traversed nor
    # able to block disclosure.
    try:
        closures = {
            name: tool_dependency_closure(name, dependency_mapping, available_names)
            for name in available_names
        }
    except ToolDependencyGraphError:
        raise ContextContractError(
            "tool dependency metadata for an authorized tool is malformed"
        ) from None
    expanded_required: set[str] = set(required_names)
    for name in sorted(required_names):
        closure_dependencies, has_missing = closures[name]
        if has_missing:
            # Generic refusal: never name or fabricate a forbidden dependency.
            raise ContextContractError("a required tool dependency is unavailable")
        expanded_required.update(closure_dependencies)
    required_names = frozenset(expanded_required)
    # Optional candidates with any missing/forbidden transitive dependency are
    # structurally ineligible: they are never admitted and never promote it.
    optional = tuple(
        schema
        for schema in tool_schemas
        if schema.name not in required_names and not closures[schema.name][1]
    )
    optional_tag_index = _capability_tag_index(
        tag_mapping, frozenset(schema.name for schema in optional)
    )
    try:
        optional_order = sorted(
            optional,
            key=lambda schema: _optional_schema_key(
                schema,
                objective_tokens,
                resolved_estimator,
                optional_tag_index.get(schema.name, frozenset()),
            ),
        )
    except ValidationError:
        raise ContextContractError("a tool schema is not context-compatible") from None
    optional_rank = {schema.name: position for position, schema in enumerate(optional_order)}
    schema_ids: dict[str, str] = {}
    for schema_index, schema in enumerate(tool_schemas):
        if schema.name in required_names:
            rank = schema_index
            # Segment IDs break admission ties after priority reaches its ceiling.
            prefix = "r" if required_tool_names is not None else "s"
        elif schema.name in optional_rank:
            rank = optional_rank[schema.name]
            prefix = "s"
        else:
            continue
        schema_ids[schema.name] = f"{prefix}{rank:04d}"
    segment_dependencies: dict[str, tuple[str, ...]] = {}
    for schema in optional:
        direct_dependencies = tuple(
            sorted(
                schema_ids[dependency]
                for dependency in dependency_mapping.get(schema.name, ())
                if dependency in schema_ids
            )
        )
        if direct_dependencies:
            segment_dependencies[schema_ids[schema.name]] = direct_dependencies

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
            segment_id = schema_ids.get(schema.name)
            if segment_id is None:
                continue
            is_required = schema.name in required_names
            rank = schema_index if is_required else optional_rank[schema.name]
            specs.append(
                SegmentSpec(
                    segment_id=segment_id,
                    kind=SegmentKind.TOOL_SCHEMA,
                    role=MessageRole.SYSTEM,
                    provenance=ProvenanceSource.HOST,
                    sensitivity=Classification.SENSITIVE,
                    content_ref_or_text=_schema_content(schema),
                    priority=0 if is_required else min(100, rank),
                    required=is_required,
                )
            )

        for supplement in supplements:
            specs.append(
                SegmentSpec(
                    segment_id=supplement.segment_id,
                    kind=supplement.kind,
                    role=MessageRole.USER,
                    provenance=supplement.provenance,
                    sensitivity=supplement.sensitivity,
                    source_ref=supplement.source_ref,
                    source_version=supplement.source_version,
                    owner_id=supplement.owner_id,
                    retrieved_at=supplement.retrieved_at,
                    content_ref_or_text=SegmentText(text=supplement.text),
                    # Optional, lowest priority: trimmed before any mandatory or
                    # higher-priority history/tool material.
                    priority=100,
                    required=False,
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
        segment_dependencies=segment_dependencies,
    )

    retained = {segment.segment_id for segment in compiled.ordered_segments}
    rendered = [value for key, value in order.items() if key in retained]
    if not rendered:
        raise ContextContractError("compiled context retained no provider messages")
    objective_index = max(
        index for index, message in enumerate(messages) if message.role is MessageRole.USER
    )
    # Placements sort before rendering: retained supplement bodies go immediately
    # before the active objective so the objective stays the last instruction,
    # and every supplement is plain untrusted user text.
    placements: list[tuple[tuple[int, int, int], Message]] = []
    for index, unit_messages in rendered:
        for message in unit_messages:
            placements.append(((index, 1, 0), message))
    for position, supplement in enumerate(supplements):
        if supplement.segment_id in retained:
            placements.append(((objective_index, 0, position), _supplement_message(supplement)))
    placements.sort(key=lambda item: item[0])
    compiled_messages = tuple(message for _key, message in placements)
    retained_schemas = tuple(
        schema
        for schema in tool_schemas
        if schema.name in schema_ids and schema_ids[schema.name] in retained
    )
    retained_names = {schema.name for schema in retained_schemas}
    if not required_names <= retained_names:
        # Mandatory schemas are admitted or the compiler already raised.
        raise ContextContractError("a required tool schema was not retained")
    return AssembledRequest(
        messages=compiled_messages,
        tool_schemas=retained_schemas,
        compiled=compiled,
        input_tokens=compiled.token_estimate - compiled.reserved_output,
    )


def assemble_request_context(
    messages: Sequence[Message],
    *,
    model_context_tokens: int,
    reserved_output_tokens: int,
    tool_schemas: Sequence[ProviderToolSchema] = (),
    required_tool_names: Sequence[str] | None = None,
    settings: RuntimeContextSettings | None = None,
    safety_margin_tokens: int | None = None,
    estimator: TokenEstimator | None = None,
) -> AssembledRequest:
    """Compile a bounded provider-ready request or raise a typed context error.

    ``required_tool_names`` selects which supplied schemas must fit. When it is
    ``None`` every supplied schema is required, preserving the standalone
    assembler contract. When it is a sequence, only those names that are also
    present in ``tool_schemas`` are required; the rest of the already-authorized
    schemas are optional and ranked by task match and cost. A required name that
    policy excluded is never fabricated or revealed.

    This entry accepts no supplemental content and is byte-for-byte the previous
    contract; use :func:`assemble_host_request_context` for host-supplied skills,
    memory or summaries.
    """
    return _assemble_request_context(
        messages,
        model_context_tokens=model_context_tokens,
        reserved_output_tokens=reserved_output_tokens,
        tool_schemas=tool_schemas,
        required_tool_names=required_tool_names,
        settings=settings,
        safety_margin_tokens=safety_margin_tokens,
        estimator=estimator,
    )


def assemble_host_request_context(
    messages: Sequence[Message],
    *,
    principal: Principal,
    supplements: Sequence[HostSupplement] = (),
    model_context_tokens: int,
    reserved_output_tokens: int,
    tool_schemas: Sequence[ProviderToolSchema] = (),
    required_tool_names: Sequence[str] | None = None,
    settings: RuntimeContextSettings | None = None,
    safety_margin_tokens: int | None = None,
    estimator: TokenEstimator | None = None,
) -> AssembledRequest:
    """Host-owned entry adding bounded optional skill/memory/summary segments.

    ``principal`` is the authenticated host principal. Every supplement must
    belong to its owner and tenant; foreign records are refused. Supplements are
    validated (count, kind, provenance, bytes) before any segment or message is
    built, then compiled as optional lowest-priority segments so they are trimmed
    before mandatory policy, the active objective, linked protocol evidence or
    higher-priority history. Only retained bodies are rendered, always as plain
    untrusted ``user`` messages. With no supplements this returns exactly the
    same request as :func:`assemble_request_context`.
    """
    scope = _require_principal(principal)
    prepared = _prepare_supplements(supplements, scope)
    return _assemble_request_context(
        messages,
        model_context_tokens=model_context_tokens,
        reserved_output_tokens=reserved_output_tokens,
        tool_schemas=tool_schemas,
        required_tool_names=required_tool_names,
        settings=settings,
        safety_margin_tokens=safety_margin_tokens,
        estimator=estimator,
        supplements=prepared,
    )


__all__ = [
    "AssembledRequest",
    "HostSupplement",
    "MAX_HOST_SUPPLEMENTS",
    "MAX_INPUT_TEXT_BYTES",
    "MAX_SUPPLEMENT_TEXT_BYTES",
    "MAX_SUPPLEMENT_TOTAL_TEXT_BYTES",
    "MESSAGE_UNIT_SCHEMA_VERSION",
    "RuntimeContextSettings",
    "assemble_host_request_context",
    "assemble_request_context",
]
