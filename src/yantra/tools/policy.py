"""Immutable logical authorization contracts for tool execution."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Protocol
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    ValidationInfo,
    field_validator,
    model_validator,
)

from yantra.core.serialization import canonical_json_digest

PermissionScope = Annotated[
    str,
    StringConstraints(
        min_length=3,
        max_length=128,
        pattern=r"^[a-z][a-z0-9]*(?:[._:-][a-z0-9]+)*$",
    ),
]

AccountRef = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=128,
        pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$",
    ),
]

PolicyVersion = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=64,
        pattern=r"^[a-z0-9][a-z0-9._:-]{0,63}$",
    ),
]

BoundaryId = Annotated[
    str,
    StringConstraints(
        min_length=3,
        max_length=64,
        pattern=r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$",
    ),
]

ToolVersion = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]

Sha256Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class ToolRiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class PolicyEffect(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    APPROVAL_REQUIRED = "approval_required"


class PolicyReason(StrEnum):
    ALLOWED = "allowed"
    LEGACY_UNSCOPED = "legacy_unscoped"
    EXPLICIT_DENY = "explicit_deny"
    MISSING_SCOPE = "missing_scope"
    APPROVAL_REQUIRED = "approval_required"
    RISK_RESTRICTED = "risk_restricted"
    POLICY_RESTRICTED = "policy_restricted"
    MISSING_CONTEXT = "missing_context"
    INVALID_POLICY = "invalid_policy"
    EVALUATOR_ERROR = "evaluator_error"
    MISSING_BINDING = "missing_binding"
    AMBIGUOUS_BINDING = "ambiguous_binding"
    REVOKED_GRANT = "revoked_grant"
    UNSAFE_BOUNDARY = "unsafe_boundary"
    DURABILITY_UNAVAILABLE = "durability_unavailable"


class PolicyRequest(BaseModel):
    """Trusted tool metadata presented to a policy evaluator; contains no arguments."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_name: str
    required_scopes: frozenset[PermissionScope] = frozenset()
    risk_level: ToolRiskLevel


class PolicyContext(BaseModel):
    """Application-supplied per-run authority and restrictive policy configuration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    granted_scopes: frozenset[PermissionScope] = frozenset()
    denied_scopes: frozenset[PermissionScope] = frozenset()
    approval_required_scopes: frozenset[PermissionScope] = frozenset()
    approval_required_risks: frozenset[ToolRiskLevel] = frozenset()


class PolicyDecision(BaseModel):
    """Safe machine-readable outcome; arbitrary evaluator messages are excluded."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    effect: PolicyEffect
    reason: PolicyReason


class PolicyEvaluator(Protocol):
    """Synchronous deterministic evaluator over trusted metadata and run context."""

    def evaluate(self, request: PolicyRequest, context: PolicyContext) -> PolicyDecision:
        """Return an authorization restriction or allow decision."""
        ...


class DefaultPolicyEvaluator:
    """Exact-match evaluator that requires every declared scope to be granted."""

    def evaluate(self, request: PolicyRequest, context: PolicyContext) -> PolicyDecision:
        required = request.required_scopes
        if required & context.denied_scopes:
            return PolicyDecision(effect=PolicyEffect.DENY, reason=PolicyReason.EXPLICIT_DENY)
        if not required <= context.granted_scopes:
            return PolicyDecision(effect=PolicyEffect.DENY, reason=PolicyReason.MISSING_SCOPE)
        if required & context.approval_required_scopes:
            return PolicyDecision(
                effect=PolicyEffect.APPROVAL_REQUIRED,
                reason=PolicyReason.APPROVAL_REQUIRED,
            )
        if request.risk_level in context.approval_required_risks:
            return PolicyDecision(
                effect=PolicyEffect.APPROVAL_REQUIRED,
                reason=PolicyReason.RISK_RESTRICTED,
            )
        return PolicyDecision(effect=PolicyEffect.ALLOW, reason=PolicyReason.ALLOWED)


# --- Exact grant intersection and versioned effect policy -------------------------
#
# The contracts below are an opt-in authorization surface. A trusted application
# host constructs them from its own stores; model arguments only select the
# proposed target and never supply grants, scopes or accounts. Legacy
# DefaultPolicyEvaluator behavior is preserved unchanged for existing integrations.


