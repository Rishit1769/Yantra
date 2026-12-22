"""Dynamic specialist agent definitions validated against trusted templates.

Implements the bounded agent-factory portion of dream_build.md §16.1, §16.3 and
§16.4: candidates proposed by a root agent are validated against operator-owned
templates and parent authority, never creating tool handlers, accounts or
credentials. Execution, delegation joining and cancellation live elsewhere.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ID_PATTERN = r"^[a-z][a-z0-9_.-]{0,63}$"
MAX_ITEMS = 64
MAX_OUTPUT_SCHEMA_BYTES = 16 * 1024
MAX_DEPTH = 16
MAX_BUDGET_VALUE = 1_000_000_000

Ident = Annotated[str, Field(pattern=ID_PATTERN)]
VersionId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,31}$")]
RefId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.:/-]{0,127}$")]
ScopeId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.:-]{0,63}$")]
BoundedInt = Annotated[int, Field(ge=0, le=MAX_BUDGET_VALUE)]
DepthInt = Annotated[int, Field(ge=0, le=MAX_DEPTH)]
ModelName = Annotated[str, Field(min_length=1, max_length=200)]


class AgentFactoryError(Exception):
    """Base error for agent factory validation failures."""


class UnknownAgentTemplateError(AgentFactoryError):
    """Raised when a candidate references a template that is not configured."""


class AgentCandidateRejectedError(AgentFactoryError):
    """Raised when a proposed specialist exceeds trusted authority or policy."""


class AgentDepthLimitError(AgentCandidateRejectedError):
    """Raised when allocating a child would exceed maximum delegation depth."""


def _validate_collection(value: frozenset[str]) -> frozenset[str]:
    if len(value) > MAX_ITEMS:
        raise ValueError(f"collection exceeds {MAX_ITEMS} entries")
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _bounded_output_schema(value: dict[str, Any]) -> dict[str, Any]:
    try:
        serialized = _canonical_json(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("output_schema must be JSON-serializable") from exc
    if len(serialized.encode("utf-8")) > MAX_OUTPUT_SCHEMA_BYTES:
        raise ValueError("output_schema exceeds 16KiB")
    return value


class AgentBudget(BaseModel):
    """Finite resource envelope for one logical agent."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_steps: BoundedInt
    max_model_attempts: BoundedInt
    max_tool_attempts: BoundedInt
    max_cost_micros: BoundedInt
    max_parallel: BoundedInt
    max_depth: DepthInt


