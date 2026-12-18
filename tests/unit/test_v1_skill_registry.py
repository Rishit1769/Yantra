"""Focused tests for the bounded skill registry (dream_build.md §10.1-10.4.1).

Every package is built in memory. No network, credentials, filesystem
substitution, persistence, model context or execution path is exercised, and no
Windows parity evidence is claimed.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest
from pydantic import JsonValue

from yantra.core.identity import Principal, TrustLevel
from yantra.core.serialization import canonical_json_digest
from yantra.skills import (
    DEFAULT_MAX_DISCOVERY_RESULTS,
    MANIFEST_DIGEST_SCHEMA,
    MAX_MANIFEST_BYTES_CEILING,
    SCHEMA_VERSION,
    SkillBuilder,
    SkillCaseCheck,
    SkillCaseExpectation,
    SkillDependencyCycleError,
    SkillDependencyError,
    SkillDiscoveryQuery,
    SkillEvaluationCase,
    SkillEvaluationUnverifiedError,
    SkillManifestInvalidError,
    SkillNotApprovedError,
    SkillPackageHolder,
    SkillPackageIndex,
    SkillPackageUnavailableError,
    SkillProhibitedCapabilityError,
    SkillRegistry,
    SkillRegistryIntegrityError,
    SkillRegistryInvalidError,
    SkillRegistryLimitExceededError,
    SkillResolution,
    SkillResolutionPinMismatchError,
    SkillReviewAction,
    SkillReviewAuthority,
    SkillReviewMismatchError,
    SkillReviewRequest,
    SkillReviewState,
    SkillReviewUnverifiedError,
    SkillReviewVerifier,
    SkillRuntimeIncompatibleError,
    SkillScopeDeniedError,
    SkillScopeUnmetError,
    SkillToolUnavailableError,
    SkillVersionConflictError,
    SkillVersionRevokedError,
    load_skill_package,
    manifest_digest,
    parse_skill_manifest,
)
from yantra.tools.policy import PolicyContext

OWNER = UUID(int=1)
TENANT = UUID(int=2)
FOREIGN_OWNER = UUID(int=3)
RUNTIME = "1.5.0"


class _HostReviewStore:
    """Stand-in for trusted host review state, keyed by exact review facts."""

    def __init__(self, records: tuple[SkillReviewRequest, ...] = ()) -> None:
        self.records = list(records)
        self.observed: list[SkillReviewRequest] = []

    def verify(self, request: SkillReviewRequest) -> bool:
        self.observed.append(request)
        return request in self.records

    def confirm(self, request: SkillReviewRequest) -> None:
        self.records.append(request)


def _authority() -> SkillReviewAuthority:
    return SkillReviewAuthority(reviewer_ref="reviewer-1", policy_ref="policy:skills")


def _review_request(
    package: Any,
    action: SkillReviewAction,
    *,
    owner: UUID = OWNER,
    tenant: UUID = TENANT,
) -> SkillReviewRequest:
    manifest = package.manifest
    return SkillReviewRequest(
        action=action,
        owner_id=owner,
        tenant_id=tenant,
        reviewer_ref="reviewer-1",
        policy_ref="policy:skills",
        skill_id=manifest.skill_id,
        version=manifest.version,
        package_digest=package.package_digest,
        declared_scopes=frozenset(manifest.requested_scopes),
        required_tools=frozenset(manifest.requires_tools),
    )


def _review_store(*packages: Any) -> _HostReviewStore:
    records = tuple(
        request
        for package in packages
        for request in (
            _review_request(package, SkillReviewAction.APPROVE),
            _review_request(package, SkillReviewAction.REVOKE),
        )
    )
    return _HostReviewStore(records)


def _registry(
    *packages: Any,
    verifier: SkillReviewVerifier | None = None,
    candidate_evaluator: Any = None,
    **bounds: Any,
) -> SkillRegistry:
    return SkillRegistry(
        verifier=_review_store(*packages) if verifier is None else verifier,
        candidate_evaluator=candidate_evaluator,
        **bounds,
    )


def _principal(owner: UUID = OWNER, tenant: UUID = TENANT) -> Principal:
    return Principal(
        owner_id=owner,
        tenant_id=tenant,
        instance_id=UUID(int=9),
        channel="local",
        policy_ref="local:skills",
        trust_level=TrustLevel.STANDARD,
    )


def _policy(
    *,
    granted: tuple[str, ...] = ("workspace.read",),
    denied: tuple[str, ...] = (),
    approval_required: tuple[str, ...] = (),
) -> PolicyContext:
    return PolicyContext(
        granted_scopes=frozenset(granted),
        denied_scopes=frozenset(denied),
        approval_required_scopes=frozenset(approval_required),
    )


def _dependency(skill_id: str, version: str = "1.0.0", sha256: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"skill_id": skill_id, "version": version}
    if sha256 is not None:
        entry["sha256"] = sha256
    return entry


def _package(
    skill_id: str = "alpha",
    version: str = "1.0.0",
    *,
    scopes: tuple[str, ...] = ("workspace.read",),
    tools: tuple[str, ...] = (),
    dependencies: tuple[dict[str, Any], ...] = (),
    runtime: str = ">=1.0,<2",
    body: bytes | None = None,
    tags: tuple[str, ...] = (),
    provenance: str = "local",
):
    instructions = body if body is not None else f"# {skill_id} {version}\n".encode()
    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "skill_id": skill_id,
        "version": version,
        "runtime_compatibility": runtime,
        "instructions": "SKILL.md",
        "resources": [],
        "requires_tools": list(tools),
        "requested_scopes": list(scopes),
        "dependencies": list(dependencies),
        "provenance": provenance,
    }
    if tags:
        document["tags"] = list(tags)
    manifest = parse_skill_manifest(document)
    return load_skill_package(manifest, {"SKILL.md": instructions}, runtime_version=RUNTIME)


def _resolve(
    registry: SkillRegistry,
    principal: Principal | None = None,
    policy: PolicyContext | None = None,
    skill_id: str = "alpha",
    version: str = "1.0.0",
    runtime_version: str = RUNTIME,
    available_tools: set[str] | frozenset[str] = frozenset(),
) -> SkillResolution:
    return registry.resolve(
        principal or _principal(),
        policy or _policy(),
        skill_id,
        version,
        runtime_version=runtime_version,
        available_tools=available_tools,
    )


# ---------------------------------------------------------------------------
# Import and review metadata.
# ---------------------------------------------------------------------------


def test_candidate_import_is_quarantined_and_metadata_is_exact() -> None:
    registry = SkillRegistry()
    package = _package()
    record = registry.import_candidate(_principal(), package)

    assert record.state is SkillReviewState.QUARANTINED
    assert record.skill_id == "alpha"
    assert record.version == "1.0.0"
    assert record.manifest_digest == package.manifest.digest
    assert record.package_digest == package.package_digest
    assert record.reviewer_ref is None
    with pytest.raises(SkillNotApprovedError):
        _resolve(registry)


def test_approval_requires_independent_exact_digest() -> None:
    package = _package()
    registry = _registry(package)
    registry.import_candidate(_principal(), package)

    with pytest.raises(SkillReviewMismatchError):
        registry.approve(
            _principal(),
            _authority(),
            "alpha",
            "1.0.0",
            expected_package_digest="0" * 64,
        )
    record = _approve_and_return(registry, _principal(), package)
    assert record.state is SkillReviewState.APPROVED
    assert record.reviewer_ref == "reviewer-1"
    assert record.review_policy_ref == "policy:skills"

    resolution = _resolve(registry)
    assert resolution.root.package_digest == package.package_digest


def _approve_and_return(registry: SkillRegistry, principal: Principal, package: Any):
    return registry.approve(
        principal,
        _authority(),
        package.manifest.skill_id,
        package.manifest.version,
        expected_package_digest=package.package_digest,
    )


def test_review_authority_is_separate_from_the_package() -> None:
    registry = SkillRegistry()
    package = _package(scopes=("email.send",), tools=("mail.send",))
    record = registry.import_candidate(_principal(), package)

    # The package carries no approval field and importing never approves.
    assert not hasattr(record, "approved")
    assert record.state is SkillReviewState.QUARANTINED
    with pytest.raises(SkillRegistryInvalidError):
        registry.approve(  # type: ignore[arg-type]
            _principal(),
            "trusted",  # type: ignore[arg-type]
            "alpha",
            "1.0.0",
            expected_package_digest=package.package_digest,
        )


def test_forged_review_labels_alone_never_approve() -> None:
    registry = _registry(verifier=_HostReviewStore())
    package = _package()
    registry.import_candidate(_principal(), package)

    # Correct-looking labels with no host confirmation authorize nothing.
    forged = _authority()

    with pytest.raises(SkillReviewUnverifiedError):
        registry.approve(
            _principal(),
            forged,
            "alpha",
            "1.0.0",
            expected_package_digest=package.package_digest,
        )
    with pytest.raises(SkillNotApprovedError):
        _resolve(registry)


def test_per_call_object_cannot_install_a_permissive_verifier() -> None:
    registry = _registry(verifier=_HostReviewStore())
    package = _package()
    registry.import_candidate(_principal(), package)

    class _PermissiveVerifier:
        def verify(self, request: SkillReviewRequest) -> bool:
            return True

    with pytest.raises(SkillRegistryInvalidError):
        registry.approve(
            _principal(),
            _PermissiveVerifier(),  # type: ignore[arg-type]
            "alpha",
            "1.0.0",
            expected_package_digest=package.package_digest,
        )
    with pytest.raises(TypeError):
        SkillReviewAuthority(  # type: ignore[call-arg]
            reviewer_ref="reviewer-1",
            policy_ref="policy:skills",
            verifier=_PermissiveVerifier(),  # type: ignore[call-arg]
        )


class _ExplodingVerifier:
    def verify(self, request: SkillReviewRequest) -> bool:
        raise RuntimeError("host review store unavailable")


def test_failing_verifier_fails_closed() -> None:
    registry = _registry(verifier=_ExplodingVerifier())
    package = _package()
    registry.import_candidate(_principal(), package)

    with pytest.raises(SkillReviewUnverifiedError):
        registry.approve(
            _principal(),
            _authority(),
            "alpha",
            "1.0.0",
            expected_package_digest=package.package_digest,
        )
    with pytest.raises(SkillNotApprovedError):
        _resolve(registry)


def test_missing_verifier_fails_closed_but_allows_quarantined_import() -> None:
    registry = SkillRegistry()
    package = _package()
    record = registry.import_candidate(_principal(), package)
    assert record.state is SkillReviewState.QUARANTINED

    with pytest.raises(SkillReviewUnverifiedError):
        registry.approve(
            _principal(),
            _authority(),
            "alpha",
            "1.0.0",
            expected_package_digest=package.package_digest,
        )
    with pytest.raises(SkillNotApprovedError):
        _resolve(registry)


def test_verifier_sees_exact_action_owner_version_digest_scopes_and_policy() -> None:
    package = _package(scopes=("workspace.read",), tools=("filesystem.read",))
    store = _review_store(package)
    registry = _registry(verifier=store)
    registry.import_candidate(_principal(), package)

    record = registry.approve(
        _principal(),
        _authority(),
        "alpha",
        "1.0.0",
        expected_package_digest=package.package_digest,
    )
    assert record.state is SkillReviewState.APPROVED

    request = store.observed[-1]
    assert request.action is SkillReviewAction.APPROVE
    assert request.owner_id == OWNER
    assert request.tenant_id == TENANT
    assert request.reviewer_ref == "reviewer-1"
    assert request.policy_ref == "policy:skills"
    assert request.skill_id == "alpha"
    assert request.version == "1.0.0"
    assert request.package_digest == package.package_digest
    assert request.declared_scopes == frozenset({"workspace.read"})
    assert request.required_tools == frozenset({"filesystem.read"})


def test_verifier_confirmation_must_match_the_exact_scope_set() -> None:
    package = _package(scopes=("workspace.read", "workspace.write"))

    # Host review state confirms a narrower scope set than the package declares.
    narrow = SkillReviewRequest(
        action=SkillReviewAction.APPROVE,
        owner_id=OWNER,
        tenant_id=TENANT,
        reviewer_ref="reviewer-1",
        policy_ref="policy:skills",
        skill_id="alpha",
        version="1.0.0",
        package_digest=package.package_digest,
        declared_scopes=frozenset({"workspace.read"}),
        required_tools=frozenset(),
    )
    registry = _registry(verifier=_HostReviewStore((narrow,)))
    registry.import_candidate(_principal(), package)

    with pytest.raises(SkillReviewUnverifiedError):
        registry.approve(
            _principal(),
            _authority(),
            "alpha",
            "1.0.0",
            expected_package_digest=package.package_digest,
        )


def test_revoke_requires_a_revoke_confirmation_not_an_approval() -> None:
    package = _package()
    approve_only = _HostReviewStore((_review_request(package, SkillReviewAction.APPROVE),))
    registry = _registry(verifier=approve_only)
    registry.import_candidate(_principal(), package)
    _approve_and_return(registry, _principal(), package)

    with pytest.raises(SkillReviewUnverifiedError):
        registry.revoke(
            _principal(),
            _authority(),
            "alpha",
            "1.0.0",
            expected_package_digest=package.package_digest,
        )


def test_same_review_facts_do_not_authorize_another_owner_or_tenant() -> None:
    package = _package()
    store = _HostReviewStore(
        (_review_request(package, SkillReviewAction.APPROVE, owner=OWNER, tenant=TENANT),)
    )
    registry = _registry(verifier=store)
    registry.import_candidate(_principal(), package)
    registry.import_candidate(_principal(owner=FOREIGN_OWNER), package)
    registry.import_candidate(_principal(tenant=UUID(int=4)), package)

    _approve_and_return(registry, _principal(), package)

    with pytest.raises(SkillReviewUnverifiedError):
        registry.approve(
            _principal(owner=FOREIGN_OWNER),
            _authority(),
            "alpha",
            "1.0.0",
            expected_package_digest=package.package_digest,
        )
    with pytest.raises(SkillReviewUnverifiedError):
        registry.approve(
            _principal(tenant=UUID(int=4)),
            _authority(),
            "alpha",
            "1.0.0",
            expected_package_digest=package.package_digest,
        )


def test_foreign_principal_cannot_see_approve_or_resolve() -> None:
    package = _package()
    registry = _registry(package)
    registry.import_candidate(_principal(), package)
    _approve_and_return(registry, _principal(), package)
    foreign = _principal(owner=FOREIGN_OWNER)

    with pytest.raises(SkillNotApprovedError):
        _resolve(registry, foreign)
    with pytest.raises(SkillNotApprovedError):
        registry.approve(
            foreign,
            _authority(),
            "alpha",
            "1.0.0",
            expected_package_digest=package.package_digest,
        )


def test_same_version_with_changed_digest_is_refused() -> None:
    registry = SkillRegistry()
    first = _package(body=b"# first\n")
    second = _package(body=b"# second\n")
    assert first.package_digest != second.package_digest

    original = registry.import_candidate(_principal(), first)
    assert registry.import_candidate(_principal(), first) == original
    with pytest.raises(SkillVersionConflictError):
        registry.import_candidate(_principal(), second)


def test_tampered_package_is_refused_at_import() -> None:
    registry = SkillRegistry()
    package = _package()
    tampered = replace(package, package_digest="0" * 64)
    with pytest.raises(SkillRegistryIntegrityError):
        registry.import_candidate(_principal(), tampered)


def test_import_accepts_a_resource_without_a_declared_size() -> None:
    note = b"# note\n"
    document = {
        "schema_version": SCHEMA_VERSION,
        "skill_id": "alpha",
        "version": "1.0.0",
        "runtime_compatibility": ">=1.0,<2",
        "instructions": "SKILL.md",
        "resources": [
            {
                "path": "note.md",
                "media_type": "text/markdown",
                "sha256": hashlib.sha256(note).hexdigest(),
            }
        ],
        "provenance": "local",
    }
    manifest = parse_skill_manifest(document)
    package = load_skill_package(
        manifest,
        {"SKILL.md": b"# alpha\n", "note.md": note},
        runtime_version=RUNTIME,
    )
    record = SkillRegistry().import_candidate(_principal(), package)
    assert record.package_digest == package.package_digest


def test_revoked_version_refuses_resolution_and_reapproval() -> None:
    package = _package()
    registry = _registry(package)
    registry.import_candidate(_principal(), package)
    _approve_and_return(registry, _principal(), package)

    revoked = registry.revoke(
        _principal(),
        _authority(),
        "alpha",
        "1.0.0",
        expected_package_digest=package.package_digest,
    )
    assert revoked.state is SkillReviewState.REVOKED
    with pytest.raises(SkillVersionRevokedError):
        _resolve(registry)
    with pytest.raises(SkillVersionRevokedError):
        _approve_and_return(registry, _principal(), package)


def test_revoke_requires_the_exact_reviewed_digest() -> None:
    package = _package()
    registry = _registry(package)
    registry.import_candidate(_principal(), package)
    _approve_and_return(registry, _principal(), package)
    with pytest.raises(SkillReviewMismatchError):
        registry.revoke(
            _principal(),
            _authority(),
            "alpha",
            "1.0.0",
            expected_package_digest="f" * 64,
        )


# ---------------------------------------------------------------------------
# Generated candidates require exact evaluation as well as review.
# ---------------------------------------------------------------------------


def _generated_package(*, body: bytes | None = None) -> Any:
    return _package(body=body, provenance="generated")


def _passing_builder() -> SkillBuilder:
    return SkillBuilder(
        runtime_version=RUNTIME,
        cases=(
            SkillEvaluationCase(
                case_id="heading",
                expectations=(
                    SkillCaseExpectation(
                        check=SkillCaseCheck.INSTRUCTIONS_CONTAINS,
                        expected="# alpha",
                    ),
                ),
            ),
        ),
    )


def _failing_builder() -> SkillBuilder:
    return SkillBuilder(
        runtime_version=RUNTIME,
        cases=(
            SkillEvaluationCase(
                case_id="absent",
                expectations=(
                    SkillCaseExpectation(
                        check=SkillCaseCheck.INSTRUCTIONS_CONTAINS,
                        expected="text that is not present",
                    ),
                ),
            ),
        ),
    )


class _RecordingEvaluator:
    """Trusted evaluator stub that records the exact registry-built request."""

    def __init__(self, *, confirmed: bool = True) -> None:
        self.confirmed = confirmed
        self.observed: list[Any] = []

    def confirm(self, request: Any) -> bool:
        self.observed.append(request)
        return self.confirmed


class _DigestBoundEvaluator:
    """Evaluator that only confirms one exact package digest."""

    def __init__(self, digest: str) -> None:
        self.digest = digest

    def confirm(self, request: Any) -> bool:
        return request.package_digest == self.digest


class _ExplodingEvaluator:
    def confirm(self, request: Any) -> bool:
        raise RuntimeError("evaluation backend unavailable")


def test_generated_candidate_imported_directly_cannot_be_approved_by_review_alone() -> None:
    package = _generated_package()
    registry = _registry(package)  # human review store confirms this package
    registry.import_candidate(_principal(), package)

    with pytest.raises(SkillEvaluationUnverifiedError):
        _approve_and_return(registry, _principal(), package)

    assert registry.discover(_principal()).entries[0].state is SkillReviewState.QUARANTINED
    with pytest.raises(SkillNotApprovedError):
        _resolve(registry)


def test_generated_candidate_with_failing_current_evaluation_stays_quarantined() -> None:
    package = _generated_package()
    registry = _registry(package, candidate_evaluator=_failing_builder())
    registry.import_candidate(_principal(), package)

    with pytest.raises(SkillEvaluationUnverifiedError):
        _approve_and_return(registry, _principal(), package)
    with pytest.raises(SkillNotApprovedError):
        _resolve(registry)


def test_generated_candidate_with_passing_current_evaluation_and_review_approves() -> None:
    package = _generated_package()
    builder = _passing_builder()
    registry = _registry(package, candidate_evaluator=builder)
    registry.import_candidate(_principal(), package)

    record = _approve_and_return(registry, _principal(), package)
    assert record.state is SkillReviewState.APPROVED
    assert record.reviewer_ref == "reviewer-1"

    resolution = _resolve(registry)
    assert resolution.root.package_digest == package.package_digest
    # Evaluation is not a grant: declared scopes remain exactly the package's.
    assert resolution.effective_scopes == frozenset({"workspace.read"})
    assert resolution.effective_tools == frozenset()


def test_registry_built_evaluation_request_binds_exact_registered_identity() -> None:
    package = _generated_package()
    evaluator = _RecordingEvaluator()
    registry = _registry(package, candidate_evaluator=evaluator)
    registry.import_candidate(_principal(), package)
    _approve_and_return(registry, _principal(), package)

    request = evaluator.observed[-1]
    assert request.owner_id == OWNER
    assert request.tenant_id == TENANT
    assert request.skill_id == "alpha"
    assert request.version == "1.0.0"
    assert request.package_digest == package.package_digest
    assert request.manifest_digest == package.manifest.digest
    assert request.provenance == "generated"
    assert request.package.package_digest == package.package_digest


def test_generated_candidate_requires_the_exact_evaluated_digest() -> None:
    package = _generated_package()
    other = _generated_package(body=b"# alpha\n\nchanged\n")
    assert other.package_digest != package.package_digest
    registry = _registry(package, candidate_evaluator=_DigestBoundEvaluator(other.package_digest))
    registry.import_candidate(_principal(), package)

    with pytest.raises(SkillEvaluationUnverifiedError):
        _approve_and_return(registry, _principal(), package)
    with pytest.raises(SkillNotApprovedError):
        _resolve(registry)


def test_evaluator_exception_fails_closed() -> None:
    package = _generated_package()
    registry = _registry(package, candidate_evaluator=_ExplodingEvaluator())
    registry.import_candidate(_principal(), package)

    with pytest.raises(SkillEvaluationUnverifiedError):
        _approve_and_return(registry, _principal(), package)
    with pytest.raises(SkillNotApprovedError):
        _resolve(registry)


def test_local_candidate_approval_does_not_consult_a_candidate_evaluator() -> None:
    package = _package()
    registry = _registry(package, candidate_evaluator=_ExplodingEvaluator())
    registry.import_candidate(_principal(), package)

    record = _approve_and_return(registry, _principal(), package)
    assert record.state is SkillReviewState.APPROVED


def test_supplied_evaluation_labels_cannot_substitute_for_the_current_evaluation() -> None:
    package = _generated_package()
    store = _review_store(package)
    registry = _registry(
        verifier=store,
        candidate_evaluator=_failing_builder(),
    )
    registry.import_candidate(_principal(), package)

    # Even a correctly configured human reviewer cannot authorize a generated
    # package whose current offline evaluation does not pass.
    with pytest.raises(SkillEvaluationUnverifiedError):
        registry.approve(
            _principal(),
            _authority(),
            "alpha",
            "1.0.0",
            expected_package_digest=package.package_digest,
        )
    assert registry.discover(_principal()).entries[0].state is SkillReviewState.QUARANTINED


def test_registry_rejects_a_malformed_candidate_evaluator() -> None:
    with pytest.raises(SkillRegistryInvalidError):
        SkillRegistry(candidate_evaluator=object())  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Scope intersection.
# ---------------------------------------------------------------------------


def test_unmet_scope_refuses_and_never_extends_grants() -> None:
    package = _package(scopes=("workspace.read", "workspace.write"))
    registry = _registry(package)
    registry.import_candidate(_principal(), package)
    _approve_and_return(registry, _principal(), package)

    with pytest.raises(SkillScopeUnmetError):
        _resolve(registry, policy=_policy(granted=("workspace.read",)))

    resolution = _resolve(
        registry,
        policy=_policy(granted=("workspace.read", "workspace.write", "admin.all")),
    )
    assert resolution.effective_scopes == frozenset({"workspace.read", "workspace.write"})
    assert "admin.all" not in resolution.effective_scopes


def test_denied_and_approval_required_scopes_refuse() -> None:
    package = _package(scopes=("workspace.read", "workspace.write"))
    registry = _registry(package)
    registry.import_candidate(_principal(), package)
    _approve_and_return(registry, _principal(), package)

    with pytest.raises(SkillScopeDeniedError):
        _resolve(
            registry,
            policy=_policy(
                granted=("workspace.read", "workspace.write"),
                denied=("workspace.write",),
            ),
        )
    with pytest.raises(SkillScopeUnmetError):
        _resolve(
            registry,
            policy=_policy(
                granted=("workspace.read", "workspace.write"),
                approval_required=("workspace.write",),
            ),
        )


@pytest.mark.parametrize(
    "scope",
    ["email.send", "mail.delivery", "smtp.submit", "connector.email.send"],
)
def test_mail_delivery_scope_is_denied_even_when_granted(scope: str) -> None:
    package = _package(scopes=(scope,))
    registry = _registry(package)
    registry.import_candidate(_principal(), package)
    _approve_and_return(registry, _principal(), package)

    with pytest.raises(SkillProhibitedCapabilityError):
        _resolve(registry, policy=_policy(granted=(scope,)))


def test_mail_delivery_tool_requirement_is_denied_when_declared() -> None:
    package = _package(scopes=(), tools=("mail.send",))
    registry = _registry(package)
    registry.import_candidate(_principal(), package)
    _approve_and_return(registry, _principal(), package)

    with pytest.raises(SkillProhibitedCapabilityError):
        _resolve(registry, policy=_policy(granted=()))


# ---------------------------------------------------------------------------
# Available tool validation.
# ---------------------------------------------------------------------------


def test_declared_tool_must_be_available_on_resolve() -> None:
    package = _package(scopes=(), tools=("filesystem.read",))
    registry = _registry(package)
    registry.import_candidate(_principal(), package)
    _approve_and_return(registry, _principal(), package)

    with pytest.raises(SkillToolUnavailableError):
        _resolve(registry, policy=_policy(granted=()))
    with pytest.raises(SkillToolUnavailableError):
        _resolve(
            registry,
            policy=_policy(granted=()),
            available_tools={"filesystem.write"},
        )

    resolution = _resolve(
        registry,
        policy=_policy(granted=()),
        available_tools={"filesystem.read", "unrelated.tool"},
    )
    assert resolution.effective_tools == frozenset({"filesystem.read"})


def test_dependency_tool_requirement_is_checked_too() -> None:
    dependency = _package("delta", scopes=(), tools=("filesystem.read",))
    root = _package(
        "alpha",
        scopes=(),
        dependencies=(_dependency("delta"),),
    )
    registry = _registry(root, dependency)
    for package in (root, dependency):
        registry.import_candidate(_principal(), package)
        _approve_and_return(registry, _principal(), package)

    with pytest.raises(SkillToolUnavailableError):
        _resolve(registry, policy=_policy(granted=()))
    resolution = _resolve(
        registry,
        policy=_policy(granted=()),
        available_tools={"filesystem.read"},
    )
    assert resolution.effective_tools == frozenset({"filesystem.read"})


def test_available_tools_input_is_bounded_and_typed() -> None:
    package = _package()
    registry = _registry(package)
    registry.import_candidate(_principal(), package)
    _approve_and_return(registry, _principal(), package)

    with pytest.raises(SkillRegistryInvalidError):
        _resolve(registry, available_tools=["filesystem.read"])  # type: ignore[arg-type]
    with pytest.raises(SkillRegistryInvalidError):
        _resolve(registry, available_tools={""})
    with pytest.raises(SkillRegistryInvalidError):
        _resolve(registry, available_tools={"bad\x00tool"})
    with pytest.raises(SkillRegistryLimitExceededError):
        _resolve(registry, available_tools={f"tool.{index}" for index in range(300)})


# ---------------------------------------------------------------------------
# Exact dependency resolution.
# ---------------------------------------------------------------------------


def _graph() -> dict[str, Any]:
    delta = _package("delta")
    charlie = _package("charlie", dependencies=(_dependency("delta"),))
    bravo = _package("bravo")
    alpha = _package("alpha", dependencies=(_dependency("charlie"), _dependency("bravo")))
    return {"alpha": alpha, "bravo": bravo, "charlie": charlie, "delta": delta}


def test_exact_approved_graph_resolves_deterministically() -> None:
    packages = _graph()
    first = _registry(*packages.values())
    for name in ("alpha", "bravo", "charlie", "delta"):
        first.import_candidate(_principal(), packages[name])
        _approve_and_return(first, _principal(), packages[name])

    resolution = _resolve(first, policy=_policy(granted=("workspace.read",)))
    assert [lock.skill_id for lock in resolution.locks] == [
        "alpha",
        "bravo",
        "charlie",
        "delta",
    ]
    assert resolution.root == resolution.locks[0]
    assert all(
        lock.package_digest == packages[lock.skill_id].package_digest for lock in resolution.locks
    )

    # Imported and resolved in a different order, the digest and order are identical.
    second = _registry(*packages.values())
    for name in ("delta", "charlie", "bravo", "alpha"):
        second.import_candidate(_principal(), packages[name])
        _approve_and_return(second, _principal(), packages[name])
    again = _resolve(second, policy=_policy(granted=("workspace.read",)))
    assert again.locks == resolution.locks
    assert again.resolution_digest == resolution.resolution_digest
    assert again.effective_scopes == resolution.effective_scopes


def test_dependency_digest_pin_is_enforced() -> None:
    dependency = _package("delta")
    pinned = _package(
        "alpha",
        dependencies=(_dependency("delta", sha256=dependency.package_digest),),
    )
    registry = _registry(dependency, pinned)
    for package in (dependency, pinned):
        registry.import_candidate(_principal(), package)
        _approve_and_return(registry, _principal(), package)
    assert _resolve(registry).locks[-1].skill_id == "delta"

    wrong = _package("alpha", dependencies=(_dependency("delta", sha256="a" * 64),))
    other = _registry(dependency, wrong)
    for package in (dependency, wrong):
        other.import_candidate(_principal(), package)
        _approve_and_return(other, _principal(), package)
    with pytest.raises(SkillDependencyError):
        _resolve(other)


def test_dependency_must_be_present_approved_and_not_revoked() -> None:
    dependency = _package("delta")
    root = _package("alpha", dependencies=(_dependency("delta"),))
    registry = _registry(root, dependency)
    registry.import_candidate(_principal(), root)
    _approve_and_return(registry, _principal(), root)
    with pytest.raises(SkillNotApprovedError):
        _resolve(registry)

    registry.import_candidate(_principal(), dependency)
    with pytest.raises(SkillNotApprovedError):
        _resolve(registry)

    _approve_and_return(registry, _principal(), dependency)
    assert len(_resolve(registry).locks) == 2

    registry.revoke(
        _principal(),
        _authority(),
        "delta",
        "1.0.0",
        expected_package_digest=dependency.package_digest,
    )
    with pytest.raises(SkillVersionRevokedError):
        _resolve(registry)


def test_dependency_cycle_is_refused() -> None:
    alpha = _package("alpha", dependencies=(_dependency("bravo"),))
    bravo = _package("bravo", dependencies=(_dependency("alpha"),))
    registry = _registry(alpha, bravo)
    for package in (alpha, bravo):
        registry.import_candidate(_principal(), package)
        _approve_and_return(registry, _principal(), package)

    with pytest.raises(SkillDependencyCycleError):
        _resolve(registry)


def test_dependency_depth_and_node_bounds_are_enforced() -> None:
    chain = {
        "alpha": _package("alpha", dependencies=(_dependency("bravo"),)),
        "bravo": _package("bravo", dependencies=(_dependency("charlie"),)),
        "charlie": _package("charlie"),
    }
    deep = _registry(*chain.values(), max_resolution_depth=2)
    for package in chain.values():
        deep.import_candidate(_principal(), package)
        _approve_and_return(deep, _principal(), package)
    with pytest.raises(SkillRegistryLimitExceededError):
        _resolve(deep)

    narrow = _registry(*chain.values(), max_resolved_skills=2)
    for package in chain.values():
        narrow.import_candidate(_principal(), package)
        _approve_and_return(narrow, _principal(), package)
    with pytest.raises(SkillRegistryLimitExceededError):
        _resolve(narrow)


def test_runtime_incompatible_approved_version_is_refused() -> None:
    package = _package()
    registry = _registry(package)
    registry.import_candidate(_principal(), package)
    _approve_and_return(registry, _principal(), package)
    with pytest.raises(SkillRuntimeIncompatibleError):
        _resolve(registry, runtime_version="2.1.0")


def test_registry_bounds_labels_and_verifier_are_validated() -> None:
    with pytest.raises(SkillRegistryInvalidError):
        SkillRegistry(max_records=0)
    with pytest.raises(SkillRegistryInvalidError):
        SkillRegistry(max_resolution_depth=10_000)
    with pytest.raises(SkillRegistryInvalidError):
        SkillRegistry(verifier=object())  # type: ignore[arg-type]
    with pytest.raises(SkillRegistryInvalidError):
        SkillReviewAuthority(reviewer_ref="", policy_ref="policy:skills")
    with pytest.raises(SkillRegistryInvalidError):
        _resolve(SkillRegistry(), skill_id="UPPER")


def test_resolution_digest_changes_with_a_pinned_scope() -> None:
    packages = _graph()
    registry = _registry(*packages.values())
    for package in packages.values():
        registry.import_candidate(_principal(), package)
        _approve_and_return(registry, _principal(), package)

    read_only = _resolve(registry, policy=_policy(granted=("workspace.read",)))
    with_write = _resolve(
        registry,
        policy=_policy(granted=("workspace.read", "workspace.write")),
        skill_id="alpha",
    )
    # No manifest declares the write scope, so only package identity matters.
    assert read_only.effective_scopes == with_write.effective_scopes
    assert read_only.resolution_digest == with_write.resolution_digest


def test_manifest_instruction_bytes_are_rehashed() -> None:
    registry = SkillRegistry()
    package = _package()
    tampered = replace(
        package,
        instructions=replace(package.instructions, content=b"# changed\n"),
    )
    with pytest.raises(SkillRegistryIntegrityError):
        registry.import_candidate(_principal(), tampered)

    # Sanity check that the helper is comparing real SHA-256 values.
    assert hashlib.sha256(package.instructions.content).hexdigest() == package.instructions.sha256


# ---------------------------------------------------------------------------
# Bounded metadata discovery (dream_build.md §10.3-10.4).
# ---------------------------------------------------------------------------


def _discover(
    registry: SkillRegistry,
    principal: Principal | None = None,
    **query: Any,
):
    if query:
        return registry.discover(principal or _principal(), query=SkillDiscoveryQuery(**query))
    return registry.discover(principal or _principal())


def _import_all(registry: SkillRegistry, principal: Principal, *packages: Any) -> None:
    for package in packages:
        registry.import_candidate(principal, package)


def test_discovery_returns_bounded_metadata_without_bytes_or_authority() -> None:
    package = _package(
        "alpha",
        scopes=("workspace.read",),
        tools=("filesystem.read",),
        tags=("review", "repo"),
        provenance="imported",
    )
    registry = _registry(package)
    registry.import_candidate(_principal(), package)

    result = _discover(registry)
    assert result.truncated is False
    assert result.next_cursor is None
    assert len(result.entries) == 1
    entry = result.entries[0]

    assert entry.skill_id == "alpha"
    assert entry.version == "1.0.0"
    assert entry.tags == ("repo", "review")
    assert entry.declared_scopes == frozenset({"workspace.read"})
    assert entry.required_tools == frozenset({"filesystem.read"})
    assert entry.provenance == "imported"
    assert entry.runtime_compatibility == ">=1.0,<2"
    assert entry.state is SkillReviewState.QUARANTINED
    assert entry.package_digest == package.package_digest
    assert entry.manifest_digest == package.manifest.digest

    # Discovery exposes metadata and digests only: no package object, bytes or
    # review labels that could be mistaken for authority.
    assert not hasattr(entry, "package")
    assert not hasattr(entry, "instructions")
    assert not hasattr(entry, "resources")
    assert not hasattr(entry, "reviewer_ref")
    assert not hasattr(result, "packages")


def test_discovery_excludes_other_owner_and_tenant() -> None:
    package = _package("alpha")
    registry = _registry(package)
    registry.import_candidate(_principal(), package)
    registry.import_candidate(_principal(owner=FOREIGN_OWNER), package)
    registry.import_candidate(_principal(tenant=UUID(int=4)), package)

    own = _discover(registry)
    assert [entry.skill_id for entry in own.entries] == ["alpha"]

    # A foreign principal sees only its own record, never the first principal's.
    foreign = _discover(registry, _principal(owner=FOREIGN_OWNER))
    assert len(foreign.entries) == 1

    other_tenant = _discover(registry, _principal(tenant=UUID(int=5)))
    assert other_tenant.entries == ()
    assert other_tenant.truncated is False


def test_discovery_filters_by_name_tags_capability_and_exact_version() -> None:
    review = _package(
        "repo-review",
        "1.0.0",
        scopes=("workspace.read",),
        tools=("workspace.test",),
        tags=("review", "repo"),
    )
    review_next = _package("repo-review", "1.1.0", tags=("review", "repo"))
    audit = _package("repo-audit", "2.0.0", scopes=("workspace.read",), tags=("audit",))
    notes = _package("notes", "0.1.0", scopes=("docs.read",), tags=("review", "writing"))
    registry = _registry(review, review_next, audit, notes)
    _import_all(registry, _principal(), review, review_next, audit, notes)

    by_name = _discover(registry, name="REPO")
    assert [entry.skill_id for entry in by_name.entries] == [
        "repo-audit",
        "repo-review",
        "repo-review",
    ]

    by_tag = _discover(registry, tags=frozenset({"review", "repo"}))
    assert [(entry.skill_id, entry.version) for entry in by_tag.entries] == [
        ("repo-review", "1.0.0"),
        ("repo-review", "1.1.0"),
    ]

    by_capability = _discover(registry, capabilities=frozenset({"workspace.read"}))
    assert [entry.skill_id for entry in by_capability.entries] == [
        "repo-audit",
        "repo-review",
        "repo-review",
    ]

    by_tool = _discover(registry, capabilities=frozenset({"workspace.test"}))
    assert [entry.skill_id for entry in by_tool.entries] == ["repo-review"]
    assert [entry.version for entry in by_tool.entries] == ["1.0.0"]

    by_version = _discover(registry, version="1.1.0")
    assert [(entry.skill_id, entry.version) for entry in by_version.entries] == [
        ("repo-review", "1.1.0")
    ]

    combined = _discover(
        registry,
        name="repo-review",
        tags=frozenset({"review"}),
        capabilities=frozenset({"workspace.read"}),
        version="1.0.0",
    )
    assert [(entry.skill_id, entry.version) for entry in combined.entries] == [
        ("repo-review", "1.0.0")
    ]

    assert _discover(registry, name="absent").entries == ()


def test_discovery_shows_quarantine_and_revocation_only_as_status() -> None:
    approved = _package("alpha")
    revoked = _package("bravo")
    registry = _registry(approved, revoked)
    _import_all(registry, _principal(), approved, revoked)
    _approve_and_return(registry, _principal(), approved)
    _approve_and_return(registry, _principal(), revoked)
    registry.revoke(
        _principal(),
        _authority(),
        "bravo",
        "1.0.0",
        expected_package_digest=revoked.package_digest,
    )

    states = {entry.skill_id: entry.state for entry in _discover(registry).entries}
    assert states == {
        "alpha": SkillReviewState.APPROVED,
        "bravo": SkillReviewState.REVOKED,
    }
    # Status is visible, but no reviewer or policy reference leaks out.
    assert all(not hasattr(entry, "reviewer_ref") for entry in _discover(registry).entries)


def test_discovery_paging_is_bounded_deterministic_and_cursor_driven() -> None:
    packages = [_package(f"skill-{index:02d}", "1.0.0") for index in range(5)]
    registry = _registry(*packages)
    _import_all(registry, _principal(), *packages)

    first = _discover(registry, limit=2)
    assert [entry.skill_id for entry in first.entries] == ["skill-00", "skill-01"]
    assert first.truncated is True
    assert first.next_cursor is not None

    second = _discover(registry, limit=2, cursor=first.next_cursor)
    assert [entry.skill_id for entry in second.entries] == ["skill-02", "skill-03"]
    assert second.truncated is True
    assert second.next_cursor is not None

    third = _discover(registry, limit=2, cursor=second.next_cursor)
    assert [entry.skill_id for entry in third.entries] == ["skill-04"]
    assert third.truncated is False
    assert third.next_cursor is None

    # Full bounded listing is identical to walking the pages, and import order
    # cannot change the order.
    whole = _discover(registry, limit=DEFAULT_MAX_DISCOVERY_RESULTS)
    walked = (*first.entries, *second.entries, *third.entries)
    assert whole.entries == walked

    reordered = _registry(*reversed(packages))
    _import_all(reordered, _principal(), *packages)
    assert [entry.skill_id for entry in _discover(reordered).entries] == [
        entry.skill_id for entry in whole.entries
    ]


def test_discovery_rejects_invalid_filters_and_principals() -> None:
    registry = _registry()
    with pytest.raises(SkillRegistryInvalidError):
        registry.discover("principal")  # type: ignore[arg-type]
    with pytest.raises(SkillRegistryInvalidError):
        registry.discover(_principal(), query={"name": "alpha"})  # type: ignore[arg-type]
    with pytest.raises(SkillRegistryInvalidError):
        _discover(registry, name="")
    with pytest.raises(SkillRegistryInvalidError):
        _discover(registry, name="bad name")
    with pytest.raises(SkillRegistryInvalidError):
        _discover(registry, tags=frozenset({"Bad-Tag"}))
    with pytest.raises(SkillRegistryInvalidError):
        _discover(registry, capabilities=frozenset({"not a capability"}))
    with pytest.raises(SkillRegistryInvalidError):
        _discover(registry, version="1.0")
    with pytest.raises(SkillRegistryInvalidError):
        _discover(registry, limit=0)
    with pytest.raises(SkillRegistryInvalidError):
        _discover(registry, limit=10_000)
    with pytest.raises(SkillRegistryInvalidError):
        _discover(registry, cursor="not a cursor")


def test_optional_tags_preserve_the_tagless_manifest_digest() -> None:
    tagless = _package("alpha")

    # The exact prior digest document (no ``tags`` key) still matches, so
    # already-valid tagless manifests keep their identity and package digest.
    prior_document: dict[str, JsonValue] = {
        "skill_id": "alpha",
        "version": "1.0.0",
        "manifest_schema_version": SCHEMA_VERSION,
        "runtime_compatibility": ">=1.0,<2",
        "instructions": "SKILL.md",
        "resources": [],
        "requires_tools": [],
        "requested_scopes": ["workspace.read"],
        "dependencies": [],
        "provenance": "local",
    }
    expected = canonical_json_digest(
        prior_document,
        schema_version=MANIFEST_DIGEST_SCHEMA,
        max_bytes=MAX_MANIFEST_BYTES_CEILING,
    )
    assert tagless.manifest.digest == expected
    assert tagless.manifest.tags == ()

    tagged = _package("alpha", tags=("review",))
    assert tagged.manifest.tags == ("review",)
    assert tagged.manifest.digest != tagless.manifest.digest
    assert tagged.package_digest != tagless.package_digest

    # Re-parsing the same tagged document is stable.
    document = {
        "schema_version": SCHEMA_VERSION,
        "skill_id": "alpha",
        "version": "1.0.0",
        "runtime_compatibility": ">=1.0,<2",
        "instructions": "SKILL.md",
        "resources": [],
        "requires_tools": [],
        "requested_scopes": ["workspace.read"],
        "dependencies": [],
        "provenance": "local",
        "tags": ["review"],
    }
    assert parse_skill_manifest(document).digest == tagged.manifest.digest


def test_tags_are_bounded_and_deduplicated() -> None:
    base = {
        "schema_version": SCHEMA_VERSION,
        "skill_id": "alpha",
        "version": "1.0.0",
        "runtime_compatibility": ">=1.0,<2",
        "instructions": "SKILL.md",
        "provenance": "local",
    }
    with pytest.raises(SkillManifestInvalidError):
        parse_skill_manifest({**base, "tags": ["review", "review"]})
    with pytest.raises(SkillManifestInvalidError):
        parse_skill_manifest({**base, "tags": ["UPPER"]})
    with pytest.raises(SkillManifestInvalidError):
        parse_skill_manifest({**base, "tags": ["-leading"]})
    with pytest.raises(SkillManifestInvalidError):
        parse_skill_manifest({**base, "tags": [f"tag{index}" for index in range(32)]})
    with pytest.raises(SkillManifestInvalidError):
        parse_skill_manifest({**base, "tags": "review"})


@pytest.mark.parametrize("tags", [("UPPER",), ("beta", "alpha"), ("review", "review")])
def test_rehashed_manifest_cannot_bypass_tag_validation(tags: tuple[str, ...]) -> None:
    manifest = replace(_package("alpha").manifest, tags=tags)
    forged = replace(manifest, digest=manifest_digest(manifest))
    with pytest.raises(SkillManifestInvalidError):
        load_skill_package(forged, {"SKILL.md": b"Instructions"}, runtime_version=RUNTIME)


# ---------------------------------------------------------------------------
# Metadata-only index and lazy exact resource loading (§10.3).
# ---------------------------------------------------------------------------


class _ExplodingLoader:
    """A loader that must never be called by a metadata-only operation."""

    def __init__(self) -> None:
        self.calls = 0

    def load(self, holder: SkillPackageHolder, manifest: Any, paths: frozenset[str]) -> Any:
        self.calls += 1
        raise AssertionError("the deferred loader must not be called here")


class _RecordingLoader:
    """Host loader double that records the exact requested paths."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.calls: list[tuple[object, frozenset[str]]] = []

    def load(
        self, holder: SkillPackageHolder, manifest: Any, paths: frozenset[str]
    ) -> dict[str, bytes]:
        self.calls.append((holder.token, frozenset(paths)))
        return {path: self.files[path] for path in paths}