class EffectClass(StrEnum):
    """Effect expectations that drive default policy and approval requirements."""

    READ = "read"
    LOCAL_WRITE = "local_write"
    LOCAL_OVERWRITE = "local_overwrite"
    EXTERNAL_WRITE = "external_write"
    DESTRUCTIVE = "destructive"
    PRIVILEGED = "privileged"


class ResourceKind(StrEnum):
    FILE = "file"
    WORKSPACE = "workspace"
    MAILBOX = "mailbox"
    MAIL_DRAFT = "mail_draft"
    CALENDAR = "calendar"
    ENDPOINT = "endpoint"
    WORKER = "worker"


class GrantSource(StrEnum):
    """Independent trusted authorities that must each grant the same exact action."""

    OWNER = "owner"
    AGENT = "agent"
    TASK = "task"
    CONNECTOR = "connector"
    TOOL = "tool"


_PATH_KINDS = frozenset({ResourceKind.FILE, ResourceKind.WORKSPACE})
_ACCOUNT_SCOPED_KINDS = frozenset(
    {ResourceKind.MAILBOX, ResourceKind.MAIL_DRAFT, ResourceKind.CALENDAR}
)
_AMBIGUOUS_IDENTIFIER_CHARACTERS = frozenset({"%", "\\", "*", "?"})
_OPAQUE_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+=,-]{0,255}$")
_ENDPOINT_IDENTIFIER_PATTERN = re.compile(
    r"^https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
    r"(?::[1-9][0-9]{0,4})?"
    r"(?:/[A-Za-z0-9._~!$&'()+,;=:@-]+)*$"
)


def _has_control_characters(value: str) -> bool:
    return any(ord(character) < 32 or ord(character) == 127 for character in value)


def _validate_path_identifier(value: str, kind: ResourceKind) -> str:
    if not value.startswith("/"):
        raise ValueError("path resource identifier must be absolute")
    if "//" in value:
        raise ValueError("path resource identifier must not repeat separators")
    if value != "/" and value.endswith("/"):
        raise ValueError("path resource identifier must not end with a separator")
    segments = value.split("/")
    if "." in segments or ".." in segments:
        raise ValueError("path resource identifier must not contain dot segments")
    if value == "/" and kind is not ResourceKind.WORKSPACE:
        raise ValueError("only a workspace root may be the filesystem root")
    return value


def _validate_endpoint_identifier(value: str) -> str:
    if _ENDPOINT_IDENTIFIER_PATTERN.fullmatch(value) is None:
        raise ValueError("endpoint identifier must be a canonical lowercase https URL")
    parsed = urlsplit(value)
    if parsed.port == 443 or "." in parsed.path.split("/"):
        raise ValueError("endpoint identifier contains an alias")
    return value


def _validate_opaque_identifier(value: str) -> str:
    if _OPAQUE_IDENTIFIER_PATTERN.fullmatch(value) is None:
        raise ValueError("resource identifier must be a canonical opaque identifier")
    return value


class CanonicalResource(BaseModel):
    """Exact resource identity; comparison is byte-exact and never pattern-based."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: ResourceKind
    identifier: str = Field(min_length=1, max_length=1024)

    @field_validator("identifier")
    @classmethod
    def identifier_is_canonical(cls, value: str, info: ValidationInfo) -> str:
        kind = info.data.get("kind")
        if not isinstance(kind, ResourceKind):
            raise ValueError("resource kind must be validated before its identifier")
        if value != value.strip():
            raise ValueError("resource identifier must not carry surrounding whitespace")
        if _has_control_characters(value):
            raise ValueError("resource identifier must not contain control characters")
        if _AMBIGUOUS_IDENTIFIER_CHARACTERS & set(value):
            raise ValueError("resource identifier contains an ambiguous character")
        if ".." in value.split("/"):
            raise ValueError("resource identifier must not contain traversal segments")
        if kind in _PATH_KINDS:
            return _validate_path_identifier(value, kind)
        if kind is ResourceKind.ENDPOINT:
            return _validate_endpoint_identifier(value)
        return _validate_opaque_identifier(value)


class ExactGrant(BaseModel):
    """One trusted authority's grant for an exact effect, resource, account and tool."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: GrantSource
    effect_class: EffectClass
    resource: CanonicalResource
    account: AccountRef | None = None
    scopes: frozenset[PermissionScope] = frozenset()
    epoch: int = Field(ge=0)
    tool_name: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$")

    tool_version: ToolVersion | None = None

    @model_validator(mode="after")
    def bindings_are_exact(self) -> ExactGrant:
        if self.source is GrantSource.TOOL:
            if self.tool_name is None or self.tool_version is None:
                raise ValueError("tool grants require an exact name and version")
        elif self.tool_name is not None or self.tool_version is not None:
            raise ValueError("non-tool grants must not bind a tool")
        if self.resource.kind in _ACCOUNT_SCOPED_KINDS and self.account is None:
            raise ValueError("account-scoped grants require an exact account")
        return self


