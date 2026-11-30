"""Red-first contracts for exact grant intersection and default effect policy."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from yantra.tools.policy import (
    CanonicalResource,
    DefaultPolicyEvaluator,
    EffectClass,
    EffectPolicy,
    EffectPolicyRule,
    ExactGrant,
    ExactGrantEvaluator,
    ExactPolicyDecision,
    GrantCondition,
    GrantProposal,
    GrantRequest,
    GrantSource,
    PolicyContext,
    PolicyDecision,
    PolicyEffect,
    PolicyReason,
    PolicyRequest,
    ResourceKind,
    ToolRiskLevel,
    TrustedAuthority,
    default_effect_policy,
    proposal_digest,
)

POLICY = default_effect_policy()
EPOCH = 7
PRINCIPAL = UUID("00000000-0000-4000-8000-000000000001")
ARGUMENTS_DIGEST = "a" * 64
FILE_RESOURCE = CanonicalResource(kind=ResourceKind.FILE, identifier="/workspace/notes.txt")
WORKSPACE_RESOURCE = CanonicalResource(kind=ResourceKind.WORKSPACE, identifier="/workspace")
MAIL_DRAFT_RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-7f3")
ENDPOINT_RESOURCE = CanonicalResource(
    kind=ResourceKind.ENDPOINT, identifier="https://api.example.com/v1/resources"
)
WORKER_RESOURCE = CanonicalResource(kind=ResourceKind.WORKER, identifier="worker-runner-1")


def _grant(
    source: GrantSource,
    effect_class: EffectClass = EffectClass.READ,
    *,
    resource: CanonicalResource = FILE_RESOURCE,
    account: str | None = None,
    scopes: frozenset[str] = frozenset({"filesystem.read"}),
    epoch: int = EPOCH,
    tool_name: str | None = None,
) -> ExactGrant:
    return ExactGrant(
        source=source,
        effect_class=effect_class,
        resource=resource,
        account=account,
        scopes=scopes,
        epoch=epoch,
        tool_name=tool_name,
        tool_version=1 if tool_name is not None else None,
    )


def _grants(
    effect_class: EffectClass = EffectClass.READ,
    *,
    sources: Sequence[GrantSource] = (
        GrantSource.OWNER,
        GrantSource.AGENT,
        GrantSource.TOOL,
    ),
    resource: CanonicalResource = FILE_RESOURCE,
    account: str | None = None,
    scopes: frozenset[str] = frozenset({"filesystem.read"}),
    epoch: int = EPOCH,
    tool_name: str = "files.read",
) -> tuple[ExactGrant, ...]:
    return tuple(
        _grant(
            source,
            effect_class,
            resource=resource,
            account=account,
            scopes=scopes,
            epoch=epoch,
            tool_name=tool_name if source is GrantSource.TOOL else None,
        )
        for source in sources
    )


def _authority(
    grants: Sequence[ExactGrant] = (),
    *,
    epoch: int = EPOCH,
    boundaries: frozenset[str] = frozenset({"isolated.worker"}),
    durable_journal: bool = True,
    policy: EffectPolicy = POLICY,
) -> TrustedAuthority:
    return TrustedAuthority(
        principal_id=PRINCIPAL,
        policy_version=policy.version,
        revocation_epoch=epoch,
        effect_policy=policy,
        grants=tuple(grants),
        verified_boundaries=boundaries,
        durable_effect_journal=durable_journal,
    )


def _proposal(
    effect_class: EffectClass = EffectClass.READ,
    *,
    resource: CanonicalResource = FILE_RESOURCE,
    account: str | None = None,
    scopes: frozenset[str] = frozenset({"filesystem.read"}),
    boundary: str | None = None,
    tool_name: str = "files.read",
    tool_version: int = 1,
    arguments_sha256: str = ARGUMENTS_DIGEST,
) -> GrantProposal:
    return GrantProposal(
        tool_name=tool_name,
        tool_version=tool_version,
        effect_class=effect_class,
        required_scopes=scopes,
        resource=resource,
        account=account,
        required_boundary=boundary,
        arguments_sha256=arguments_sha256,
    )


# --- Canonical identities and contradictory trusted data -------------------------


@pytest.mark.parametrize(
    ("kind", "identifier"),
    [
        (ResourceKind.FILE, "workspace/notes.txt"),
        (ResourceKind.FILE, "/workspace/../secret.txt"),
        (ResourceKind.FILE, "/workspace//notes.txt"),
        (ResourceKind.FILE, "/workspace/notes.txt/"),
        (ResourceKind.FILE, "/workspace/*.txt"),
        (ResourceKind.FILE, "/workspace/%2e%2e/secret.txt"),
        (ResourceKind.FILE, "/workspace\\notes.txt"),
        (ResourceKind.FILE, "/workspace/notes.txt\x00"),
        (ResourceKind.FILE, " /workspace/notes.txt"),
        (ResourceKind.FILE, "C:/workspace/notes.txt"),
        (ResourceKind.FILE, "/"),
        (ResourceKind.WORKSPACE, "workspace"),
        (ResourceKind.ENDPOINT, "HTTP://example.com/resource"),
        (ResourceKind.ENDPOINT, "https://example.com/resource?query=1"),
        (ResourceKind.ENDPOINT, "https://example.com/a/../b"),
        (ResourceKind.MAIL_DRAFT, "draft 1"),
        (ResourceKind.MAIL_DRAFT, "draft/1"),
    ],
)
def test_malformed_or_ambiguous_resource_identities_are_rejected(
    kind: ResourceKind, identifier: str
) -> None:
    with pytest.raises(ValidationError):
        CanonicalResource(kind=kind, identifier=identifier)


def test_canonical_identities_round_trip_and_are_kind_sensitive() -> None:
    assert CanonicalResource(kind=ResourceKind.WORKSPACE, identifier="/") == CanonicalResource(
        kind=ResourceKind.WORKSPACE, identifier="/"
    )
    assert CanonicalResource.model_validate_json(FILE_RESOURCE.model_dump_json()) == FILE_RESOURCE
    assert FILE_RESOURCE != CanonicalResource(
        kind=ResourceKind.WORKSPACE, identifier=FILE_RESOURCE.identifier
    )
    with pytest.raises(ValidationError):
        FILE_RESOURCE.identifier = "/workspace/other.txt"


@pytest.mark.parametrize(
    "account",
    ["Acct-1", "*", "acct 1", "acct/1", "", "@acct"],
)
def test_account_references_are_canonical_exact_tokens(account: str) -> None:
    with pytest.raises(ValidationError):
        _grant(
            GrantSource.CONNECTOR,
            EffectClass.EXTERNAL_WRITE,
            resource=MAIL_DRAFT_RESOURCE,
            account=account,
            scopes=frozenset({"mail.draft.create"}),
        )


def test_grants_require_exact_tool_and_account_bindings() -> None:
    with pytest.raises(ValidationError):
        _grant(GrantSource.TOOL, tool_name=None)
    with pytest.raises(ValidationError):
        _grant(GrantSource.OWNER, tool_name="files.read")
    with pytest.raises(ValidationError):
        _grant(
            GrantSource.CONNECTOR,
            EffectClass.EXTERNAL_WRITE,
            resource=MAIL_DRAFT_RESOURCE,
            scopes=frozenset({"mail.draft.create"}),
        )


def test_contradictory_grants_for_one_binding_are_rejected() -> None:
    first = _grant(GrantSource.OWNER, scopes=frozenset({"filesystem.read"}))
    contradictory = _grant(
        GrantSource.OWNER, scopes=frozenset({"filesystem.read", "filesystem.write"})
    )
    with pytest.raises(ValidationError):
        _authority((first, contradictory))
    duplicated = _authority(
        (
            _grant(GrantSource.OWNER),
            _grant(GrantSource.AGENT),
            _grant(GrantSource.TOOL, tool_name="files.read"),
            _grant(GrantSource.OWNER),
        )
    )
    assert len(duplicated.grants) == 4


def test_effect_policy_requires_complete_a_versioned_rule_set() -> None:
    with pytest.raises(ValidationError):
        EffectPolicyRule(
            effect_class=EffectClass.READ,
            approval_required=False,
            durable_journal_required=False,
            verified_boundary_required=False,
            mandatory_sources=frozenset({GrantSource.OWNER}),
        )
    with pytest.raises(ValidationError):
        EffectPolicy(version="v1", rules=POLICY.rules[:-1])
    with pytest.raises(ValidationError):
        EffectPolicy(version="v1", rules=(POLICY.rules[0], *POLICY.rules))
    with pytest.raises(ValidationError):
        EffectPolicy(version="V1", rules=POLICY.rules)


def test_authority_policy_version_must_match_effect_policy() -> None:
    with pytest.raises(ValidationError):
        TrustedAuthority(
            principal_id=PRINCIPAL,
            policy_version="v2",
            revocation_epoch=EPOCH,
            effect_policy=POLICY,
            grants=(),
        )


# --- Exact matching, intersection and revocation --------------------------------


def test_exact_read_grant_allows_with_version_and_digest() -> None:
    proposal = _proposal()
    decision = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=proposal), _authority(_grants())
    )
    assert decision.effect is PolicyEffect.ALLOW
    assert decision.reason is PolicyReason.ALLOWED
    assert decision.policy_version == POLICY.version
    assert decision.proposal_digest == proposal_digest(proposal, POLICY.version)
    assert decision.effective_scopes == frozenset({"filesystem.read"})
    assert decision.conditions == frozenset()


@pytest.mark.parametrize(
    "dropped",
    [GrantSource.OWNER, GrantSource.AGENT, GrantSource.TOOL],
)
def test_every_mandatory_source_must_grant_the_exact_action(dropped: GrantSource) -> None:
    sources = tuple(
        source
        for source in (GrantSource.OWNER, GrantSource.AGENT, GrantSource.TOOL)
        if source is not dropped
    )
    decision = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=_proposal()),
        _authority(_grants(sources=sources)),
    )
    assert decision.effect is PolicyEffect.DENY
    assert decision.reason is PolicyReason.MISSING_BINDING


def test_cross_account_grant_does_not_authorize_another_account() -> None:
    grants = _grants(
        EffectClass.EXTERNAL_WRITE,
        sources=(
            GrantSource.OWNER,
            GrantSource.AGENT,
            GrantSource.TASK,
            GrantSource.CONNECTOR,
            GrantSource.TOOL,
        ),
        resource=ENDPOINT_RESOURCE,
        account="acct-a",
        scopes=frozenset({"network.request"}),
        tool_name="api.create",
    )
    proposal = _proposal(
        EffectClass.EXTERNAL_WRITE,
        resource=ENDPOINT_RESOURCE,
        account="acct-b",
        scopes=frozenset({"network.request"}),
        tool_name="api.create",
    )
    decision = ExactGrantEvaluator().evaluate(GrantRequest(proposal=proposal), _authority(grants))
    assert (decision.effect, decision.reason) == (
        PolicyEffect.DENY,
        PolicyReason.MISSING_BINDING,
    )


def test_cross_resource_grant_does_not_authorize_another_resource() -> None:
    other_file = CanonicalResource(kind=ResourceKind.FILE, identifier="/workspace/notes.txt.bak")
    decision = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=_proposal(resource=other_file)), _authority(_grants())
    )
    assert decision.reason is PolicyReason.MISSING_BINDING
    decision = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=_proposal(resource=WORKSPACE_RESOURCE)), _authority(_grants())
    )
    assert decision.reason is PolicyReason.MISSING_BINDING


def test_cross_tool_grant_does_not_authorize_another_tool() -> None:
    grants = _grants(tool_name="files.other")
    decision = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=_proposal(tool_name="files.read")), _authority(grants)
    )
    assert (decision.effect, decision.reason) == (
        PolicyEffect.DENY,
        PolicyReason.MISSING_BINDING,
    )


def test_revocation_epoch_invalidates_older_grants() -> None:
    decision = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=_proposal()), _authority(_grants())
    )
    assert decision.effect is PolicyEffect.ALLOW
    revoked = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=_proposal()), _authority(_grants(), epoch=EPOCH + 1)
    )
    assert (revoked.effect, revoked.reason) == (
        PolicyEffect.DENY,
        PolicyReason.REVOKED_GRANT,
    )


def test_future_or_mixed_epoch_grants_are_ambiguous_and_denied() -> None:
    future = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=_proposal()), _authority(_grants(epoch=EPOCH + 1))
    )
    assert (future.effect, future.reason) == (
        PolicyEffect.DENY,
        PolicyReason.AMBIGUOUS_BINDING,
    )
    mixed = (
        _grant(GrantSource.OWNER, epoch=EPOCH - 1),
        _grant(GrantSource.OWNER, epoch=EPOCH),
        _grant(GrantSource.AGENT),
        _grant(GrantSource.TOOL, tool_name="files.read"),
    )
    ambiguous = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=_proposal()), _authority(mixed)
    )
    assert (ambiguous.effect, ambiguous.reason) == (
        PolicyEffect.DENY,
        PolicyReason.AMBIGUOUS_BINDING,
    )


def test_effective_scopes_are_the_intersection_of_every_source() -> None:
    narrow = (
        _grant(GrantSource.OWNER, scopes=frozenset({"filesystem.read"})),
        _grant(
            GrantSource.AGENT,
            scopes=frozenset({"filesystem.read", "filesystem.write"}),
        ),
        _grant(GrantSource.TOOL, tool_name="files.read"),
    )
    decision = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=_proposal()), _authority(narrow)
    )
    assert decision.effect is PolicyEffect.ALLOW
    assert decision.effective_scopes == frozenset({"filesystem.read"})

    written = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=_proposal(scopes=frozenset({"filesystem.read", "filesystem.write"}))),
        _authority(narrow),
    )
    assert (written.effect, written.reason) == (
        PolicyEffect.DENY,
        PolicyReason.MISSING_SCOPE,
    )
    assert written.effective_scopes == frozenset()


def test_applicable_sources_extend_the_conjunction() -> None:
    strict_request = GrantRequest(
        proposal=_proposal(), applicable_sources=frozenset({GrantSource.CONNECTOR})
    )
    denied = ExactGrantEvaluator().evaluate(strict_request, _authority(_grants()))
    assert (denied.effect, denied.reason) == (
        PolicyEffect.DENY,
        PolicyReason.MISSING_BINDING,
    )
    connector_grant = _grant(GrantSource.CONNECTOR)
    allowed = ExactGrantEvaluator().evaluate(
        strict_request, _authority((*_grants(), connector_grant))
    )
    assert allowed.effect is PolicyEffect.ALLOW


# --- Default effect policy and approval expectations -----------------------------


def test_local_write_allows_and_local_overwrite_requires_approval() -> None:
    write_grants = _grants(EffectClass.LOCAL_WRITE, scopes=frozenset({"filesystem.write"}))
    write = ExactGrantEvaluator().evaluate(
        GrantRequest(
            proposal=_proposal(EffectClass.LOCAL_WRITE, scopes=frozenset({"filesystem.write"}))
        ),
        _authority(write_grants),
    )
    assert (write.effect, write.conditions) == (PolicyEffect.ALLOW, frozenset())

    overwrite = ExactGrantEvaluator().evaluate(
        GrantRequest(
            proposal=_proposal(EffectClass.LOCAL_OVERWRITE, scopes=frozenset({"filesystem.write"}))
        ),
        _authority(_grants(EffectClass.LOCAL_OVERWRITE, scopes=frozenset({"filesystem.write"}))),
    )
    assert (overwrite.effect, overwrite.reason) == (
        PolicyEffect.APPROVAL_REQUIRED,
        PolicyReason.APPROVAL_REQUIRED,
    )
    assert overwrite.conditions == frozenset({GrantCondition.APPROVAL})


def _external_write_setup(*, journal: bool) -> tuple[GrantRequest, TrustedAuthority]:
    proposal = _proposal(
        EffectClass.EXTERNAL_WRITE,
        resource=MAIL_DRAFT_RESOURCE,
        account="acct-a",
        scopes=frozenset({"mail.draft.create"}),
        tool_name="mail.draft",
    )
    grants = _grants(
        EffectClass.EXTERNAL_WRITE,
        sources=(
            GrantSource.OWNER,
            GrantSource.AGENT,
            GrantSource.TASK,
            GrantSource.CONNECTOR,
            GrantSource.TOOL,
        ),
        resource=MAIL_DRAFT_RESOURCE,
        account="acct-a",
        scopes=frozenset({"mail.draft.create"}),
        tool_name="mail.draft",
    )
    return GrantRequest(proposal=proposal), _authority(grants, durable_journal=journal)


def test_external_write_requires_approval_and_verified_durability() -> None:
    request, authority = _external_write_setup(journal=True)
    decision = ExactGrantEvaluator().evaluate(request, authority)
    assert (decision.effect, decision.reason) == (
        PolicyEffect.APPROVAL_REQUIRED,
        PolicyReason.APPROVAL_REQUIRED,
    )
    assert decision.conditions == frozenset(
        {GrantCondition.APPROVAL, GrantCondition.VERIFIED_DURABILITY}
    )

    unavailable_request, unavailable = _external_write_setup(journal=False)
    denied = ExactGrantEvaluator().evaluate(unavailable_request, unavailable)
    assert (denied.effect, denied.reason) == (
        PolicyEffect.DENY,
        PolicyReason.DURABILITY_UNAVAILABLE,
    )


def test_destructive_effects_require_approval_and_durability() -> None:
    proposal = _proposal(EffectClass.DESTRUCTIVE, scopes=frozenset({"filesystem.delete"}))
    grants = _grants(
        EffectClass.DESTRUCTIVE,
        sources=(
            GrantSource.OWNER,
            GrantSource.AGENT,
            GrantSource.TASK,
            GrantSource.TOOL,
        ),
        scopes=frozenset({"filesystem.delete"}),
    )
    decision = ExactGrantEvaluator().evaluate(GrantRequest(proposal=proposal), _authority(grants))
    assert decision.effect is PolicyEffect.APPROVAL_REQUIRED
    assert decision.conditions == frozenset(
        {GrantCondition.APPROVAL, GrantCondition.VERIFIED_DURABILITY}
    )
    denied = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=proposal), _authority(grants, durable_journal=False)
    )
    assert denied.reason is PolicyReason.DURABILITY_UNAVAILABLE


def test_privileged_effects_require_a_verified_boundary() -> None:
    proposal = _proposal(
        EffectClass.PRIVILEGED,
        resource=WORKER_RESOURCE,
        scopes=frozenset({"worker.command"}),
        boundary="isolated.worker",
        tool_name="worker.run",
    )
    grants = _grants(
        EffectClass.PRIVILEGED,
        sources=(
            GrantSource.OWNER,
            GrantSource.AGENT,
            GrantSource.TASK,
            GrantSource.TOOL,
        ),
        resource=WORKER_RESOURCE,
        scopes=frozenset({"worker.command"}),
        tool_name="worker.run",
    )
    allowed = ExactGrantEvaluator().evaluate(GrantRequest(proposal=proposal), _authority(grants))
    assert allowed.effect is PolicyEffect.ALLOW
    denied = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=proposal), _authority(grants, boundaries=frozenset())
    )
    assert (denied.effect, denied.reason) == (
        PolicyEffect.DENY,
        PolicyReason.UNSAFE_BOUNDARY,
    )


def test_privileged_proposals_must_declare_a_boundary() -> None:
    with pytest.raises(ValidationError):
        _proposal(EffectClass.PRIVILEGED, boundary=None)
    with pytest.raises(ValidationError):
        _proposal(EffectClass.READ, boundary="isolated.worker")


# --- Proposal binding and fail-closed strictness --------------------------------


def test_proposal_digest_is_deterministic_and_binds_exact_fields() -> None:
    proposal = _proposal()
    assert proposal_digest(proposal, "v1") == proposal_digest(proposal, "v1")
    assert proposal_digest(proposal, "v1") != proposal_digest(proposal, "v2")

    variants = (
        _proposal(arguments_sha256="b" * 64),
        _proposal(tool_version=2),
        _proposal(scopes=frozenset({"filesystem.read", "filesystem.write"})),
        _proposal(
            resource=CanonicalResource(kind=ResourceKind.FILE, identifier="/workspace/other.txt")
        ),
        _proposal(effect_class=EffectClass.LOCAL_WRITE),
    )
    digests = {proposal_digest(variant, "v1") for variant in variants}
    assert proposal_digest(proposal, "v1") not in digests
    assert len(digests) == len(variants)


@pytest.mark.parametrize(
    "payload",
    [
        {"granted_scopes": ["filesystem.read"]},
        {"authority": "owner"},
        {"policy_version": "v9"},
    ],
)
def test_model_supplied_arguments_cannot_add_authority_fields(payload: dict[str, Any]) -> None:
    proposal_fields = _proposal().model_dump(mode="python")
    with pytest.raises(ValidationError):
        GrantProposal.model_validate({**proposal_fields, **payload})
    with pytest.raises(ValidationError):
        GrantRequest.model_validate({"proposal": proposal_fields, **payload})


def test_exact_mode_is_stricter_than_legacy_scope_evaluation() -> None:
    legacy_request = PolicyRequest(
        tool_name="files.read",
        required_scopes=frozenset({"filesystem.read"}),
        risk_level=ToolRiskLevel.LOW,
    )
    legacy_context = PolicyContext(granted_scopes=frozenset({"filesystem.read"}))
    assert DefaultPolicyEvaluator().evaluate(legacy_request, legacy_context).effect is (
        PolicyEffect.ALLOW
    )

    strict = ExactGrantEvaluator().evaluate(GrantRequest(proposal=_proposal()), _authority(()))
    assert (strict.effect, strict.reason) == (
        PolicyEffect.DENY,
        PolicyReason.MISSING_BINDING,
    )


LEGACY_CASES: list[tuple[frozenset[str], dict[str, Any], str, str]] = [
    (
        frozenset({"filesystem.read"}),
        {"granted_scopes": frozenset({"filesystem.read"})},
        "allow",
        "allowed",
    ),
    (frozenset({"filesystem.read"}), {}, "deny", "missing_scope"),
    (
        frozenset({"filesystem.read"}),
        {
            "granted_scopes": frozenset({"filesystem.read"}),
            "denied_scopes": frozenset({"filesystem.read"}),
        },
        "deny",
        "explicit_deny",
    ),
    (
        frozenset({"filesystem.read"}),
        {
            "granted_scopes": frozenset({"filesystem.read"}),
            "approval_required_scopes": frozenset({"filesystem.read"}),
        },
        "approval_required",
        "approval_required",
    ),
    (
        frozenset(),
        {"approval_required_risks": frozenset({ToolRiskLevel.CRITICAL})},
        "approval_required",
        "risk_restricted",
    ),
]


@pytest.mark.parametrize(("required", "context", "effect", "reason"), LEGACY_CASES)
def test_legacy_default_evaluator_behavior_is_unchanged(
    required: frozenset[str],
    context: dict[str, Any],
    effect: str,
    reason: str,
) -> None:
    request = PolicyRequest(
        tool_name="test.tool",
        required_scopes=required,
        risk_level=ToolRiskLevel.CRITICAL,
    )
    result = DefaultPolicyEvaluator().evaluate(request, PolicyContext(**context))
    assert (result.effect.value, result.reason.value) == (effect, reason)


def test_decisions_are_immutable_serializable_and_conditionally_valid() -> None:
    decision = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=_proposal()), _authority(_grants())
    )
    assert ExactPolicyDecision.model_validate_json(decision.model_dump_json()) == decision
    assert decision.model_dump(mode="json")["policy_version"] == "v1"
    with pytest.raises(ValidationError):
        decision.effect = PolicyEffect.DENY
    with pytest.raises(ValidationError):
        ExactPolicyDecision(
            effect=PolicyEffect.ALLOW,
            reason=PolicyReason.ALLOWED,
            policy_version="v1",
            effective_scopes=frozenset({"filesystem.read"}),
            proposal_digest=ARGUMENTS_DIGEST,
            conditions=frozenset({GrantCondition.APPROVAL}),
        )
    with pytest.raises(ValidationError):
        ExactPolicyDecision(
            effect=PolicyEffect.APPROVAL_REQUIRED,
            reason=PolicyReason.APPROVAL_REQUIRED,
            policy_version="v1",
            effective_scopes=frozenset({"filesystem.read"}),
            proposal_digest=ARGUMENTS_DIGEST,
            conditions=frozenset(),
        )
    with pytest.raises(ValidationError):
        ExactPolicyDecision(
            effect=PolicyEffect.DENY,
            reason=PolicyReason.MISSING_BINDING,
            policy_version="v1",
            effective_scopes=frozenset({"filesystem.read"}),
            proposal_digest=ARGUMENTS_DIGEST,
        )


def test_deny_decisions_carry_policy_version_and_digest_for_audit() -> None:
    proposal = _proposal()
    decision = ExactGrantEvaluator().evaluate(GrantRequest(proposal=proposal), _authority(()))
    assert decision.effect is PolicyEffect.DENY
    assert decision.policy_version == POLICY.version
    assert decision.proposal_digest == proposal_digest(proposal, POLICY.version)
    assert decision.effective_scopes == frozenset()
    assert decision.conditions == frozenset()
    legacy = PolicyDecision(effect=PolicyEffect.ALLOW, reason=PolicyReason.ALLOWED)
    assert "proposal_digest" not in legacy.model_dump()


def test_registered_tool_version_change_requires_a_matching_grant() -> None:
    result = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=_proposal(tool_version=2)), _authority(_grants())
    )
    assert result.effect is PolicyEffect.DENY


def test_custom_policy_cannot_remove_required_approval() -> None:
    rule = POLICY.rule_for(EffectClass.EXTERNAL_WRITE).model_dump()
    rule["approval_required"] = False
    with pytest.raises(ValidationError, match="cannot remove approval"):
        EffectPolicyRule.model_validate(rule)