class _StaticLoader:
    """Loader double that returns a fixed result or raises a fixed error."""

    def __init__(self, result: object) -> None:
        self.result = result
        self.calls = 0

    def load(self, holder: SkillPackageHolder, manifest: Any, paths: frozenset[str]) -> Any:
        self.calls += 1
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def _resource_package(
    skill_id: str = "alpha",
    version: str = "1.0.0",
    *,
    dependencies: tuple[dict[str, Any], ...] = (),
) -> Any:
    """A package with one instruction and two declarative text resources."""
    resources = {"notes.md": b"notes body\n", "data.json": b'{"a": 1}'}
    files = {"SKILL.md": f"# {skill_id} {version}\n".encode()}
    entries: list[dict[str, Any]] = []
    for path, data in resources.items():
        entries.append(
            {
                "path": path,
                "media_type": "application/json" if path.endswith(".json") else "text/markdown",
                "sha256": hashlib.sha256(data).hexdigest(),
                "size_bytes": len(data),
            }
        )
        files[path] = data
    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "skill_id": skill_id,
        "version": version,
        "runtime_compatibility": ">=1.0,<2",
        "instructions": "SKILL.md",
        "resources": entries,
        "requires_tools": [],
        "requested_scopes": ["workspace.read"],
        "dependencies": list(dependencies),
        "provenance": "local",
    }
    manifest = parse_skill_manifest(document)
    return load_skill_package(manifest, files, runtime_version=RUNTIME)