class EffectPolicyRule(BaseModel):
    """Versioned default behavior for one effect class."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    effect_class: EffectClass
    approval_required: bool
    durable_journal_required: bool
    verified_boundary_required: bool
    mandatory_sources: frozenset[GrantSource]

    @model_validator(mode="after")
    def authority_is_conjunctive(self) -> EffectPolicyRule:
        sources = {GrantSource.OWNER, GrantSource.AGENT, GrantSource.TOOL}
        if self.effect_class in {
            EffectClass.EXTERNAL_WRITE,
            EffectClass.DESTRUCTIVE,
            EffectClass.PRIVILEGED,
        }:
            sources.add(GrantSource.TASK)
        if self.effect_class is EffectClass.EXTERNAL_WRITE:
            sources.add(GrantSource.CONNECTOR)
        if not sources <= self.mandatory_sources:
            raise ValueError("policy cannot remove required grant sources")
        if (
            self.effect_class
            in {EffectClass.LOCAL_OVERWRITE, EffectClass.EXTERNAL_WRITE, EffectClass.DESTRUCTIVE}
            and not self.approval_required
        ):
            raise ValueError("policy cannot remove approval for protected effects")
        if (
            self.effect_class in {EffectClass.EXTERNAL_WRITE, EffectClass.DESTRUCTIVE}
            and not self.durable_journal_required
        ):
            raise ValueError("policy cannot remove durability for protected effects")
        if self.effect_class is EffectClass.PRIVILEGED and not self.verified_boundary_required:
            raise ValueError("policy cannot remove isolation for privileged effects")
        return self


class EffectPolicy(BaseModel):
    """Complete, versioned policy covering every effect class exactly once."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: PolicyVersion
    rules: tuple[EffectPolicyRule, ...]

    @model_validator(mode="after")
    def exactly_one_rule_per_effect(self) -> EffectPolicy:
        declared = [rule.effect_class for rule in self.rules]
        if len(declared) != len(set(declared)) or set(declared) != set(EffectClass):
            raise ValueError("effect policy must define exactly one rule per effect class")
        return self

    def rule_for(self, effect_class: EffectClass) -> EffectPolicyRule:
        for rule in self.rules:
            if rule.effect_class is effect_class:
                return rule
        raise KeyError(effect_class)


def default_effect_policy() -> EffectPolicy:
    """Return the specification's opt-in default effect policy, version ``v1``."""
    return EffectPolicy(
        version="v1",
        rules=(
            EffectPolicyRule(
                effect_class=EffectClass.READ,
                approval_required=False,
                durable_journal_required=False,
                verified_boundary_required=False,
                mandatory_sources=frozenset(
                    {GrantSource.OWNER, GrantSource.AGENT, GrantSource.TOOL}
                ),
            ),
            EffectPolicyRule(
                effect_class=EffectClass.LOCAL_WRITE,
                approval_required=False,
                durable_journal_required=False,
                verified_boundary_required=False,
                mandatory_sources=frozenset(
                    {GrantSource.OWNER, GrantSource.AGENT, GrantSource.TOOL}
                ),
            ),
            EffectPolicyRule(
                effect_class=EffectClass.LOCAL_OVERWRITE,
                approval_required=True,
                durable_journal_required=False,
                verified_boundary_required=False,
                mandatory_sources=frozenset(
                    {GrantSource.OWNER, GrantSource.AGENT, GrantSource.TOOL}
                ),
            ),
            EffectPolicyRule(
                effect_class=EffectClass.EXTERNAL_WRITE,
                approval_required=True,
                durable_journal_required=True,
                verified_boundary_required=False,
                mandatory_sources=frozenset(
                    {
                        GrantSource.OWNER,
                        GrantSource.AGENT,
                        GrantSource.TASK,
                        GrantSource.CONNECTOR,
                        GrantSource.TOOL,
                    }
                ),
            ),
            EffectPolicyRule(
                effect_class=EffectClass.DESTRUCTIVE,
                approval_required=True,
                durable_journal_required=True,
                verified_boundary_required=False,
                mandatory_sources=frozenset(
                    {
                        GrantSource.OWNER,
                        GrantSource.AGENT,
                        GrantSource.TASK,
                        GrantSource.TOOL,
                    }
                ),
            ),
            EffectPolicyRule(
                effect_class=EffectClass.PRIVILEGED,
                approval_required=False,
                durable_journal_required=False,
                verified_boundary_required=True,
                mandatory_sources=frozenset(
                    {
                        GrantSource.OWNER,
                        GrantSource.AGENT,
                        GrantSource.TASK,
                        GrantSource.TOOL,
                    }
                ),
            ),
        ),
    )


