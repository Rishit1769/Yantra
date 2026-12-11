"""Bounded, offline skill-candidate builder and evaluation (dream_build.md §10.4).

Scope
-----
This module is the developer-facing half of the skill engine: it creates or
edits an immutable candidate package, runs a host-configured set of bounded,
offline evaluation cases against the *actual* package facts and resources, and
imports the candidate into a :class:`~yantra.skills.registry.SkillRegistry`
where it starts quarantined.

* creation and editing reuse the validated manifest parser and package loader.
  Nothing is re-implemented here: a candidate is exactly a
  :class:`~yantra.skills.package.SkillPackage`, and editing produces a new
  immutable package with a new digest rather than mutating a prior version;
* evaluation cases are supplied by the trusted host, not by package bytes,
  model output or callers of the package. Each case is a small declarative
  assertion over inert package facts (instruction text, resource presence or
  text, an allow-listed manifest field, or a declared tag). Cases never run
  shell commands, import code, call a model/provider, open a network socket or
  invoke a tool;
* every evaluation is bounded (case count, expectations per case, matched text
  length) and deterministic. The report binds the exact package digest, the
  exact case-set digest and every outcome, and is digested canonically;
* a generated candidate must present separately produced, exact, passing
  evidence for the current package and case set before this adapter imports it.
  A stale, failing or absent report fails closed and the candidate is not
  imported. Local and imported candidates keep the existing hand-import path;
  when evidence is supplied for them it must still be exact and passing;
* importing never approves, activates, registers a tool, widens a scope or
  returns a grant. It delegates to the registry's quarantined import and
  returns that record unchanged;
* the builder also implements the registry's trusted candidate-evaluation
  port. A host may install the same builder on a
  :class:`~yantra.skills.registry.SkillRegistry` so that approving a
  ``generated`` candidate re-runs the builder's own current cases over the
  exact registered package. That port never reads a supplied report, label or
  self-declared digest: it evaluates the package itself.

What this module deliberately does not claim
--------------------------------------------
* It does not synthesize draft skills from retained workflows. That is a
  separate, explicitly scoped unit.
* It does not authenticate reviewers, persist candidates or expose a CLI.
  Those remain host and registry responsibilities.
* It does not evaluate model behaviour, execute instructions or exercise
  tools. Cases are local, inert checks over immutable bytes and declarations.
* It does not claim Windows parity. The underlying package loader defines the
  host requirements.
"""

from __future__ import annotations

import hmac
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, cast

from pydantic import JsonValue

from yantra.core.identity import Principal
from yantra.core.serialization import CanonicalJSONError, canonical_json_digest
from yantra.skills.manifest import (
    SkillError,
    SkillManifest,
    SkillManifestInvalidError,
    parse_runtime_version,
    parse_skill_manifest,
    require_manifest_integrity,
    require_safe_skill_path,
    require_safe_tag,
)
from yantra.skills.package import (
    SkillFile,
    SkillPackage,
    SkillPackageIntegrityError,
    SkillPackageLimits,
    load_skill_package,
    verify_skill_package,
)
from yantra.skills.registry import (
    SkillCandidateEvaluationRequest,
    SkillRegistry,
    SkillVersionRecord,
)

# ---------------------------------------------------------------------------
# Public constants.
# ---------------------------------------------------------------------------

#: Domain separators for the deterministic evaluation digests.
CASES_DIGEST_SCHEMA: Final = "skill.evaluation.cases/1"
EVALUATION_DIGEST_SCHEMA: Final = "skill.evaluation/1"

#: Bounds for one host-configured case set and one evaluation run.
DEFAULT_MAX_EVALUATION_CASES: Final = 32
MAX_EVALUATION_CASES_CEILING: Final = 128
MAX_EXPECTATIONS_PER_CASE: Final = 16
MAX_CASE_ID_LENGTH: Final = 64
MAX_CASE_DESCRIPTION_LENGTH: Final = 512
MAX_EXPECTATION_TEXT_LENGTH: Final = 4096