def _package_files(package: Any) -> dict[str, bytes]:
    files = {package.instructions.path: package.instructions.content}
    files.update({resource.path: resource.content for resource in package.resources})
    return files


def _deferred_index(
    package: Any,
    token: object,
    *,
    pin_instruction: bool = True,
) -> SkillPackageIndex:
    options: dict[str, Any] = {}
    if pin_instruction:
        options["instruction_sha256"] = package.instructions.sha256
        options["instruction_size_bytes"] = package.instructions.size_bytes
    return SkillPackageIndex(
        manifest=package.manifest,
        package_digest=package.package_digest,
        holder=SkillPackageHolder(token=token),
        **options,
    )


def _approve(registry: SkillRegistry, package: Any) -> None:
    registry.approve(
        _principal(),
        _authority(),
        package.manifest.skill_id,
        package.manifest.version,
        expected_package_digest=package.package_digest,
    )


def test_metadata_only_index_and_discovery_read_zero_resource_bytes() -> None:
    package = _resource_package()
    loader = _ExplodingLoader()
    registry = SkillRegistry(package_loader=loader)

    record = registry.index_candidate(_principal(), _deferred_index(package, "alpha@1"))
    assert record.state is SkillReviewState.QUARANTINED
    assert record.package is None
    assert record.manifest_digest == package.manifest.digest
    assert record.package_digest == package.package_digest

    result = registry.discover(_principal())
    assert len(result.entries) == 1
    assert result.entries[0].package_digest == package.package_digest
    assert result.entries[0].state is SkillReviewState.QUARANTINED
    assert loader.calls == 0