class TrustedAuthority(BaseModel):
    """Trusted application host state: principal, version, epoch and exact grants."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    principal_id: UUID
    policy_version: PolicyVersion
    revocation_epoch: int = Field(ge=0)
    effect_policy: EffectPolicy
    grants: tuple[ExactGrant, ...] = ()
    verified_boundaries: frozenset[BoundaryId] = frozenset()
    durable_effect_journal: bool = False

    @model_validator(mode="after")
    def authority_is_consistent(self) -> TrustedAuthority:
        if self.policy_version != self.effect_policy.version:
            raise ValueError("principal policy version must match the effect policy version")
        observed: dict[
            tuple[str, str, str | None, str, str, str | None, int | None], frozenset[str]
        ] = {}
        for grant in self.grants:
            key = (
                grant.source.value,
                grant.effect_class.value,
                grant.account,
                grant.resource.kind.value,
                grant.resource.identifier,
                grant.tool_name,
                grant.tool_version,
            )
            previous = observed.setdefault(key, grant.scopes)
            if previous != grant.scopes:
                raise ValueError("contradictory grants exist for an exact binding")
        return self


class GrantProposal(BaseModel):
    """Trusted description of the proposed call; model arguments are only a digest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$")
    tool_version: ToolVersion
    effect_class: EffectClass
    required_scopes: frozenset[PermissionScope] = frozenset()
    resource: CanonicalResource
    account: AccountRef | None = None
    required_boundary: BoundaryId | None = None
    arguments_sha256: Sha256Digest

    @model_validator(mode="after")
    def bindings_match_effect(self) -> GrantProposal:
        if self.effect_class is EffectClass.EXTERNAL_WRITE and self.account is None:
            raise ValueError("external writes require a selected account")
        if self.resource.kind in _ACCOUNT_SCOPED_KINDS and self.account is None:
            raise ValueError("account-scoped resources require a selected account")
        if self.effect_class is EffectClass.PRIVILEGED:
            if self.required_boundary is None:
                raise ValueError("privileged effects require an isolation boundary")
        elif self.required_boundary is not None:
            raise ValueError("only privileged effects declare an isolation boundary")
        return self


class GrantRequest(BaseModel):
    """A proposal plus the grant sources the trusted host considers applicable."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal: GrantProposal
    applicable_sources: frozenset[GrantSource] = frozenset()


class GrantCondition(StrEnum):
    APPROVAL = "approval"
    VERIFIED_DURABILITY = "verified_durability"


class ExactPolicyDecision(BaseModel):
    """Affirmative or restrictive result bound to a policy version and proposal digest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    effect: PolicyEffect
    reason: PolicyReason
    policy_version: PolicyVersion
    effective_scopes: frozenset[PermissionScope] = frozenset()
    proposal_digest: Sha256Digest
    conditions: frozenset[GrantCondition] = frozenset()

    @model_validator(mode="after")
    def conditions_match_effect(self) -> ExactPolicyDecision:
        if self.effect is PolicyEffect.ALLOW:
            if self.conditions:
                raise ValueError("allow decisions carry no outstanding conditions")
        elif self.effect is PolicyEffect.APPROVAL_REQUIRED:
            if GrantCondition.APPROVAL not in self.conditions:
                raise ValueError("approval decisions must require approval")
        elif self.conditions or self.effective_scopes:
            raise ValueError("deny decisions carry no conditions or effective scopes")
        return self