_EVALUATION_DIGEST_MAX_BYTES: Final = 256 * 1024

_CASE_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_CONTROL_PATTERN: Final = re.compile(r"[\x00-\x1f\x7f]")
_SHA256_PATTERN: Final = re.compile(r"^[0-9a-f]{64}$")

#: Manifest fields a case may compare. This is an allow-list of immutable,
#: non-authority fields; review state, grants and labels are not reachable.
_MANIFEST_FIELDS: Final = frozenset(
    {"schema_version", "skill_id", "version", "runtime_compatibility", "instructions", "provenance"}
)

# ---------------------------------------------------------------------------
# Errors. Messages are bounded and never echo caller-controlled content.
# ---------------------------------------------------------------------------


class SkillBuilderError(SkillError):
    """Base class for builder and offline evaluation failures."""

    code = "skill_builder_error"


class SkillBuilderInvalidError(SkillBuilderError):
    """A case, candidate or request is malformed or out of bounds."""

    code = "skill_builder_invalid"


class SkillBuilderLimitExceededError(SkillBuilderError):
    """A configured case set or evaluation exceeds an explicit bound."""

    code = "skill_builder_limit_exceeded"


class SkillEvaluationEvidenceError(SkillBuilderError):
    """Required offline evaluation evidence is absent, stale or not passing."""

    code = "skill_evaluation_evidence"


# ---------------------------------------------------------------------------
# Declarative, inert evaluation cases.
# ---------------------------------------------------------------------------


class SkillCaseCheck(StrEnum):
    """The fixed set of inert checks a case may assert."""

    INSTRUCTIONS_CONTAINS = "instructions_contains"
    RESOURCE_CONTAINS = "resource_contains"
    RESOURCE_PRESENT = "resource_present"
    MANIFEST_FIELD_EQUALS = "manifest_field_equals"
    TAG_DECLARED = "tag_declared"


@dataclass(frozen=True, slots=True)
class SkillCaseExpectation:
    """One declarative assertion over immutable package facts.

    ``check`` selects the seam, ``target`` names a resource path or manifest
    field where the check requires one, and ``expected`` is the literal string
    the check compares against. Nothing here is executed.
    """

    check: SkillCaseCheck
    expected: str | None = None
    target: str | None = None

    def __post_init__(self) -> None:
        if type(self.check) is not SkillCaseCheck:
            raise SkillBuilderInvalidError("a case expectation check is not supported")
        if self.check is SkillCaseCheck.RESOURCE_PRESENT:
            _require_safe_target(self.target, "resource_present")
            if self.expected is not None:
                raise SkillBuilderInvalidError("a resource_present expectation takes no text")
            return
        if self.check in (
            SkillCaseCheck.RESOURCE_CONTAINS,
            SkillCaseCheck.MANIFEST_FIELD_EQUALS,
        ):
            _require_safe_target(self.target, self.check.value)
        elif self.target is not None:
            raise SkillBuilderInvalidError("this case expectation check does not take a target")
        if self.expected is None:
            raise SkillBuilderInvalidError("a case expectation requires expected text")
        _require_expectation_text(self.expected)
        if self.check is SkillCaseCheck.TAG_DECLARED:
            _require_safe_tag(self.expected)


@dataclass(frozen=True, slots=True)
class SkillEvaluationCase:
    """One host-owned evaluation case: an id and a bounded assertion group."""

    case_id: str
    expectations: tuple[SkillCaseExpectation, ...]
    description: str = ""

    def __post_init__(self) -> None:
        if not _is_pattern_match(_CASE_ID_PATTERN, self.case_id):
            raise SkillBuilderInvalidError("a case_id is malformed")
        if len(self.case_id) > MAX_CASE_ID_LENGTH:
            raise SkillBuilderInvalidError("a case_id exceeds its length bound")
        if not _is_bounded_text(self.description, MAX_CASE_DESCRIPTION_LENGTH):
            raise SkillBuilderInvalidError("a case description is malformed or too long")
        if not _is_tuple_of(self.expectations, SkillCaseExpectation):
            raise SkillBuilderInvalidError("case expectations must be a tuple of expectations")
        if not 1 <= len(self.expectations) <= MAX_EXPECTATIONS_PER_CASE:
            raise SkillBuilderInvalidError(
                "a case must declare a bounded, non-empty expectation group"
            )