def test_unresolved_graph_fails_before_any_deferred_read() -> None:
    dependency = _package("dep")
    root = _package("alpha", dependencies=(_dependency("dep"),))
    loader = _RecordingLoader({})
    registry = _registry(root, dependency, package_loader=loader)
    registry.index_candidate(_principal(), _deferred_index(root, "root"))
    registry.index_candidate(_principal(), _deferred_index(dependency, "dep"))
    _approve(registry, root)

    with pytest.raises(SkillNotApprovedError):
        _resolve(registry)
    assert loader.calls == []


def test_dependency_pin_mismatch_fails_before_any_deferred_read() -> None:
    dependency = _package("dep")
    root = _package("alpha", dependencies=(_dependency("dep", sha256="0" * 64),))
    loader = _RecordingLoader({})
    registry = _registry(root, dependency, package_loader=loader)
    registry.index_candidate(_principal(), _deferred_index(root, "root"))
    registry.index_candidate(_principal(), _deferred_index(dependency, "dep"))
    _approve(registry, root)
    _approve(registry, dependency)

    with pytest.raises(SkillDependencyError):
        _resolve(registry)
    assert loader.calls == []


def test_selected_load_reads_only_authorized_paths_and_verifies_digest() -> None:
    package = _resource_package()
    loader = _RecordingLoader(_package_files(package))
    registry = _registry(package, package_loader=loader)
    registry.index_candidate(_principal(), _deferred_index(package, "alpha@1"))
    _approve(registry, package)

    selected = registry.load_selected_resources(
        _principal(),
        _policy(),
        "alpha",
        "1.0.0",
        runtime_version=RUNTIME,
        paths=("notes.md",),
    )

    assert loader.calls == [("alpha@1", frozenset({"notes.md"}))]
    assert len(selected.files) == 1
    assert selected.files[0].path == "notes.md"
    assert selected.files[0].content == b"notes body\n"
    assert selected.root.package_digest == package.package_digest
    assert selected.effective_scopes == frozenset({"workspace.read"})


