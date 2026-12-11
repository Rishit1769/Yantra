"""Focused tests for the bounded offline skill builder (dream_build.md §10.4).

Every candidate is built in memory. No network, model provider, tool executor,
filesystem substitution, persistence, review authority or activation path is
exercised, and no Windows parity evidence is claimed.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.skills import (
    DEFAULT_MAX_EVALUATION_CASES,
    MAX_EVALUATION_CASES_CEILING,
    SkillBuilder,
    SkillBuilderInvalidError,
    SkillBuilderLimitExceededError,
    SkillCandidateEvaluationRequest,
    SkillCaseCheck,
    SkillCaseExpectation,
    SkillEvaluationCase,
    SkillEvaluationEvidenceError,
    SkillEvaluationReport,
    SkillManifestInvalidError,
    SkillNotApprovedError,
    SkillPackageIntegrityError,
    SkillPackageInvalidError,
    SkillRegistry,
    SkillReviewState,
    load_skill_package,
    parse_skill_manifest,
    skill_package_files,
)
from yantra.tools.policy import PolicyContext

OWNER = UUID(int=1)
TENANT = UUID(int=2)
RUNTIME = "1.5.0"


def _principal() -> Principal:
    return Principal(
        owner_id=OWNER,
        tenant_id=TENANT,
        instance_id=UUID(int=9),
        channel="local",
        policy_ref="local:skills",
        trust_level=TrustLevel.STANDARD,
    )


def _policy(*, granted: tuple[str, ...] = ("workspace.read",)) -> PolicyContext:
    return PolicyContext(
        granted_scopes=frozenset(granted),
        denied_scopes=frozenset(),
        approval_required_scopes=frozenset(),
    )


def _document(
    *,
    skill_id: str = "alpha",
    version: str = "1.0.0",
    resources: tuple[dict[str, Any], ...] = (),
    tags: tuple[str, ...] = (),
    provenance: str = "local",
    scopes: tuple[str, ...] = ("workspace.read",),
    tools: tuple[str, ...] = (),
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "schema_version": "1",
        "skill_id": skill_id,
        "version": version,
        "runtime_compatibility": ">=1.0,<2",
        "instructions": "SKILL.md",
        "resources": list(resources),
        "requires_tools": list(tools),
        "requested_scopes": list(scopes),
        "dependencies": [],
        "provenance": provenance,
    }
    if tags:
        document["tags"] = list(tags)
    return document


def _resource(path: str, data: bytes, media_type: str = "text/markdown") -> dict[str, Any]:
    return {
        "path": path,
        "media_type": media_type,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
    }


def _base_files() -> dict[str, bytes]:
    return {
        "SKILL.md": b"# Alpha\n\nUse the checklist before review.\n",
        "checklist.md": b"- [ ] Read the diff\n- [ ] Summarize\n",
    }


def _base_manifest() -> dict[str, Any]:
    files = _base_files()
    return _document(
        resources=(_resource("checklist.md", files["checklist.md"]),),
        tags=("review",),
    )


def _builder(
    *,
    cases: tuple[SkillEvaluationCase, ...] | None = None,
    max_cases: int = DEFAULT_MAX_EVALUATION_CASES,
) -> SkillBuilder:
    return SkillBuilder(
        runtime_version=RUNTIME,
        cases=_passing_cases() if cases is None else cases,
        max_cases=max_cases,
    )


def _passing_cases() -> tuple[SkillEvaluationCase, ...]:
    return (
        SkillEvaluationCase(
            case_id="instructions-heading",
            expectations=(
                SkillCaseExpectation(
                    check=SkillCaseCheck.INSTRUCTIONS_CONTAINS, expected="# Alpha"
                ),
            ),
        ),
        SkillEvaluationCase(
            case_id="checklist-item",
            expectations=(
                SkillCaseExpectation(
                    check=SkillCaseCheck.RESOURCE_CONTAINS,
                    target="checklist.md",
                    expected="- [ ] Read the diff",
                ),
            ),
        ),
    )


def _generated_package(builder: SkillBuilder) -> Any:
    files = _base_files()
    document = _document(
        provenance="generated",
        scopes=("workspace.read",),
        resources=(_resource("checklist.md", files["checklist.md"]),),
    )
    return builder.build(document, files)


# ---------------------------------------------------------------------------
# Create and edit.
# ---------------------------------------------------------------------------


def test_build_binds_exact_files_and_matches_the_package_seam() -> None:
    builder = _builder()
    package = builder.build(_base_manifest(), _base_files())

    manifest = parse_skill_manifest(_base_manifest())
    expected = load_skill_package(manifest, _base_files(), runtime_version=RUNTIME)
    assert package.package_digest == expected.package_digest
    assert package.manifest.digest == expected.manifest.digest
    assert builder.verify(package).package_digest == package.package_digest


def test_ordinary_local_candidate_edit_makes_a_new_digest_and_quarantines() -> None:
    builder = _builder()
    package = builder.build(_base_manifest(), _base_files())
    files = skill_package_files(package)
    files["SKILL.md"] = b"# Alpha\n\nUse the checklist before review, twice.\n"

    edited = builder.edit(package, files=files)

    assert edited.package_digest != package.package_digest
    assert edited.manifest.digest == package.manifest.digest
    assert package.instructions.content == b"# Alpha\n\nUse the checklist before review.\n"

    registry = SkillRegistry()
    record = builder.import_candidate(registry, _principal(), edited)
    assert record.state is SkillReviewState.QUARANTINED
    assert record.package_digest == edited.package_digest
    with pytest.raises(SkillNotApprovedError):
        registry.resolve(
            _principal(),
            _policy(),
            "alpha",
            "1.0.0",
            runtime_version=RUNTIME,
        )


def test_editing_declarations_reuses_prior_files_and_is_deterministic() -> None:
    builder = _builder()
    package = builder.build(_base_manifest(), _base_files())
    document = _base_manifest()
    document["version"] = "1.0.1"

    edited = builder.edit(package, manifest=document)

    assert edited.manifest.version == "1.0.1"
    assert edited.package_digest != package.package_digest
    assert skill_package_files(edited) == skill_package_files(package)
    assert builder.edit(package).package_digest == package.package_digest


def test_editing_rejects_a_tampered_prior_package() -> None:
    builder = _builder()
    package = builder.build(_base_manifest(), _base_files())
    forged = replace(package, total_bytes=package.total_bytes + 1)

    with pytest.raises(SkillPackageIntegrityError):
        builder.edit(forged, files=skill_package_files(package))


def test_malformed_and_generated_packages_are_rejected() -> None:
    builder = _builder()
    unknown = _base_manifest()
    unknown["approved"] = True
    with pytest.raises(SkillManifestInvalidError):
        builder.build(unknown, _base_files())

    traversal = _document(resources=(_resource("../escape.md", b"x"),))
    with pytest.raises(SkillManifestInvalidError):
        builder.build(traversal, {"SKILL.md": b"# Alpha\n", "../escape.md": b"x"})

    with pytest.raises(SkillPackageInvalidError):
        builder.build(_document(), {"SKILL.md": b"#!/bin/sh\n"})

    with pytest.raises(SkillPackageInvalidError):
        builder.build(_document(), {"SKILL.md": b"# Alpha\n", "extra.md": b"x"})

    generated = _document(
        provenance="generated",
        resources=(_resource("checklist.md", b"actual"),),
    )
    with pytest.raises(SkillPackageIntegrityError):
        builder.build(generated, {"SKILL.md": b"# Alpha\n", "checklist.md": b"altered"})


# ---------------------------------------------------------------------------
# Bounded offline evaluation cases.
# ---------------------------------------------------------------------------


def test_cases_evaluate_actual_package_facts_independently() -> None:
    builder = _builder()
    package = builder.build(_base_manifest(), _base_files())
    report = builder.evaluate(package)

    assert report.passed is True
    assert report.package_digest == package.package_digest
    assert report.manifest_digest == package.manifest.digest
    assert report.cases_digest == builder.cases_digest
    assert tuple(outcome.case_id for outcome in report.outcomes) == (
        "checklist-item",
        "instructions-heading",
    )
    assert all(outcome.passed for outcome in report.outcomes)


def test_one_failing_case_does_not_short_circuit_the_others() -> None:
    cases = (
        SkillEvaluationCase(
            case_id="missing-resource",
            expectations=(
                SkillCaseExpectation(check=SkillCaseCheck.RESOURCE_PRESENT, target="missing.md"),
            ),
        ),
        _passing_cases()[0],
    )
    builder = _builder(cases=cases)
    package = builder.build(_base_manifest(), _base_files())

    report = builder.evaluate(package)

    assert report.passed is False
    assert [(item.case_id, item.passed) for item in report.outcomes] == [
        ("instructions-heading", True),
        ("missing-resource", False),
    ]


def test_empty_case_set_never_passes_and_bad_cases_are_refused() -> None:
    builder = _builder(cases=())
    package = builder.build(_base_manifest(), _base_files())
    report = builder.evaluate(package)
    assert report.passed is False
    assert report.outcomes == ()

    with pytest.raises(SkillBuilderInvalidError):
        _builder(max_cases=MAX_EVALUATION_CASES_CEILING + 1)

    duplicate = (_passing_cases()[0], _passing_cases()[0])
    with pytest.raises(SkillBuilderInvalidError):
        _builder(cases=duplicate)

    with pytest.raises(SkillBuilderInvalidError):
        SkillCaseExpectation(check=SkillCaseCheck.RESOURCE_PRESENT)

    with pytest.raises(SkillBuilderInvalidError):
        SkillCaseExpectation(
            check=SkillCaseCheck.MANIFEST_FIELD_EQUALS,
            target="requested_scopes",
            expected="workspace.write",
        )

    too_many = tuple(
        SkillEvaluationCase(
            case_id=f"case-{index}",
            expectations=(
                SkillCaseExpectation(check=SkillCaseCheck.INSTRUCTIONS_CONTAINS, expected="Alpha"),
            ),
        )
        for index in range(DEFAULT_MAX_EVALUATION_CASES + 1)
    )
    with pytest.raises(SkillBuilderLimitExceededError):
        _builder(cases=too_many)


def test_cases_digest_is_independent_of_configuration_order() -> None:
    first = _builder(cases=_passing_cases())
    second = _builder(cases=tuple(reversed(_passing_cases())))
    assert first.cases_digest == second.cases_digest


# ---------------------------------------------------------------------------
# Evidence binding and quarantine import.
# ---------------------------------------------------------------------------


def test_generated_candidate_requires_passing_exact_evidence() -> None:
    builder = _builder()
    registry = SkillRegistry()
    package = _generated_package(builder)

    with pytest.raises(SkillEvaluationEvidenceError):
        builder.import_candidate(registry, _principal(), package)
    assert registry.discover(_principal()).entries == ()

    report = builder.evaluate(package)
    assert report.passed is True
    record = builder.import_candidate(registry, _principal(), package, evidence=report)
    assert record.state is SkillReviewState.QUARANTINED
    assert record.package_digest == package.package_digest


def test_evidence_is_pinned_to_the_exact_package_and_case_set() -> None:
    builder = _builder()
    package = _generated_package(builder)
    report = builder.evaluate(package)

    edited_files = skill_package_files(package)
    edited_files["SKILL.md"] = b"# Alpha\n\nChanged.\n"
    edited = builder.edit(package, files=edited_files)
    with pytest.raises(SkillEvaluationEvidenceError):
        builder.import_candidate(SkillRegistry(), _principal(), edited, evidence=report)

    other_cases = _builder(
        cases=(
            SkillEvaluationCase(
                case_id="anything",
                expectations=(
                    SkillCaseExpectation(
                        check=SkillCaseCheck.INSTRUCTIONS_CONTAINS, expected="Alpha"
                    ),
                ),
            ),
        )
    )
    with pytest.raises(SkillEvaluationEvidenceError):
        other_cases.import_candidate(SkillRegistry(), _principal(), package, evidence=report)


def test_stale_or_failing_evidence_leaves_the_candidate_quarantined() -> None:
    builder = _builder()
    registry = SkillRegistry()
    package = _generated_package(builder)
    report = builder.evaluate(package)

    stale = replace(report, report_digest="f" * 64)
    with pytest.raises(SkillEvaluationEvidenceError):
        builder.import_candidate(registry, _principal(), package, evidence=stale)
    assert registry.discover(_principal()).entries == ()

    failing_cases = (
        SkillEvaluationCase(
            case_id="impossible",
            expectations=(
                SkillCaseExpectation(
                    check=SkillCaseCheck.INSTRUCTIONS_CONTAINS, expected="not present"
                ),
            ),
        ),
    )
    failing = _builder(cases=failing_cases)
    failing_package = _generated_package(failing)
    failing_report = failing.evaluate(failing_package)
    assert failing_report.passed is False
    with pytest.raises(SkillEvaluationEvidenceError):
        failing.import_candidate(registry, _principal(), failing_package, evidence=failing_report)
    assert registry.discover(_principal()).entries == ()


def test_evidence_supplied_for_local_candidates_must_still_be_exact() -> None:
    builder = _builder()
    package = builder.build(_base_manifest(), _base_files())
    report = builder.evaluate(package)

    record = builder.import_candidate(SkillRegistry(), _principal(), package, evidence=report)
    assert record.state is SkillReviewState.QUARANTINED

    other = _builder(cases=())
    with pytest.raises(SkillEvaluationEvidenceError):
        other.import_candidate(SkillRegistry(), _principal(), package, evidence=report)


# ---------------------------------------------------------------------------
# No capability elevation.
# ---------------------------------------------------------------------------


def test_builder_never_approves_widens_or_grants() -> None:
    builder = _builder()
    package = builder.build(_base_manifest(), _base_files())
    report = builder.evaluate(package)

    assert not hasattr(builder, "approve")
    assert not hasattr(builder, "revoke")
    assert not hasattr(report, "effective_scopes")
    assert not hasattr(report, "effective_tools")
    assert not hasattr(report, "approved")

    registry = SkillRegistry()
    record = builder.import_candidate(registry, _principal(), package, evidence=report)
    assert record.state is SkillReviewState.QUARANTINED
    assert record.package.manifest.requested_scopes == ("workspace.read",)

    with pytest.raises(SkillNotApprovedError):
        registry.resolve(
            _principal(),
            _policy(granted=("workspace.read",)),
            "alpha",
            "1.0.0",
            runtime_version=RUNTIME,
        )


def test_generated_candidate_cannot_elevate_its_declared_scopes_via_evidence() -> None:
    builder = _builder()
    package = _generated_package(builder)
    report = builder.evaluate(package)
    registry = SkillRegistry()
    record = builder.import_candidate(registry, _principal(), package, evidence=report)

    assert record.package.manifest.requested_scopes == ("workspace.read",)
    assert record.state is SkillReviewState.QUARANTINED
    assert isinstance(report, SkillEvaluationReport)


# ---------------------------------------------------------------------------
# Trusted candidate-evaluation port.
# ---------------------------------------------------------------------------


def _evaluation_request(package: Any) -> SkillCandidateEvaluationRequest:
    manifest = package.manifest
    return SkillCandidateEvaluationRequest(
        owner_id=OWNER,
        tenant_id=TENANT,
        skill_id=manifest.skill_id,
        version=manifest.version,
        package_digest=package.package_digest,
        manifest_digest=manifest.digest,
        provenance=manifest.provenance,
        package=package,
    )


def test_confirm_evaluates_current_package_and_ignores_other_objects() -> None:
    builder = _builder()
    package = _generated_package(builder)

    assert builder.confirm(object()) is False
    assert builder.confirm(_evaluation_request(package)) is True

    failing = _builder(
        cases=(
            SkillEvaluationCase(
                case_id="impossible",
                expectations=(
                    SkillCaseExpectation(
                        check=SkillCaseCheck.INSTRUCTIONS_CONTAINS, expected="absent text"
                    ),
                ),
            ),
        )
    )
    assert failing.confirm(_evaluation_request(package)) is False


def test_confirm_refuses_a_request_bound_to_another_digest_or_provenance() -> None:
    builder = _builder()
    package = _generated_package(builder)
    request = _evaluation_request(package)

    tampered = replace(request, package_digest="0" * 64)
    assert builder.confirm(tampered) is False

    local = builder.build(_base_manifest(), _base_files())
    assert builder.confirm(_evaluation_request(local)) is False