@dataclass(frozen=True, slots=True)
class SkillCaseOutcome:
    """The bounded result of one case against one exact package."""

    case_id: str
    passed: bool

    def __post_init__(self) -> None:
        if not _is_pattern_match(_CASE_ID_PATTERN, self.case_id):
            raise SkillBuilderInvalidError("an outcome case_id is malformed")
        if not _is_bool(self.passed):
            raise SkillBuilderInvalidError("an outcome passed flag must be a bool")


@dataclass(frozen=True, slots=True)
class SkillEvaluationReport:
    """Evaluation evidence bound to one exact package and one exact case set."""

    package_digest: str
    manifest_digest: str
    cases_digest: str
    outcomes: tuple[SkillCaseOutcome, ...]
    passed: bool
    report_digest: str

    def __post_init__(self) -> None:
        _require_sha256(self.package_digest)
        _require_sha256(self.manifest_digest)
        _require_sha256(self.cases_digest)
        _require_sha256(self.report_digest)
        if not _is_tuple_of(self.outcomes, SkillCaseOutcome):
            raise SkillBuilderInvalidError("report outcomes must be a tuple of outcomes")
        identifiers = tuple(item.case_id for item in self.outcomes)
        if len(set(identifiers)) != len(identifiers):
            raise SkillBuilderInvalidError("report outcomes contain a duplicate case_id")
        if not _is_bool(self.passed):
            raise SkillBuilderInvalidError("report passed flag must be a bool")
        consistent = bool(self.outcomes) and all(item.passed for item in self.outcomes)
        if self.passed is not consistent:
            raise SkillBuilderInvalidError("report passed flag is inconsistent with its outcomes")


# ---------------------------------------------------------------------------
# Public surface.
# ---------------------------------------------------------------------------