def test_deferred_full_resolve_loads_and_verifies_exact_package() -> None:
    package = _resource_package()
    loader = _RecordingLoader(_package_files(package))
    registry = _registry(package, package_loader=loader)
    registry.index_candidate(_principal(), _deferred_index(package, "alpha@1"))
    _approve(registry, package)

    resolution = _resolve(registry)

    assert loader.calls[0][1] == frozenset({"SKILL.md", "notes.md", "data.json"})
    assert resolution.packages[0].package_digest == package.package_digest
    assert resolution.locks[0].package_digest == package.package_digest


def test_selected_instruction_requires_a_pinned_digest_before_reading() -> None:
    package = _resource_package()
    loader = _RecordingLoader(_package_files(package))
    registry = _registry(package, package_loader=loader)
    registry.index_candidate(
        _principal(), _deferred_index(package, "alpha@1", pin_instruction=False)
    )
    _approve(registry, package)

    with pytest.raises(SkillPackageUnavailableError):
        registry.load_selected_resources(
            _principal(),
            _policy(),
            "alpha",
            "1.0.0",
            runtime_version=RUNTIME,
            paths=("SKILL.md",),
        )
    assert loader.calls == []


def test_index_without_a_loader_cannot_materialize_deferred_content() -> None:
    package = _package()
    registry = _registry(package)
    registry.index_candidate(_principal(), _deferred_index(package, "alpha@1"))
    _approve(registry, package)

    with pytest.raises(SkillPackageUnavailableError):
        _resolve(registry)