def proposal_digest(proposal: GrantProposal, policy_version: PolicyVersion) -> Sha256Digest:
    """Return the canonical digest that binds approval and dispatch to one proposal."""
    required_scopes: list[JsonValue] = [scope for scope in sorted(proposal.required_scopes)]
    payload: dict[str, JsonValue] = {
        "account": proposal.account,
        "arguments_sha256": proposal.arguments_sha256,
        "effect_class": proposal.effect_class.value,
        "policy_version": policy_version,
        "required_boundary": proposal.required_boundary,
        "required_scopes": required_scopes,
        "resource": {
            "identifier": proposal.resource.identifier,
            "kind": proposal.resource.kind.value,
        },
        "tool_name": proposal.tool_name,
        "tool_version": proposal.tool_version,
    }
    return canonical_json_digest(payload, schema_version="tool.grant-proposal/1")


class ExactGrantEvaluator:
    """Strictly intersects owner, agent, task, connector and tool grants.

    The evaluator never falls back to legacy scope evaluation: a missing,
    revoked or ambiguous exact binding denies even when scopes were granted.
    """

    def evaluate(self, request: GrantRequest, authority: TrustedAuthority) -> ExactPolicyDecision:
        proposal = request.proposal
        digest = proposal_digest(proposal, authority.policy_version)
        rule = authority.effect_policy.rule_for(proposal.effect_class)

        def deny(reason: PolicyReason) -> ExactPolicyDecision:
            return ExactPolicyDecision(
                effect=PolicyEffect.DENY,
                reason=reason,
                policy_version=authority.policy_version,
                proposal_digest=digest,
            )

        if rule.durable_journal_required and not authority.durable_effect_journal:
            return deny(PolicyReason.DURABILITY_UNAVAILABLE)
        if rule.verified_boundary_required:
            boundary = proposal.required_boundary
            if boundary is None or boundary not in authority.verified_boundaries:
                return deny(PolicyReason.UNSAFE_BOUNDARY)

        effective: frozenset[PermissionScope] = frozenset(proposal.required_scopes)
        required_sources = rule.mandatory_sources | request.applicable_sources
        if proposal.account is not None:
            required_sources |= {GrantSource.CONNECTOR}
        for source in sorted(required_sources, key=lambda item: item.value):
            outcome = self._source_scopes(proposal, authority, source)
            if isinstance(outcome, PolicyReason):
                return deny(outcome)
            effective = effective & outcome

        if not proposal.required_scopes <= effective:
            return deny(PolicyReason.MISSING_SCOPE)

        if rule.approval_required:
            conditions = {GrantCondition.APPROVAL}
            if rule.durable_journal_required:
                conditions.add(GrantCondition.VERIFIED_DURABILITY)
            return ExactPolicyDecision(
                effect=PolicyEffect.APPROVAL_REQUIRED,
                reason=PolicyReason.APPROVAL_REQUIRED,
                policy_version=authority.policy_version,
                effective_scopes=effective,
                proposal_digest=digest,
                conditions=frozenset(conditions),
            )
        return ExactPolicyDecision(
            effect=PolicyEffect.ALLOW,
            reason=PolicyReason.ALLOWED,
            policy_version=authority.policy_version,
            effective_scopes=effective,
            proposal_digest=digest,
        )

    def _source_scopes(
        self,
        proposal: GrantProposal,
        authority: TrustedAuthority,
        source: GrantSource,
    ) -> frozenset[PermissionScope] | PolicyReason:
        candidates = tuple(
            grant
            for grant in authority.grants
            if grant.source is source
            and grant.effect_class is proposal.effect_class
            and grant.resource == proposal.resource
            and grant.account == proposal.account
            and (
                source is not GrantSource.TOOL
                or (grant.tool_name, grant.tool_version)
                == (proposal.tool_name, proposal.tool_version)
            )
        )
        if not candidates:
            return PolicyReason.MISSING_BINDING
        epochs = {grant.epoch for grant in candidates}
        if len(epochs) != 1:
            return PolicyReason.AMBIGUOUS_BINDING
        epoch = epochs.pop()
        if epoch < authority.revocation_epoch:
            return PolicyReason.REVOKED_GRANT
        if epoch > authority.revocation_epoch:
            return PolicyReason.AMBIGUOUS_BINDING
        return candidates[0].scopes