class AgentTemplate(BaseModel):
    """Trusted operator-controlled template bounding specialist candidates."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    template_id: Ident
    version: VersionId
    role: Ident
    instructions_ref: RefId
    allowed_models: tuple[ModelName, ...] = Field(min_length=1, max_length=MAX_ITEMS)
    allowed_tools: frozenset[Ident]
    allowed_skills: frozenset[Ident]
    allowed_scopes: frozenset[ScopeId]
    allowed_instructions_refs: frozenset[RefId] = frozenset()
    policy_ref: RefId
    max_budget: AgentBudget

    @field_validator(
        "allowed_tools", "allowed_skills", "allowed_scopes", "allowed_instructions_refs"
    )
    @classmethod
    def _check_sizes(cls, value: frozenset[str]) -> frozenset[str]:
        return _validate_collection(value)


class AgentCandidate(BaseModel):
    """Untrusted specialist proposal produced by a parent agent."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Ident
    instructions_ref: RefId
    model_preference: ModelName
    requested_tools: frozenset[Ident] = frozenset()
    requested_skills: frozenset[Ident] = frozenset()
    requested_scopes: frozenset[ScopeId] = frozenset()
    output_schema: dict[str, Any] = Field(default_factory=dict)
    estimated_budget: AgentBudget

    @field_validator("requested_tools", "requested_skills", "requested_scopes")
    @classmethod
    def _check_sizes(cls, value: frozenset[str]) -> frozenset[str]:
        return _validate_collection(value)

    @field_validator("output_schema")
    @classmethod
    def _check_output_schema(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _bounded_output_schema(value)


class ParentAuthority(BaseModel):
    """Authorities and remaining resources the parent may delegate."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tools: frozenset[Ident]
    skills: frozenset[Ident]
    scopes: frozenset[ScopeId]
    models: frozenset[ModelName]
    remaining_budget: AgentBudget
    depth: DepthInt

    @field_validator("tools", "skills", "scopes", "models")
    @classmethod
    def _check_sizes(cls, value: frozenset[str]) -> frozenset[str]:
        return _validate_collection(value)


class AgentDefinition(BaseModel):
    """Immutable, bounded definition for one child specialist agent."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    definition_id: Ident
    template_id: Ident
    template_version: VersionId
    role: Ident
    instructions_ref: RefId
    model: ModelName
    tools: frozenset[Ident]
    skills: frozenset[Ident]
    scopes: frozenset[ScopeId]
    policy_ref: RefId
    budget: AgentBudget
    output_schema: dict[str, Any]
    digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

    @field_validator("tools", "skills", "scopes")
    @classmethod
    def _check_sizes(cls, value: frozenset[str]) -> frozenset[str]:
        return _validate_collection(value)

    @field_validator("output_schema")
    @classmethod
    def _check_output_schema(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _bounded_output_schema(value)


def _intersect(
    requested: frozenset[str],
    template_allowed: frozenset[str],
    parent_allowed: frozenset[str],
    mode: Literal["reject", "reduce"],
) -> frozenset[str]:
    permitted = template_allowed & parent_allowed
    if requested - permitted and mode == "reject":
        raise AgentCandidateRejectedError("agent candidate rejected")
    return frozenset(requested & permitted)


def _clamp_budget(
    candidate: AgentBudget, template: AgentBudget, parent: AgentBudget
) -> AgentBudget:
    return AgentBudget(
        max_steps=min(candidate.max_steps, template.max_steps, parent.max_steps),
        max_model_attempts=min(
            candidate.max_model_attempts, template.max_model_attempts, parent.max_model_attempts
        ),
        max_tool_attempts=min(
            candidate.max_tool_attempts, template.max_tool_attempts, parent.max_tool_attempts
        ),
        max_cost_micros=min(
            candidate.max_cost_micros, template.max_cost_micros, parent.max_cost_micros
        ),
        max_parallel=min(candidate.max_parallel, template.max_parallel, parent.max_parallel),
        max_depth=min(candidate.max_depth, template.max_depth, parent.max_depth),
    )


class AgentFactory:
    """Validates candidate specialists against trusted templates and parent limits."""

    def __init__(self, templates: Mapping[str, AgentTemplate]) -> None:
        for key, template in templates.items():
            if key != template.template_id:
                raise ValueError("template mapping key must match template_id")
        self._templates: dict[str, AgentTemplate] = dict(templates)

    def build(
        self,
        candidate: AgentCandidate,
        *,
        template_id: str,
        parent: ParentAuthority,
        mode: Literal["reject", "reduce"] = "reject",
    ) -> AgentDefinition:
        template = self._templates.get(template_id)
        if template is None:
            raise UnknownAgentTemplateError("unknown agent template")

        if parent.depth + 1 > template.max_budget.max_depth or parent.depth + 1 > MAX_DEPTH:
            raise AgentDepthLimitError("agent delegation depth exceeded")

        permitted_instructions = {template.instructions_ref} | set(
            template.allowed_instructions_refs
        )
        if candidate.instructions_ref not in permitted_instructions:
            raise AgentCandidateRejectedError("agent candidate rejected")

        permitted_models = frozenset(template.allowed_models) & parent.models
        if candidate.model_preference not in permitted_models:
            raise AgentCandidateRejectedError("agent candidate rejected")

        tools = _intersect(candidate.requested_tools, template.allowed_tools, parent.tools, mode)
        skills = _intersect(
            candidate.requested_skills, template.allowed_skills, parent.skills, mode
        )
        scopes = _intersect(
            candidate.requested_scopes, template.allowed_scopes, parent.scopes, mode
        )
        if not tools and not skills:
            raise AgentCandidateRejectedError("agent candidate rejected")

        budget = _clamp_budget(
            candidate.estimated_budget, template.max_budget, parent.remaining_budget
        )
        payload: dict[str, Any] = {
            "template_id": template.template_id,
            "template_version": template.version,
            "role": candidate.role,
            "instructions_ref": candidate.instructions_ref,
            "model": candidate.model_preference,
            "tools": sorted(tools),
            "skills": sorted(skills),
            "scopes": sorted(scopes),
            "policy_ref": template.policy_ref,
            "budget": budget.model_dump(),
            "output_schema": candidate.output_schema,
        }
        digest = hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()
        return AgentDefinition(
            definition_id=f"def_{digest[:24]}",
            template_id=template.template_id,
            template_version=template.version,
            role=candidate.role,
            instructions_ref=candidate.instructions_ref,
            model=candidate.model_preference,
            tools=tools,
            skills=skills,
            scopes=scopes,
            policy_ref=template.policy_ref,
            budget=budget,
            output_schema=candidate.output_schema,
            digest=digest,
        )