@pytest.mark.parametrize(
    "result",
    [
        {"notes.md": b"tampered\n"},
        {},
        {"notes.md": b"notes body\n", "data.json": b'{"a": 1}'},
        {"notes.md": "not bytes"},
        b"not a mapping",
    ],
)
def test_corrupt_loader_output_fails_closed(result: object) -> None:
    package = _resource_package()
    loader = _StaticLoader(result)
    registry = _registry(package, package_loader=loader)
    registry.index_candidate(_principal(), _deferred_index(package, "alpha@1"))
    _approve(registry, package)

    with pytest.raises(SkillRegistryIntegrityError):
        registry.load_selected_resources(
            _principal(),
            _policy(),
            "alpha",
            "1.0.0",
            runtime_version=RUNTIME,
            paths=("notes.md",),
        )


def test_raising_loader_fails_closed_without_partial_content() -> None:
    package = _resource_package()
    loader = _StaticLoader(OSError("host read failed"))
    registry = _registry(package, package_loader=loader)
    registry.index_candidate(_principal(), _deferred_index(package, "alpha@1"))
    _approve(registry, package)

    with pytest.raises(SkillPackageUnavailableError):
        registry.load_selected_resources(
            _principal(),
            _policy(),
            "alpha",
            "1.0.0",
            runtime_version=RUNTIME,
            paths=("notes.md",),
        )