class SkillBuilder:
    """Create, edit, evaluate and quarantine-import immutable skill candidates.

    The host constructs one builder with its runtime version, optional package
    limits and its own bounded offline cases. The builder never approves a
    candidate and never grants a capability.
    """

    def __init__(
        self,
        *,
        runtime_version: str,
        cases: Iterable[SkillEvaluationCase] = (),
        limits: SkillPackageLimits | None = None,
        max_cases: int = DEFAULT_MAX_EVALUATION_CASES,
    ) -> None:
        self._runtime_version = _require_runtime_version(runtime_version)
        self._limits = _require_limits(limits)
        self._max_cases = _require_bound("max_cases", max_cases, MAX_EVALUATION_CASES_CEILING)
        self._cases = _configured_cases(cases, self._max_cases)
        self._cases_digest = _cases_digest(self._cases)

    @property
    def runtime_version(self) -> str:
        """The exact runtime version candidates are validated against."""
        return self._runtime_version

    @property
    def cases(self) -> tuple[SkillEvaluationCase, ...]:
        """The host-owned cases in deterministic ``case_id`` order."""
        return self._cases

    @property
    def cases_digest(self) -> str:
        """The canonical digest over the exact configured case set."""
        return self._cases_digest

    # -- create and edit ---------------------------------------------------

    def build(
        self,
        manifest: object,
        files: Mapping[str, bytes] | str | os.PathLike[str],
    ) -> SkillPackage:
        """Validate a manifest and exact file set into an immutable candidate."""
        parsed = self._parse_manifest(manifest)
        return self._load(parsed, files)

    def edit(
        self,
        previous: SkillPackage,
        *,
        manifest: object = None,
        files: Mapping[str, bytes] | str | os.PathLike[str] | None = None,
    ) -> SkillPackage:
        """Return a new immutable candidate derived from ``previous``.

        ``previous`` is re-verified against its own digest first. Omitting
        ``manifest`` or ``files`` reuses the prior validated value, so an
        ordinary edit of the instruction or a resource yields a new package
        digest while preserving the unchanged declarations. The prior package
        is never mutated.
        """
        current = self.verify(previous)
        parsed = current.manifest if manifest is None else self._parse_manifest(manifest)
        source: Mapping[str, bytes] | str | os.PathLike[str]
        source = skill_package_files(current) if files is None else files
        return self._load(parsed, source)

    def verify(self, package: object) -> SkillPackage:
        """Re-derive a package's manifest, files and digest and require a match."""
        if not isinstance(package, SkillPackage):
            raise SkillBuilderInvalidError("a SkillPackage is required")
        verified = verify_skill_package(
            package.manifest,
            skill_package_files(package),
            runtime_version=self._runtime_version,
            expected_digest=package.package_digest,
            limits=self._limits,
        )
        total = verified.instructions.size_bytes + sum(
            resource.size_bytes for resource in verified.resources
        )
        if package.total_bytes != total:
            raise SkillPackageIntegrityError("the package total byte count is inconsistent")
        return verified

    # -- offline evaluation ------------------------------------------------

    def evaluate(self, package: object) -> SkillEvaluationReport:
        """Run the configured cases against one exact immutable package.

        The package is re-verified first. A missing or non-text resource, or
        any other unmet expectation, marks the case failed rather than raising;
        configured cases are already validated. A case set with no cases never
        passes, so an empty host configuration cannot produce passing evidence.
        """
        checked = self.verify(package)
        outcomes = tuple(
            SkillCaseOutcome(
                case_id=case.case_id,
                passed=all(
                    _evaluate_expectation(checked, expectation) for expectation in case.expectations
                ),
            )
            for case in self._cases
        )
        passed = bool(outcomes) and all(outcome.passed for outcome in outcomes)
        return _make_report(checked, self._cases_digest, outcomes, passed)

    # -- quarantine import -------------------------------------------------

    def import_candidate(
        self,
        registry: object,
        principal: object,
        package: object,
        *,
        evidence: SkillEvaluationReport | None = None,
    ) -> SkillVersionRecord:
        """Import one verified candidate into the registry, always quarantined.

        A ``generated`` candidate must present exact passing evidence for this
        package and the currently configured case set; a missing, stale or
        failing report raises :class:`SkillEvaluationEvidenceError` and nothing
        is imported. Evidence supplied for a local or imported candidate is
        held to the same standard. Importing never approves or resolves.
        """
        if not isinstance(registry, SkillRegistry):
            raise SkillBuilderInvalidError("a SkillRegistry is required")
        if not isinstance(principal, Principal):
            raise SkillBuilderInvalidError("a Principal is required")
        checked = self.verify(package)
        if checked.manifest.provenance == "generated" or evidence is not None:
            self._require_evidence(checked, evidence)
        return registry.import_candidate(principal, checked)

    # -- trusted candidate-evaluation port --------------------------------

    def confirm(self, request: object) -> bool:
        """Confirm a generated candidate for registry approval, from scratch.

        This implements :class:`~yantra.skills.registry.SkillCandidateEvaluator`.
        It ignores any report, label or digest the caller may have supplied:
        it re-verifies the exact package in the registry-built request and
        re-runs this builder's currently configured cases. ``True`` means the
        package identity matches and every current case passes.
        """
        if not isinstance(request, SkillCandidateEvaluationRequest):
            return False
        package = request.package
        if package.manifest.provenance != "generated":
            return False
        if not hmac.compare_digest(request.package_digest, package.package_digest):
            return False
        if not hmac.compare_digest(request.manifest_digest, package.manifest.digest):
            return False
        report = self.evaluate(package)
        return (
            report.passed
            and hmac.compare_digest(report.package_digest, package.package_digest)
            and hmac.compare_digest(report.cases_digest, self._cases_digest)
        )

    # -- internals ---------------------------------------------------------

    def _parse_manifest(self, manifest: object) -> SkillManifest:
        if isinstance(manifest, SkillManifest):
            return require_manifest_integrity(manifest)
        if isinstance(manifest, Mapping):
            return parse_skill_manifest(cast("Mapping[str, object]", manifest))
        if isinstance(manifest, (str, bytes)):
            return parse_skill_manifest(manifest)
        raise SkillBuilderInvalidError(
            "the manifest must be a SkillManifest, mapping, str or bytes"
        )

    def _load(
        self,
        manifest: SkillManifest,
        files: Mapping[str, bytes] | str | os.PathLike[str],
    ) -> SkillPackage:
        return load_skill_package(
            manifest,
            files,
            runtime_version=self._runtime_version,
            limits=self._limits,
        )

    def _require_evidence(
        self,
        package: SkillPackage,
        evidence: object,
    ) -> None:
        if evidence is None:
            raise SkillEvaluationEvidenceError(
                "a generated candidate requires passing offline evaluation evidence"
            )
        if not isinstance(evidence, SkillEvaluationReport):
            raise SkillEvaluationEvidenceError("the evaluation evidence is not a report")
        if not hmac.compare_digest(evidence.package_digest, package.package_digest):
            raise SkillEvaluationEvidenceError("the evaluation evidence belongs to another package")
        if not hmac.compare_digest(evidence.manifest_digest, package.manifest.digest):
            raise SkillEvaluationEvidenceError(
                "the evaluation evidence belongs to another manifest"
            )
        if not hmac.compare_digest(evidence.cases_digest, self._cases_digest):
            raise SkillEvaluationEvidenceError(
                "the evaluation evidence belongs to another case set"
            )
        if not hmac.compare_digest(evidence.report_digest, _report_digest(evidence)):
            raise SkillEvaluationEvidenceError("the evaluation evidence is not self-consistent")
        fresh = self.evaluate(package)
        if not fresh.passed:
            raise SkillEvaluationEvidenceError("the offline evaluation cases did not all pass")
        if not hmac.compare_digest(fresh.report_digest, evidence.report_digest):
            raise SkillEvaluationEvidenceError(
                "the evaluation evidence does not match a current evaluation"
            )


