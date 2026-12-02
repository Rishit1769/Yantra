"""Trusted, invocation-bound approval contracts and in-memory replay protection."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from enum import StrEnum
from threading import Lock
from typing import Protocol
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from yantra.core.serialization import canonical_json_digest
from yantra.tools.base import ToolDefinition
from yantra.tools.execution import ExactDispatchBinding
from yantra.tools.policy import (
    EffectClass,
    PermissionScope,
    PolicyEffect,
    PolicyReason,
    PolicyVersion,
    ResourceKind,
    ToolRiskLevel,
)

MAX_APPROVAL_PREVIEW_ARGUMENTS = 8
MAX_APPROVAL_PREVIEW_TEXT = 200
MAX_APPROVAL_PREVIEW_CONSEQUENCES = 512

_CONSEQUENCES: dict[EffectClass, str] = {
    EffectClass.READ: "Reads the exact resource without modifying it.",
    EffectClass.LOCAL_WRITE: "Writes inside the approved local scope.",
    EffectClass.LOCAL_OVERWRITE: (
        "Replaces existing local content; the previous value may be lost."
    ),
    EffectClass.EXTERNAL_WRITE: (
        "Creates or changes state outside this machine on the selected account."
    ),
    EffectClass.DESTRUCTIVE: "Removes or cancels state; reversal may not be possible.",
    EffectClass.PRIVILEGED: "Runs code or actions inside a restricted isolation boundary.",
}
_LEGACY_CONSEQUENCES = "The run policy requires trusted approval for this tool call."


class ApprovalStatus(StrEnum):
    APPROVED = "approved"
    DENIED = "denied"


class ApprovalPreviewArgument(BaseModel):
    """One bounded, printable argument rendering shown only to the approver."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=64)
    value: str = Field(max_length=MAX_APPROVAL_PREVIEW_TEXT)

    @field_validator("name", "value")
    @classmethod
    def text_is_printable(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("approval preview text must be printable")
        return value


class ApprovalPreview(BaseModel):
    """Bounded, host-composed description of exactly one sensitive invocation.

    Trusted host code composes this from the schema-validated argument snapshot
    and, in exact mode, the immutable dispatch binding. It is transient and
    private to the ``ApprovalProvider`` callback: it must never be placed in a
    model prompt, trace, telemetry event, audit record or debug log.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_name: str = Field(min_length=1, max_length=128)
    tool_version: int = Field(strict=True, gt=0)
    effect_class: EffectClass | None = None
    resource_kind: ResourceKind | None = None
    resource: str | None = Field(default=None, max_length=1024)
    account: str | None = Field(default=None, max_length=128)
    policy_version: PolicyVersion | None = None
    authority_epoch: int | None = Field(default=None, ge=0)
    required_scopes: frozenset[PermissionScope] = frozenset()
    arguments: tuple[ApprovalPreviewArgument, ...] = ()
    consequences: str = Field(min_length=1, max_length=MAX_APPROVAL_PREVIEW_CONSEQUENCES)
    execution_id: UUID
    arguments_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    proposal_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    expires_at: datetime

    @field_validator("expires_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("approval preview timestamps must be timezone-aware")
        return value

    @model_validator(mode="after")
    def exact_facts_are_complete(self) -> ApprovalPreview:
        if len(self.arguments) > MAX_APPROVAL_PREVIEW_ARGUMENTS:
            raise ValueError("approval preview carries too many argument fields")
        exact_facts = (
            self.effect_class,
            self.resource_kind,
            self.resource,
            self.policy_version,
            self.proposal_digest,
        )
        if any(item is not None for item in exact_facts) and not all(
            item is not None for item in exact_facts
        ):
            raise ValueError("exact approval preview facts must be supplied together")
        if self.resource is None and self.account is not None:
            raise ValueError("an account preview requires an exact resource")
        return self


def approval_preview_digest(preview: ApprovalPreview) -> str:
    """Return the versioned digest that binds an approval decision to a preview."""
    payload: dict[str, JsonValue] = {
        "account": preview.account,
        "arguments": [
            {"name": argument.name, "value": argument.value} for argument in preview.arguments
        ],
        "arguments_sha256": preview.arguments_sha256,
        "authority_epoch": preview.authority_epoch,
        "consequences": preview.consequences,
        "effect_class": (None if preview.effect_class is None else preview.effect_class.value),
        "execution_id": str(preview.execution_id),
        "expires_at": preview.expires_at.astimezone(UTC).isoformat(),
        "policy_version": preview.policy_version,
        "proposal_digest": preview.proposal_digest,
        "required_scopes": [str(scope) for scope in sorted(preview.required_scopes)],
        "resource": preview.resource,
        "resource_kind": (None if preview.resource_kind is None else preview.resource_kind.value),
        "tool_name": preview.tool_name,
        "tool_version": preview.tool_version,
    }
    return canonical_json_digest(payload, schema_version="tool.approval-preview/1")


def _render_preview_value(value: object) -> str:
    """Render one validated argument value as bounded, printable, host-authored text."""
    if isinstance(value, str):
        text = value
    elif value is None or isinstance(value, (bool, int, float)):
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
    else:
        try:
            text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        except (TypeError, ValueError):
            return "<unrenderable>"
    text = "".join(character if character.isprintable() else " " for character in text)
    if len(text) > MAX_APPROVAL_PREVIEW_TEXT:
        text = text[: MAX_APPROVAL_PREVIEW_TEXT - 3] + "..."
    return text


def _preview_field_name(name: str, index: int) -> str:
    cleaned = "".join(
        character if character.isalnum() or character in "_-" else "_" for character in name
    )[:64]
    return cleaned or f"field_{index}"


def compose_approval_preview(
    *,
    definition: ToolDefinition,
    validated_arguments: BaseModel,
    invocation_id: UUID,
    arguments_sha256: str,
    expires_at: datetime,
    exact_binding: ExactDispatchBinding | None = None,
) -> ApprovalPreview:
    """Compose the bounded preview for the trusted approval callback.

    This runs only in trusted host code with the schema-validated argument
    snapshot. The result is private to the provider callback; callers must not
    persist, trace or forward it to the model.
    """
    rendered = validated_arguments.model_dump(mode="json")
    names: set[str] = set()
    arguments: list[ApprovalPreviewArgument] = []
    for index, (raw_name, raw_value) in enumerate(rendered.items()):
        if len(arguments) >= MAX_APPROVAL_PREVIEW_ARGUMENTS:
            break
        name = _preview_field_name(str(raw_name), index)
        if name in names:
            suffix = f"_{index}"
            name = f"{name[: 64 - len(suffix)]}{suffix}"
        names.add(name)
        arguments.append(ApprovalPreviewArgument(name=name, value=_render_preview_value(raw_value)))

    if exact_binding is not None:
        proposal = exact_binding.proposal
        return ApprovalPreview(
            tool_name=proposal.tool_name,
            tool_version=proposal.tool_version,
            effect_class=proposal.effect_class,
            resource_kind=proposal.resource.kind,
            resource=proposal.resource.identifier,
            account=proposal.account,
            policy_version=exact_binding.policy_version,
            authority_epoch=exact_binding.authority_epoch,
            required_scopes=proposal.required_scopes,
            arguments=tuple(arguments),
            consequences=_CONSEQUENCES[proposal.effect_class],
            execution_id=invocation_id,
            arguments_sha256=arguments_sha256,
            proposal_digest=exact_binding.decision.proposal_digest,
            expires_at=expires_at,
        )
    return ApprovalPreview(
        tool_name=definition.name,
        tool_version=definition.version,
        required_scopes=definition.permission_scopes,
        arguments=tuple(arguments),
        consequences=_LEGACY_CONSEQUENCES,
        execution_id=invocation_id,
        arguments_sha256=arguments_sha256,
        expires_at=expires_at,
    )


class ApprovalRequest(BaseModel):
    """Trusted metadata for exactly one proposed tool invocation; arguments are never exposed.

    ``invocation_id`` is the single execution identifier pinned through approval
    and the dispatch claim. Requests composed by the engine also bind the
    authenticated principal identity and a transient preview; requests from
    established trusted integrations may omit those newer fields.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: UUID
    run_id: UUID
    session_id: UUID
    invocation_id: UUID
    tool_name: str = Field(min_length=1, max_length=128)
    definition_identity: int = Field(gt=0)
    required_scopes: frozenset[PermissionScope]
    risk_level: ToolRiskLevel
    policy_effect: PolicyEffect
    policy_reason: PolicyReason
    arguments_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    authorization_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    exact_binding: ExactDispatchBinding | None = None
    expires_at: datetime
    owner_id: UUID | None = None
    tenant_id: UUID | None = None
    instance_id: UUID | None = None
    preview: ApprovalPreview | None = None

    @property
    def execution_id(self) -> UUID:
        """Return the execution identifier pinned through approval and the claim."""
        return self.invocation_id

    @field_validator("expires_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("approval timestamps must be timezone-aware")
        return value

    @model_validator(mode="after")
    def requires_approval_policy(self) -> ApprovalRequest:
        if self.policy_effect != PolicyEffect.APPROVAL_REQUIRED:
            raise ValueError("approval requests require an approval-required policy outcome")
        identity = (self.owner_id, self.tenant_id, self.instance_id)
        if any(item is not None for item in identity) and not all(
            item is not None for item in identity
        ):
            raise ValueError("approval requests must bind a complete principal identity")
        if self.preview is not None and (
            self.preview.tool_name != self.tool_name
            or self.preview.execution_id != self.invocation_id
            or self.preview.arguments_sha256 != self.arguments_sha256
            or self.preview.expires_at != self.expires_at
        ):
            raise ValueError("approval preview does not bind this invocation")
        return self


class ApprovalDecision(BaseModel):
    """Host-provider response, bound to the trusted request rather than a model call ID.

    The optional approver identity, execution identifier and preview digest let
    a host callback state exactly which authenticated approver saw which
    preview. When supplied they are checked against the trusted request; legacy
    callbacks that omit them keep their previous behavior at the trusted
    in-process boundary.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: UUID
    status: ApprovalStatus
    authorization_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    approver_principal_id: UUID | None = None
    approver_tenant_id: UUID | None = None
    approver_instance_id: UUID | None = None
    execution_id: UUID | None = None
    preview_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def approver_identity_is_complete(self) -> ApprovalDecision:
        identity = (
            self.approver_principal_id,
            self.approver_tenant_id,
            self.approver_instance_id,
        )
        if any(item is not None for item in identity) and not all(
            item is not None for item in identity
        ):
            raise ValueError("approver identity must be supplied completely")
        return self


class ApprovalProvider(Protocol):
    """Trusted host authority; never exposed as an ordinary model tool."""

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision: ...


class ApprovalStore(Protocol):
    """Atomic, process-local, single-use approval record store."""

    def register(self, request: ApprovalRequest, definition: object) -> None: ...

    def consume(
        self, request: ApprovalRequest, definition: object, decision: ApprovalDecision
    ) -> bool: ...

    def revoke(self, request_id: UUID) -> None: ...


def _decision_matches_request(request: ApprovalRequest, decision: ApprovalDecision) -> bool:
    """Check every optional binding a decision asserts against the stored request."""
    if decision.execution_id is not None and decision.execution_id != request.invocation_id:
        return False
    if decision.approver_principal_id is not None and (
        request.owner_id != decision.approver_principal_id
        or request.tenant_id != decision.approver_tenant_id
        or request.instance_id != decision.approver_instance_id
    ):
        return False
    if decision.preview_sha256 is not None and (
        request.preview is None
        or decision.preview_sha256 != approval_preview_digest(request.preview)
    ):
        return False
    return True


class InMemoryApprovalStore:
    """Thread-safe, single-process store. Consumption is atomic and precedes dispatch."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._records: dict[UUID, tuple[ApprovalRequest, object, bool]] = {}

    def register(self, request: ApprovalRequest, definition: object) -> None:
        with self._lock:
            if request.request_id in self._records:
                raise ValueError("approval request identifier is already registered")
            self._records[request.request_id] = (request, definition, False)

    def consume(
        self, request: ApprovalRequest, definition: object, decision: ApprovalDecision
    ) -> bool:
        with self._lock:
            record = self._records.get(request.request_id)
            if record is None:
                return False
            stored_request, stored_definition, consumed = record
            if (
                consumed
                or stored_request != request
                or stored_definition is not definition
                or decision.request_id != request.request_id
                or decision.status != ApprovalStatus.APPROVED
                or decision.authorization_sha256 != request.authorization_sha256
                or not _decision_matches_request(request, decision)
                or request.expires_at <= datetime.now(UTC)
            ):
                return False
            del self._records[request.request_id]
            return True

    def revoke(self, request_id: UUID) -> None:
        with self._lock:
            record = self._records.get(request_id)
            if record is not None and not record[2]:
                del self._records[request_id]


class DeterministicApprovalProvider:
    """Offline provider that approves or denies by trusted tool name configuration."""

    def __init__(self, *, approved_tools: frozenset[str] = frozenset()) -> None:
        self._approved_tools = approved_tools

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        status = (
            ApprovalStatus.APPROVED
            if request.tool_name in self._approved_tools
            else ApprovalStatus.DENIED
        )
        return ApprovalDecision(
            request_id=request.request_id,
            status=status,
            authorization_sha256=request.authorization_sha256,
        )