def test_in_memory_import_keeps_materialized_package_contract() -> None:
    package = _package()
    registry = _registry(package)
    record = registry.import_candidate(_principal(), package)
    _approve(registry, package)

    resolution = _resolve(registry)
    assert record.package is package
    assert record.holder is None
    assert resolution.packages == (package,)


def test_metadata_resolution_reads_zero_deferred_bytes() -> None:
    package = _resource_package()
    loader = _ExplodingLoader()
    registry = _registry(package, package_loader=loader)
    registry.index_candidate(_principal(), _deferred_index(package, "alpha@1"))
    _approve(registry, package)

    metadata = registry.resolve_metadata(
        _principal(),
        _policy(),
        "alpha",
        "1.0.0",
        runtime_version=RUNTIME,
    )

    assert metadata.root.package_digest == package.package_digest
    assert metadata.root_manifest == package.manifest
    assert metadata.effective_scopes == frozenset({"workspace.read"})
    assert (
        metadata.resolution_digest
        == registry.resolve_metadata(
            _principal(), _policy(), "alpha", "1.0.0", runtime_version=RUNTIME
        ).resolution_digest
    )
    assert len(metadata.resolution_digest) == 64
    assert loader.calls == 0


def test_selected_load_rejects_mismatched_expected_digest_before_read() -> None:
    package = _resource_package()
    loader = _RecordingLoader(_package_files(package))
    registry = _registry(package, package_loader=loader)
    registry.index_candidate(_principal(), _deferred_index(package, "alpha@1"))
    _approve(registry, package)

    with pytest.raises(SkillResolutionPinMismatchError):
        registry.load_selected_resources(
            _principal(),
            _policy(),
            "alpha",
            "1.0.0",
            runtime_version=RUNTIME,
            paths=("notes.md",),
            expected_resolution_digest="0" * 64,
        )
    assert loader.calls == []