def skill_package_files(package: object) -> dict[str, bytes]:
    """Return a fresh ``{path: bytes}`` copy of a package's exact files.

    Callers use this to prepare an explicit edit. The mapping is inert and can
    be passed back to :meth:`SkillBuilder.edit`; it grants nothing.
    """
    if not isinstance(package, SkillPackage):
        raise SkillBuilderInvalidError("a SkillPackage is required")
    files = {package.instructions.path: package.instructions.content}
    for resource in package.resources:
        if resource.path in files:
            raise SkillBuilderInvalidError("the package declares an ambiguous file path")
        files[resource.path] = resource.content
    return files


# ---------------------------------------------------------------------------
# Expectation evaluation.
# ---------------------------------------------------------------------------


def _evaluate_expectation(package: SkillPackage, expectation: SkillCaseExpectation) -> bool:
    check = expectation.check
    expected = expectation.expected
    if check is SkillCaseCheck.INSTRUCTIONS_CONTAINS:
        text = _decode_text(package.instructions.content)
        return text is not None and expected is not None and expected in text
    if check is SkillCaseCheck.RESOURCE_CONTAINS:
        target = expectation.target
        if target is None or expected is None:
            return False
        resource = _resource_by_path(package, target)
        if resource is None:
            return False
        text = _decode_text(resource.content)
        return text is not None and expected in text
    if check is SkillCaseCheck.RESOURCE_PRESENT:
        target = expectation.target
        return target is not None and _resource_by_path(package, target) is not None
    if check is SkillCaseCheck.MANIFEST_FIELD_EQUALS:
        target = expectation.target
        if target is None or expected is None:
            return False
        actual = _manifest_field(package.manifest, target)
        return actual is not None and actual == expected
    if check is SkillCaseCheck.TAG_DECLARED:
        return expected is not None and expected in package.manifest.tags
    return False


def _resource_by_path(package: SkillPackage, path: str) -> SkillFile | None:
    for resource in package.resources:
        if resource.path == path:
            return resource
    return None


def _decode_text(data: bytes) -> str | None:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _manifest_field(manifest: SkillManifest, field: str) -> str | None:
    if field not in _MANIFEST_FIELDS:
        return None
    if field == "schema_version":
        return manifest.schema_version
    if field == "skill_id":
        return manifest.skill_id
    if field == "version":
        return manifest.version
    if field == "runtime_compatibility":
        return manifest.runtime_compatibility
    if field == "instructions":
        return manifest.instructions
    if field == "provenance":
        return manifest.provenance
    return None


# ---------------------------------------------------------------------------
# Digests.
# ---------------------------------------------------------------------------


def _make_report(
    package: SkillPackage,
    cases_digest: str,
    outcomes: tuple[SkillCaseOutcome, ...],
    passed: bool,
) -> SkillEvaluationReport:
    draft = SkillEvaluationReport(
        package_digest=package.package_digest,
        manifest_digest=package.manifest.digest,
        cases_digest=cases_digest,
        outcomes=outcomes,
        passed=passed,
        report_digest="0" * 64,
    )
    return SkillEvaluationReport(
        package_digest=draft.package_digest,
        manifest_digest=draft.manifest_digest,
        cases_digest=draft.cases_digest,
        outcomes=draft.outcomes,
        passed=draft.passed,
        report_digest=_report_digest(draft),
    )


def _cases_digest(cases: tuple[SkillEvaluationCase, ...]) -> str:
    document: dict[str, JsonValue] = {
        "cases": [_case_document(case) for case in cases],
    }
    try:
        return canonical_json_digest(
            document,
            schema_version=CASES_DIGEST_SCHEMA,
            max_bytes=_EVALUATION_DIGEST_MAX_BYTES,
        )
    except CanonicalJSONError:
        raise SkillBuilderLimitExceededError(
            "the evaluation case set exceeds its canonical size bound"
        ) from None


def _case_document(case: SkillEvaluationCase) -> JsonValue:
    return {
        "case_id": case.case_id,
        "description": case.description,
        "expectations": [
            {
                "check": expectation.check.value,
                "target": expectation.target,
                "expected": expectation.expected,
            }
            for expectation in case.expectations
        ],
    }


def _report_digest(report: SkillEvaluationReport) -> str:
    document: dict[str, JsonValue] = {
        "package_digest": report.package_digest,
        "manifest_digest": report.manifest_digest,
        "cases_digest": report.cases_digest,
        "outcomes": [
            {"case_id": outcome.case_id, "passed": outcome.passed} for outcome in report.outcomes
        ],
        "passed": report.passed,
    }
    try:
        return canonical_json_digest(
            document,
            schema_version=EVALUATION_DIGEST_SCHEMA,
            max_bytes=_EVALUATION_DIGEST_MAX_BYTES,
        )
    except CanonicalJSONError:
        raise SkillBuilderLimitExceededError(
            "the evaluation report exceeds its canonical size bound"
        ) from None


# ---------------------------------------------------------------------------
# Validation helpers.
# ---------------------------------------------------------------------------


def _configured_cases(cases: Iterable[object], max_cases: int) -> tuple[SkillEvaluationCase, ...]:
    try:
        items = tuple(cases)
    except TypeError:
        raise SkillBuilderInvalidError("cases must be an iterable of cases") from None
    if len(items) > max_cases:
        raise SkillBuilderLimitExceededError("the configured case set exceeds its bound")
    checked: list[SkillEvaluationCase] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, SkillEvaluationCase):
            raise SkillBuilderInvalidError("a configured case is not a SkillEvaluationCase")
        if item.case_id in seen:
            raise SkillBuilderInvalidError("the configured case set contains a duplicate case_id")
        seen.add(item.case_id)
        checked.append(item)
    return tuple(sorted(checked, key=lambda case: case.case_id))


def _is_pattern_match(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _is_bounded_text(value: object, maximum: int) -> bool:
    return (
        isinstance(value, str) and len(value) <= maximum and _CONTROL_PATTERN.search(value) is None
    )


def _is_bool(value: object) -> bool:
    return isinstance(value, bool)


def _is_tuple_of(value: object, item_type: type[object]) -> bool:
    if not isinstance(value, tuple):
        return False
    items = cast("tuple[object, ...]", value)
    return all(isinstance(item, item_type) for item in items)


def _require_runtime_version(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise SkillBuilderInvalidError("runtime_version must be a dotted numeric version")
    try:
        parse_runtime_version(value)
    except SkillManifestInvalidError:
        raise SkillBuilderInvalidError("runtime_version must be a dotted numeric version") from None
    return value


def _require_limits(value: object) -> SkillPackageLimits | None:
    if value is None:
        return None
    if not isinstance(value, SkillPackageLimits):
        raise SkillBuilderInvalidError("limits must be SkillPackageLimits")
    return value


def _require_bound(name: str, value: object, ceiling: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SkillBuilderInvalidError(f"{name} must be a positive integer")
    if not 0 < value <= ceiling:
        raise SkillBuilderInvalidError(f"{name} exceeds the supported ceiling")
    return value


def _require_safe_target(value: object, check: str) -> None:
    if value is None:
        raise SkillBuilderInvalidError(f"a {check} expectation requires a target")
    if not isinstance(value, str):
        raise SkillBuilderInvalidError(f"a {check} target must be a string")
    if check == "manifest_field_equals":
        if value not in _MANIFEST_FIELDS:
            raise SkillBuilderInvalidError("a manifest_field_equals target is not an allowed field")
        return
    try:
        require_safe_skill_path(value)
    except SkillManifestInvalidError:
        raise SkillBuilderInvalidError(f"a {check} target is not a safe path") from None


def _require_expectation_text(value: str) -> None:
    if not value or len(value) > MAX_EXPECTATION_TEXT_LENGTH or _CONTROL_PATTERN.search(value):
        raise SkillBuilderInvalidError("a case expectation text is malformed, empty or too long")


def _require_safe_tag(value: str) -> None:
    try:
        require_safe_tag(value)
    except SkillManifestInvalidError:
        raise SkillBuilderInvalidError("a tag_declared expectation is not a safe tag") from None


def _require_sha256(value: object) -> None:
    if not isinstance(value, str) or not _SHA256_PATTERN.fullmatch(value):
        raise SkillBuilderInvalidError("a digest must be a lowercase hex SHA-256")


__all__ = [
    "CASES_DIGEST_SCHEMA",
    "DEFAULT_MAX_EVALUATION_CASES",
    "EVALUATION_DIGEST_SCHEMA",
    "MAX_CASE_DESCRIPTION_LENGTH",
    "MAX_CASE_ID_LENGTH",
    "MAX_EVALUATION_CASES_CEILING",
    "MAX_EXPECTATIONS_PER_CASE",
    "MAX_EXPECTATION_TEXT_LENGTH",
    "SkillBuilder",
    "SkillBuilderError",
    "SkillBuilderInvalidError",
    "SkillBuilderLimitExceededError",
    "SkillCaseCheck",
    "SkillCaseExpectation",
    "SkillCaseOutcome",
    "SkillEvaluationCase",
    "SkillEvaluationEvidenceError",
    "SkillEvaluationReport",
    "skill_package_files",
]
