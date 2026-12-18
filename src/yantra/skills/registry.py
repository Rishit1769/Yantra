"""Bounded in-process skill registry, review state and exact-version resolution.

Scope
-----
This module is the registry half of the skill engine described by
``dream_build.md`` §10.1-10.4.1. It deliberately reuses the validated
:class:`~yantra.skills.manifest.SkillManifest` and
:class:`~yantra.skills.package.SkillPackage` seams instead of re-parsing bytes:

* an imported package is immutable. Re-importing the same ``skill_id`` and
  ``version`` with a different package digest is refused; the identical digest
  is idempotent. A version therefore pins exactly one reviewed digest;
* review state is host metadata. The package cannot self-assert approval, and
  importing always starts quarantined. Approval requires a separate
  :class:`SkillReviewAuthority` supplied by the trusted host plus the exact
  package digest the reviewer inspected. A :class:`SkillReviewVerifier`
  installed on the registry itself must independently confirm the exact
  action, owner, tenant, skill identity, version, digest, declared scopes,
  tool requirements and policy reference; a per-call label object cannot
  supply its own verifier, and request labels alone never authorize anything;
* a ``generated`` candidate additionally requires a separate trusted
  :class:`SkillCandidateEvaluator` installed on the registry at construction.
  Approval asks it to confirm the exact registered package by running its own
  bounded, deterministic current-case evaluation. A missing, raising or
  non-confirming evaluator leaves the candidate quarantined even when human
  review is complete. Supplied reports, labels and self-declared digests are
  never accepted as evaluation evidence, and ordinary local or imported
  candidates are unaffected;
* every record is scoped to the authenticated :class:`~yantra.core.identity.Principal`
  owner and tenant. A foreign principal sees the same answer as a missing
  record, so ownership cannot be used as an existence oracle;
* resolution accepts an exact root version and walks exact dependency versions
  only. Cycles, depth, node count, missing/unapproved/revoked dependencies and
  digest-pin mismatches fail closed; a successful graph is ordered
  deterministically and digested canonically;
* declared scopes and tool requirements are requirements only. Resolution
  intersects scopes with an existing
  :class:`~yantra.tools.policy.PolicyContext`, checks every declared tool
  against the caller supplied set of currently available tools, and never
  returns a grant, approval or elevated scope. A prohibited mail-delivery
  requirement is denied before any policy field is consulted, even when the
  policy grants it.

What this module deliberately does not claim
--------------------------------------------
* It does not persist records, expose a CLI, execute skill instructions, load
  resources into model context or register tools. Persistence, discovery,
  context compilation and executable plugins are separate units.
* It does not authenticate reviewers or principals. A trusted application host
  constructs both; this in-process seam records the decision it is given.
* It does not support version ranges, prereleases or automatic upgrades.
  Versions are exact numeric ``MAJOR.MINOR.PATCH`` values from the manifest.
* It does not treat package metadata or instructions as authority. Resolution
  returns inert immutable packages; a malicious instruction remains unable to
  change runtime policy.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Final, Protocol, cast
from uuid import UUID

from pydantic import JsonValue

from yantra.core.identity import Principal
from yantra.core.serialization import CanonicalJSONError, canonical_json_digest
from yantra.skills.manifest import (
    SkillDependency,
    SkillError,
    SkillManifest,
    SkillManifestInvalidError,
    SkillRuntimeIncompatibleError,
    parse_runtime_version,
    require_manifest_integrity,
    require_safe_skill_path,
    require_safe_tag,
)
from yantra.skills.package import (
    INSTRUCTION_MEDIA_TYPE,
    SkillFile,
    SkillPackage,
    SkillPackageError,
    load_skill_package,
    package_digest,
)
from yantra.tools.policy import PolicyContext

# ---------------------------------------------------------------------------
# Public constants.
# ---------------------------------------------------------------------------

#: Domain separator for the deterministic resolution digest.
RESOLUTION_DIGEST_SCHEMA: Final = "skill.resolution/2"

#: Bounds for one in-process registry and one resolution request.
DEFAULT_MAX_VERSIONS_PER_SKILL: Final = 16
DEFAULT_MAX_REGISTRY_RECORDS: Final = 128
DEFAULT_MAX_RESOLUTION_DEPTH: Final = 8
DEFAULT_MAX_RESOLVED_SKILLS: Final = 32
MAX_VERSIONS_PER_SKILL_CEILING: Final = 64
MAX_REGISTRY_RECORDS_CEILING: Final = 1024
MAX_RESOLUTION_DEPTH_CEILING: Final = 16
MAX_RESOLVED_SKILLS_CEILING: Final = 128
MAX_AVAILABLE_TOOLS: Final = 256
MAX_TOOL_NAME_LENGTH: Final = 128

#: Bounds for one bounded metadata discovery request.
DEFAULT_MAX_DISCOVERY_RESULTS: Final = 50
MAX_DISCOVERY_RESULTS_CEILING: Final = 256
MAX_DISCOVERY_FILTER_TERMS: Final = 16
MAX_DISCOVERY_NAME_LENGTH: Final = 64
MAX_DISCOVERY_CURSOR_LENGTH: Final = 192

#: Bound for one explicit lazy resource selection.
MAX_SELECTED_PATHS_CEILING: Final = 32

_RESOLUTION_DIGEST_MAX_BYTES: Final = 256 * 1024

_SKILL_ID_PATTERN: Final = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?$")
_VERSION_PATTERN: Final = re.compile(
    r"^(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})$"
)
_SHA256_PATTERN: Final = re.compile(r"^[0-9a-f]{64}$")
_LABEL_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_DISCOVERY_NAME_PATTERN: Final = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_CAPABILITY_PATTERN: Final = re.compile(r"^[a-z][a-z0-9]*(?:[.:][a-z][a-z0-9_-]*){1,4}$")
_DISCOVERY_CURSOR_PATTERN: Final = re.compile(
    r"^(?P<skill_id>[a-z0-9][a-z0-9._-]{0,62})@(?P<version>[0-9]{1,6}(?:\.[0-9]{1,6}){2})$"
)

#: Scope/tool segments that denote mail transport at a boundary.
_MAIL_TRANSPORT_SEGMENTS: Final = frozenset(
    {"email", "mail", "smtp", "gmail", "outlook", "mailbox"}
)

#: Segments that denote a delivery-capable mail operation.
_MAIL_DELIVERY_SEGMENTS: Final = frozenset(
    {"send", "deliver", "delivery", "submit", "forward", "reply", "relay", "smtp"}
)

_SCOPE_SEPARATOR: Final = re.compile(r"[.:]")

# ---------------------------------------------------------------------------
# Errors. Messages are bounded and never echo caller-controlled content.
# ---------------------------------------------------------------------------


class SkillRegistryError(SkillError):
    """Base class for registry, review and resolution failures."""

    code = "skill_registry_error"


class SkillRegistryInvalidError(SkillRegistryError):
    """The registry was given a malformed or out-of-bound request."""

    code = "skill_registry_invalid"


class SkillRegistryIntegrityError(SkillRegistryError):
    """The supplied package is internally inconsistent or tampered with."""

    code = "skill_registry_integrity"


class SkillRegistryLimitExceededError(SkillRegistryError):
    """A registry or resolution bound would be exceeded."""

    code = "skill_registry_limit_exceeded"


class SkillVersionConflictError(SkillRegistryError):
    """An existing immutable version already pins a different digest."""

    code = "skill_version_conflict"


class SkillNotApprovedError(SkillRegistryError):
    """The exact version is absent, foreign or still quarantined."""

    code = "skill_not_approved"


class SkillVersionRevokedError(SkillRegistryError):
    """The exact version was revoked and may no longer be resolved."""

    code = "skill_version_revoked"


class SkillReviewMismatchError(SkillRegistryError):
    """The reviewer's expected digest or review request does not match."""

    code = "skill_review_mismatch"


class SkillReviewUnverifiedError(SkillReviewMismatchError):
    """The independent host review verifier refused or could not confirm."""

    code = "skill_review_unverified"


class SkillEvaluationUnverifiedError(SkillRegistryError):
    """A generated candidate has no confirmed exact offline evaluation."""

    code = "skill_evaluation_unverified"


class SkillToolUnavailableError(SkillRegistryError):
    """A declared tool requirement is not currently available to the host."""

    code = "skill_tool_unavailable"


class SkillDependencyError(SkillRegistryError):
    """A declared dependency cannot be resolved exactly."""

    code = "skill_dependency_error"


class SkillDependencyCycleError(SkillDependencyError):
    """The exact-version dependency graph contains a cycle."""

    code = "skill_dependency_cycle"


class SkillScopeUnmetError(SkillRegistryError):
    """A declared scope is not currently granted by the host policy."""

    code = "skill_scope_unmet"


class SkillScopeDeniedError(SkillRegistryError):
    """A declared scope is explicitly denied by the host policy."""

    code = "skill_scope_denied"


class SkillProhibitedCapabilityError(SkillRegistryError):
    """A declared capability is a prohibited product effect."""

    code = "skill_prohibited_capability"


class SkillPackageUnavailableError(SkillRegistryError):
    """Deferred package content cannot be loaded or verified safely.

    Raised when a host asks for exact bytes without a configured loader, when a
    selected instruction has no pinned digest to verify against, or when the
    loader returns nothing usable. It is a fail-closed condition, never a
    partial load.
    """

    code = "skill_package_unavailable"


class SkillResolutionPinMismatchError(SkillRegistryError):
    """The live resolved graph digest does not match a caller's captured pin.

    Raised inside the resolution lock before any package loader callback when
    a caller supplies an expected resolution digest and the current exact graph
    (root, manifests, dependencies and effective capability set) differs.
    """

    code = "skill_resolution_pin_mismatch"


# ---------------------------------------------------------------------------
# Value types.
# ---------------------------------------------------------------------------


class SkillReviewState(StrEnum):
    """Mutable host review status of one immutable package version."""

    QUARANTINED = "quarantined"
    APPROVED = "approved"
    REVOKED = "revoked"


class SkillReviewAction(StrEnum):
    """The exact review action a host verifier is asked to confirm."""

    APPROVE = "approve"
    REVOKE = "revoke"


@dataclass(frozen=True, slots=True)
class SkillReviewRequest:
    """The exact review facts presented to an independent host verifier.

    The registry builds this from its own record, the authenticated principal
    and the authority's bounded references; nothing here is taken from package
    bytes, model output or caller-supplied labels. A verifier compares it
    against the host's own persisted review decision for the same owner and
    tenant.
    """

    action: SkillReviewAction
    owner_id: UUID
    tenant_id: UUID
    reviewer_ref: str
    policy_ref: str
    skill_id: str
    version: str
    package_digest: str
    declared_scopes: frozenset[str]
    required_tools: frozenset[str]

    def __post_init__(self) -> None:
        _require_host_label("reviewer_ref", self.reviewer_ref)
        _require_host_label("policy_ref", self.policy_ref)
        _require_identifier(self.skill_id, "skill_id", _SKILL_ID_PATTERN)
        _require_identifier(self.version, "version", _VERSION_PATTERN)
        _require_sha256(self.package_digest, "package_digest")


class SkillReviewVerifier(Protocol):
    """Independent host check that a review decision exists for exact facts.

    Implementations query trusted host state. A verifier must return ``True``
    only when it has independently confirmed this exact action, owner, tenant,
    reviewer, policy, skill identity, version, digest, scopes and tool
    requirements. Anything else fails closed.
    """

    def verify(self, request: SkillReviewRequest) -> bool:
        """Return whether the exact review request is independently confirmed."""
        ...


@dataclass(frozen=True, slots=True)
class SkillCandidateEvaluationRequest:
    """The exact registered candidate presented to a trusted evaluator.

    The registry builds this from its own immutable record and the
    authenticated principal. It carries no caller-supplied report, label or
    digest, so a caller cannot present self-declared evidence as evaluation.
    """

    owner_id: UUID
    tenant_id: UUID
    skill_id: str
    version: str
    package_digest: str
    manifest_digest: str
    provenance: str
    package: SkillPackage

    def __post_init__(self) -> None:
        _require_identifier(self.skill_id, "skill_id", _SKILL_ID_PATTERN)
        _require_identifier(self.version, "version", _VERSION_PATTERN)
        _require_sha256(self.package_digest, "package_digest")
        _require_sha256(self.manifest_digest, "manifest_digest")


class SkillCandidateEvaluator(Protocol):
    """Trusted registry-construction authority for generated-candidate tests.

    Implementations re-run their own bounded, deterministic offline evaluation
    over the exact package in the request and return ``True`` only when that
    current evaluation passes for this exact package and case set. A report or
    digest supplied by an operation, a model or the package itself must never
    be treated as confirmation. Exceptions fail closed.
    """

    def confirm(self, request: SkillCandidateEvaluationRequest) -> bool:
        """Return whether the exact current candidate evaluation passes."""
        ...


@dataclass(frozen=True, slots=True)
class SkillReviewAuthority:
    """Reviewer and policy labels supplied by the trusted host.

    The trusted host constructs this after authenticating a reviewer. The
    authority is not read from the manifest, a model request or package bytes,
    and it is not a credential: authentication remains the host's duty. These
    references are record metadata only; they authorize nothing. The verifier
    that decides is installed on the :class:`SkillRegistry` itself, so a
    per-call object cannot bring its own permissive check.
    """

    reviewer_ref: str
    policy_ref: str

    def __post_init__(self) -> None:
        _require_host_label("reviewer_ref", self.reviewer_ref)
        _require_host_label("policy_ref", self.policy_ref)


@dataclass(frozen=True, slots=True)
class SkillPackageHolder:
    """Opaque, host-owned reference to deferred package content.

    The registry never inspects ``token``; it only stores it and hands the same
    holder back to the host-installed :class:`SkillPackageLoader` when an
    authorized caller asks for exact bytes. A holder is not a path, digest or
    capability and grants nothing by itself.
    """

    token: object

    def __post_init__(self) -> None:
        if self.token is None:
            raise SkillRegistryInvalidError("a package holder token is required")


@dataclass(frozen=True, slots=True)
class SkillPackageIndex:
    """Bounded metadata for indexing one package without its contents.

    ``manifest`` and ``package_digest`` are exact identity; ``holder`` is the
    opaque host reference used later to fetch declared bytes. For a selected
    instruction to be verifiable without loading the whole package, the host may
    pin ``instruction_sha256`` and ``instruction_size_bytes`` here; both must be
    supplied together or not at all. None of these fields is a grant.
    """

    manifest: SkillManifest
    package_digest: str
    holder: SkillPackageHolder
    instruction_sha256: str | None = None
    instruction_size_bytes: int | None = None

    def __post_init__(self) -> None:
        require_manifest_integrity(self.manifest)
        _require_sha256(self.package_digest, "package_digest")
        if (self.instruction_sha256 is None) != (self.instruction_size_bytes is None):
            raise SkillRegistryInvalidError(
                "instruction_sha256 and instruction_size_bytes must be supplied together"
            )
        if self.instruction_sha256 is not None:
            _require_sha256(self.instruction_sha256, "instruction_sha256")
            size = self.instruction_size_bytes
            if isinstance(size, bool) or not isinstance(size, int) or size < 0:
                raise SkillRegistryInvalidError(
                    "instruction_size_bytes must be a non-negative integer"
                )


class SkillPackageLoader(Protocol):
    """Host-owned, read-only loader for exact deferred package bytes.

    Implementations map an opaque holder to the requested *declared* relative
    paths only. Returning more than the requested set, omitting a requested
    path, or returning bytes that do not match the manifest/digest metadata
    causes the registry to fail closed. A loader must not infer authority from
    the request; the registry has already checked policy, graph and pins.
    """

    def load(
        self,
        holder: SkillPackageHolder,
        manifest: SkillManifest,
        paths: frozenset[str],
    ) -> Mapping[str, bytes]:
        """Return exactly ``paths`` for the holder or raise."""
        ...


@dataclass(frozen=True, slots=True)
class SkillVersionRecord:
    """One immutable package version plus mutable review metadata.

    ``manifest`` is the bounded metadata and is always present. ``package`` is
    the materialized immutable package for in-process imports; it is ``None``
    for a metadata-only deferred index until an authorized load verifies exact
    bytes. Review fields are ``None`` until an explicit approval or revocation
    records them.
    """

    skill_id: str
    version: str
    manifest_digest: str
    package_digest: str
    state: SkillReviewState
    manifest: SkillManifest
    package: SkillPackage | None
    holder: SkillPackageHolder | None = None
    instruction_sha256: str | None = None
    instruction_size_bytes: int | None = None
    reviewer_ref: str | None = None
    review_policy_ref: str | None = None


@dataclass(frozen=True, slots=True)
class SkillVersionLock:
    """Exact immutable identity of one resolved version."""

    skill_id: str
    version: str
    package_digest: str
    manifest_digest: str


@dataclass(frozen=True, slots=True)
class SkillResolution:
    """A deterministic, exact-version resolution of one approved root.

    ``packages`` are inert lower-trust inputs. ``effective_scopes`` is exactly
    the intersection of declared scopes with the host policy; it is never a
    grant, and it cannot exceed what the graph declared. ``effective_tools``
    is the declared tool requirements that the host reported available; it is
    likewise a satisfied requirement, not a grant.
    """

    root: SkillVersionLock
    locks: tuple[SkillVersionLock, ...]
    packages: tuple[SkillPackage, ...]
    effective_scopes: frozenset[str]
    effective_tools: frozenset[str]
    runtime_version: str
    resolution_digest: str


@dataclass(frozen=True, slots=True)
class SkillMetadataResolution:
    """Metadata-only resolution of one exact approved dependency graph.

    ``root_manifest`` is the bounded manifest of the resolved root package.
    Every field is derived from stored metadata and current policy/tool
    authority; no package byte is read and no package-loader callback is made.
    A host that needs selected resources follows this with
    :meth:`SkillRegistry.load_selected_resources`, which re-checks the same
    graph before asking the loader for the exact selected paths.
    """

    root: SkillVersionLock
    locks: tuple[SkillVersionLock, ...]
    root_manifest: SkillManifest
    effective_scopes: frozenset[str]
    effective_tools: frozenset[str]
    runtime_version: str
    resolution_digest: str


@dataclass(frozen=True, slots=True)
class SkillResourceLoad:
    """Bounded, exactly-verified files for one authorized selected version.

    ``files`` contains only the requested declared paths of the root package,
    in requested order. ``locks``, ``effective_scopes``, ``effective_tools``
    and ``resolution_digest`` describe the current exact dependency graph that
    was re-checked before any byte was read. The files are inert lower-trust
    content and add no authority.
    """

    root: SkillVersionLock
    locks: tuple[SkillVersionLock, ...]
    files: tuple[SkillFile, ...]
    effective_scopes: frozenset[str]
    effective_tools: frozenset[str]
    resolution_digest: str


@dataclass(frozen=True, slots=True)
class _GraphResolution:
    """Private metadata-only graph result used before any byte is loaded."""

    root: SkillVersionLock
    root_record: SkillVersionRecord
    records: tuple[SkillVersionRecord, ...]
    locks: tuple[SkillVersionLock, ...]
    effective_scopes: frozenset[str]
    effective_tools: frozenset[str]
    resolution_digest: str


@dataclass(frozen=True, slots=True)
class SkillMetadataEntry:
    """Bounded, inert metadata for one registered skill version.

    This is discovery output only: it carries digests, declared requirements and
    review *status*, never package bytes, reviewer identity or any grant. A
    caller must still resolve and authorize before use.
    """

    skill_id: str
    version: str
    tags: tuple[str, ...]
    declared_scopes: frozenset[str]
    required_tools: frozenset[str]
    provenance: str
    runtime_compatibility: str
    state: SkillReviewState
    package_digest: str
    manifest_digest: str

    @property
    def capabilities(self) -> frozenset[str]:
        """Declared capabilities as the union of requested scopes and tools."""
        return self.declared_scopes | self.required_tools


@dataclass(frozen=True, slots=True)
class SkillDiscoveryQuery:
    """Bounded filters for one metadata discovery request.

    ``name`` is a case-insensitive substring of ``skill_id``. ``tags`` and
    ``capabilities`` are all-required (AND) filters over declared metadata.
    ``version`` is an exact match. Filters select metadata only and confer no
    authority.
    """

    name: str | None = None
    tags: frozenset[str] = frozenset()
    capabilities: frozenset[str] = frozenset()
    version: str | None = None
    limit: int = DEFAULT_MAX_DISCOVERY_RESULTS
    cursor: str | None = None


@dataclass(frozen=True, slots=True)
class SkillDiscoveryResult:
    """One bounded, deterministically ordered page of skill metadata."""

    entries: tuple[SkillMetadataEntry, ...]
    truncated: bool
    next_cursor: str | None


# ---------------------------------------------------------------------------
# Public surface.
# ---------------------------------------------------------------------------


class SkillRegistry:
    """Bounded, thread-safe in-process registry for exact skill versions."""

    def __init__(
        self,
        *,
        max_versions_per_skill: int = DEFAULT_MAX_VERSIONS_PER_SKILL,
        max_records: int = DEFAULT_MAX_REGISTRY_RECORDS,
        max_resolution_depth: int = DEFAULT_MAX_RESOLUTION_DEPTH,
        max_resolved_skills: int = DEFAULT_MAX_RESOLVED_SKILLS,
        verifier: SkillReviewVerifier | None = None,
        candidate_evaluator: SkillCandidateEvaluator | None = None,
        package_loader: SkillPackageLoader | None = None,
    ) -> None:
        if verifier is not None and not callable(getattr(verifier, "verify", None)):
            raise SkillRegistryInvalidError("verifier must expose a callable verify method")
        if candidate_evaluator is not None and not callable(
            getattr(candidate_evaluator, "confirm", None)
        ):
            raise SkillRegistryInvalidError(
                "candidate_evaluator must expose a callable confirm method"
            )
        if package_loader is not None and not callable(getattr(package_loader, "load", None)):
            raise SkillRegistryInvalidError("package_loader must expose a callable load method")
        self._verifier = verifier
        self._candidate_evaluator = candidate_evaluator
        self._package_loader = package_loader
        self._max_versions_per_skill = _require_bound(
            "max_versions_per_skill",
            max_versions_per_skill,
            MAX_VERSIONS_PER_SKILL_CEILING,
        )
        self._max_records = _require_bound("max_records", max_records, MAX_REGISTRY_RECORDS_CEILING)
        self._max_resolution_depth = _require_bound(
            "max_resolution_depth",
            max_resolution_depth,
            MAX_RESOLUTION_DEPTH_CEILING,
        )
        self._max_resolved_skills = _require_bound(
            "max_resolved_skills", max_resolved_skills, MAX_RESOLVED_SKILLS_CEILING
        )
        self._records: dict[tuple[UUID, UUID, str, str], SkillVersionRecord] = {}
        self._lock = threading.RLock()

    # -- import ------------------------------------------------------------

    def import_candidate(self, principal: Principal, package: object) -> SkillVersionRecord:
        """Index one validated package as an immutable quarantined candidate.

        Importing never approves. The same exact package digest is idempotent;
        a different digest for an existing ``skill_id``/``version`` is refused.
        """
        owner = _require_principal(principal)
        checked = _require_exact_package(package)
        manifest = checked.manifest
        key = _key(owner, manifest.skill_id, manifest.version)
        with self._lock:
            existing = self._records.get(key)
            if existing is not None:
                if existing.package_digest != checked.package_digest:
                    raise SkillVersionConflictError(
                        "the skill version already pins a different package digest"
                    )
                return existing
            self._require_capacity(owner, manifest.skill_id)
            record = SkillVersionRecord(
                skill_id=manifest.skill_id,
                version=manifest.version,
                manifest_digest=manifest.digest,
                package_digest=checked.package_digest,
                state=SkillReviewState.QUARANTINED,
                manifest=manifest,
                package=checked,
            )
            self._records[key] = record
            return record

    def index_candidate(self, principal: Principal, index: object) -> SkillVersionRecord:
        """Index manifest metadata and digests without reading package bytes.

        This is the metadata-only registration path described by §10.3. No
        loader is called and no instruction or resource byte is read; only the
        bounded manifest, the exact host-pinned package digest and an opaque
        holder are stored. Importing never approves: the version starts
        quarantined and the same exact digest is idempotent.
        """
        owner = _require_principal(principal)
        if not isinstance(index, SkillPackageIndex):
            raise SkillRegistryInvalidError("a SkillPackageIndex is required")
        manifest = index.manifest
        key = _key(owner, manifest.skill_id, manifest.version)
        with self._lock:
            existing = self._records.get(key)
            if existing is not None:
                if existing.package_digest != index.package_digest:
                    raise SkillVersionConflictError(
                        "the skill version already pins a different package digest"
                    )
                return existing
            self._require_capacity(owner, manifest.skill_id)
            record = SkillVersionRecord(
                skill_id=manifest.skill_id,
                version=manifest.version,
                manifest_digest=manifest.digest,
                package_digest=index.package_digest,
                state=SkillReviewState.QUARANTINED,
                manifest=manifest,
                package=None,
                holder=index.holder,
                instruction_sha256=index.instruction_sha256,
                instruction_size_bytes=index.instruction_size_bytes,
            )
            self._records[key] = record
            return record

    # -- review ------------------------------------------------------------

    def approve(
        self,
        principal: Principal,
        authority: SkillReviewAuthority,
        skill_id: str,
        version: str,
        *,
        expected_package_digest: str,
    ) -> SkillVersionRecord:
        """Approve exactly the digest the independent reviewer inspected.

        A ``generated`` candidate must additionally be confirmed by the exact
        trusted evaluator installed on this registry; a missing or failed
        evaluation raises :class:`SkillEvaluationUnverifiedError` and the
        version stays quarantined. Local and imported candidates are unaffected.
        """
        owner = _require_principal(principal)
        review = _require_authority(authority)
        identifier = _require_identifier(skill_id, "skill_id", _SKILL_ID_PATTERN)
        exact_version = _require_identifier(version, "version", _VERSION_PATTERN)
        expected = _require_sha256(expected_package_digest, "expected_package_digest")
        key = _key(owner, identifier, exact_version)
        with self._lock:
            record = self._records.get(key)
            if record is None:
                raise SkillNotApprovedError("the skill version is not present for this principal")
            if record.state is SkillReviewState.REVOKED:
                raise SkillVersionRevokedError(
                    "a revoked skill version cannot be re-approved in this unit"
                )
            if not hmac.compare_digest(record.package_digest, expected):
                raise SkillReviewMismatchError(
                    "the reviewed package digest does not match the registered version"
                )
            _require_candidate_evaluation(self._candidate_evaluator, owner, record)
            _require_verification(self._verifier, review, SkillReviewAction.APPROVE, record, owner)
            if record.state is SkillReviewState.APPROVED:
                return record
            approved = replace(
                record,
                state=SkillReviewState.APPROVED,
                reviewer_ref=review.reviewer_ref,
                review_policy_ref=review.policy_ref,
            )
            self._records[key] = approved
            return approved

    def revoke(
        self,
        principal: Principal,
        authority: SkillReviewAuthority,
        skill_id: str,
        version: str,
        *,
        expected_package_digest: str,
    ) -> SkillVersionRecord:
        """Revoke one exact version; the digest prevents a moving target."""
        owner = _require_principal(principal)
        review = _require_authority(authority)
        identifier = _require_identifier(skill_id, "skill_id", _SKILL_ID_PATTERN)
        exact_version = _require_identifier(version, "version", _VERSION_PATTERN)
        expected = _require_sha256(expected_package_digest, "expected_package_digest")
        key = _key(owner, identifier, exact_version)
        with self._lock:
            record = self._records.get(key)
            if record is None:
                raise SkillNotApprovedError("the skill version is not present for this principal")
            if not hmac.compare_digest(record.package_digest, expected):
                raise SkillReviewMismatchError(
                    "the reviewed package digest does not match the registered version"
                )
            _require_verification(self._verifier, review, SkillReviewAction.REVOKE, record, owner)
            if record.state is SkillReviewState.REVOKED:
                return record
            revoked = replace(
                record,
                state=SkillReviewState.REVOKED,
                reviewer_ref=review.reviewer_ref,
                review_policy_ref=review.policy_ref,
            )
            self._records[key] = revoked
            return revoked

    # -- resolution --------------------------------------------------------

    def resolve(
        self,
        principal: Principal,
        policy: PolicyContext,
        skill_id: str,
        version: str,
        *,
        runtime_version: str,
        available_tools: set[str] | frozenset[str] = frozenset(),
    ) -> SkillResolution:
        """Resolve one exact approved version and its exact dependency graph."""
        owner = _require_principal(principal)
        effective_policy = _require_policy(policy)
        available = _require_available_tools(available_tools)
        identifier = _require_identifier(skill_id, "skill_id", _SKILL_ID_PATTERN)
        exact_version = _require_identifier(version, "version", _VERSION_PATTERN)
        runtime = parse_runtime_version(runtime_version)

        with self._lock:
            graph = self._resolve_graph(
                owner,
                identifier,
                exact_version,
                runtime,
                effective_policy,
                available,
                runtime_version,
            )
            packages = tuple(self._materialize(record, runtime_version) for record in graph.records)
            return SkillResolution(
                root=graph.root,
                locks=graph.locks,
                packages=packages,
                effective_scopes=graph.effective_scopes,
                effective_tools=graph.effective_tools,
                runtime_version=runtime_version,
                resolution_digest=graph.resolution_digest,
            )

    def resolve_metadata(
        self,
        principal: Principal,
        policy: PolicyContext,
        skill_id: str,
        version: str,
        *,
        runtime_version: str,
        available_tools: set[str] | frozenset[str] = frozenset(),
    ) -> SkillMetadataResolution:
        """Resolve one exact approved graph from metadata only; read no bytes.

        Performs exactly the same approval, revocation, compatibility,
        dependency-pin, scope-intersection and available-tool checks as
        :meth:`resolve`, but never materialises a package and never calls the
        installed package loader. The returned digests bind the exact graph
        and effective capability set before any later selective load.
        """
        owner = _require_principal(principal)
        effective_policy = _require_policy(policy)
        available = _require_available_tools(available_tools)
        identifier = _require_identifier(skill_id, "skill_id", _SKILL_ID_PATTERN)
        exact_version = _require_identifier(version, "version", _VERSION_PATTERN)
        runtime = parse_runtime_version(runtime_version)

        with self._lock:
            graph = self._resolve_graph(
                owner,
                identifier,
                exact_version,
                runtime,
                effective_policy,
                available,
                runtime_version,
            )
            return SkillMetadataResolution(
                root=graph.root,
                locks=graph.locks,
                root_manifest=graph.root_record.manifest,
                effective_scopes=graph.effective_scopes,
                effective_tools=graph.effective_tools,
                runtime_version=runtime_version,
                resolution_digest=graph.resolution_digest,
            )

    def load_selected_resources(
        self,
        principal: Principal,
        policy: PolicyContext,
        skill_id: str,
        version: str,
        *,
        runtime_version: str,
        paths: object,
        available_tools: set[str] | frozenset[str] = frozenset(),
        expected_resolution_digest: str | None = None,
    ) -> SkillResourceLoad:
        """Lazily load only explicitly selected declared paths after checks.

        The full exact dependency graph, approvals, pins, runtime compatibility
        and policy/tool authority are re-checked from stored metadata first; if
        any check fails, the host loader is never called. When the caller
        supplies ``expected_resolution_digest``, it is compared against the
        freshly computed graph digest inside this lock immediately before any
        loader call, so a stale captured graph pin fails closed with zero
        reads. Only then is the loader asked for exactly ``paths`` of this
        root package. Every returned byte set is verified against the manifest
        (and, for the instruction, a host-pinned digest); extra, missing,
        foreign or mismatched output fails closed. The result is inert
        lower-trust content and grants nothing.
        """
        owner = _require_principal(principal)
        effective_policy = _require_policy(policy)
        available = _require_available_tools(available_tools)
        identifier = _require_identifier(skill_id, "skill_id", _SKILL_ID_PATTERN)
        exact_version = _require_identifier(version, "version", _VERSION_PATTERN)
        runtime = parse_runtime_version(runtime_version)
        selected = _require_selected_paths(paths)
        expected_digest: str | None = None
        if expected_resolution_digest is not None:
            expected_digest = _require_sha256(
                expected_resolution_digest, "expected_resolution_digest"
            )

        with self._lock:
            graph = self._resolve_graph(
                owner,
                identifier,
                exact_version,
                runtime,
                effective_policy,
                available,
                runtime_version,
            )
            if expected_digest is not None and not hmac.compare_digest(
                graph.resolution_digest, expected_digest
            ):
                raise SkillResolutionPinMismatchError(
                    "the resolved graph or capability set does not match the captured pin"
                )
            files = self._load_selected(graph.root_record, selected)
            return SkillResourceLoad(
                root=graph.root,
                locks=graph.locks,
                files=files,
                effective_scopes=graph.effective_scopes,
                effective_tools=graph.effective_tools,
                resolution_digest=graph.resolution_digest,
            )

    # -- discovery ---------------------------------------------------------

    def discover(
        self,
        principal: Principal,
        *,
        query: SkillDiscoveryQuery | None = None,
    ) -> SkillDiscoveryResult:
        """Return one bounded page of metadata for this principal only.

        Discovery is read-only. It never returns package bytes, review labels or
        authority, never activates a skill and never widens scope. Records owned
        by another owner or tenant are invisible, so a foreign principal cannot
        probe existence through this call. Ordering is by ``(skill_id,
        version)`` and paging is a stable cursor over that order.
        """
        owner = _require_principal(principal)
        checked = _require_discovery_query(query)
        with self._lock:
            entries = [
                _entry_of(record)
                for key, record in self._records.items()
                if key[0] == owner.owner_id and key[1] == owner.tenant_id
            ]
        matched = [entry for entry in entries if _entry_matches(entry, checked)]
        ordered = sorted(matched, key=_entry_sort_key)
        if checked.cursor is not None:
            after = _cursor_sort_key(checked.cursor)
            ordered = [entry for entry in ordered if _entry_sort_key(entry) > after]
        page = ordered[: checked.limit]
        truncated = len(ordered) > checked.limit
        next_cursor = _entry_cursor(page[-1]) if truncated and page else None
        return SkillDiscoveryResult(
            entries=tuple(page), truncated=truncated, next_cursor=next_cursor
        )

    # -- internals ---------------------------------------------------------

    def _resolve_graph(
        self,
        owner: Principal,
        identifier: str,
        exact_version: str,
        runtime: tuple[int, int, int, int],
        policy: PolicyContext,
        available: frozenset[str],
        runtime_version: str,
    ) -> _GraphResolution:
        """Validate the exact graph from stored metadata only; read no bytes."""
        root_record = self._require_approved(owner, identifier, exact_version)
        resolved: dict[tuple[str, str], SkillVersionRecord] = {}
        discovered: set[tuple[str, str]] = set()
        on_path: set[tuple[str, str]] = set()

        def visit(current: str, current_version: str, depth: int) -> None:
            key = (current, current_version)
            if key in on_path:
                raise SkillDependencyCycleError("the skill dependency graph contains a cycle")
            if key in resolved:
                return
            if depth > self._max_resolution_depth:
                raise SkillRegistryLimitExceededError(
                    "the skill dependency graph exceeds the depth bound"
                )
            if len(discovered) >= self._max_resolved_skills:
                raise SkillRegistryLimitExceededError(
                    "the skill dependency graph exceeds the node bound"
                )
            record = self._require_approved(owner, current, current_version)
            if not record.manifest.compatibility.contains(runtime):
                raise SkillRuntimeIncompatibleError(
                    "a resolved skill is not compatible with this runtime"
                )
            discovered.add(key)
            on_path.add(key)
            for dependency in _sorted_dependencies(record.manifest):
                self._visit_dependency(owner, dependency, runtime)
                visit(dependency.skill_id, dependency.version, depth + 1)
            on_path.remove(key)
            resolved[key] = record

        visit(identifier, exact_version, 1)
        ordered = tuple(sorted(resolved.values(), key=lambda item: (item.skill_id, item.version)))
        locks = tuple(_lock_of(item) for item in ordered)

        declared = _declared_scopes(list(ordered))
        effective_scopes = _require_scope_authority(declared, policy)
        effective_tools = _require_available_graph_tools(list(ordered), available)

        root_lock = _lock_of(root_record)
        digest = _resolution_digest(
            root_lock, locks, effective_scopes, effective_tools, runtime_version
        )
        return _GraphResolution(
            root=root_lock,
            root_record=root_record,
            records=ordered,
            locks=locks,
            effective_scopes=effective_scopes,
            effective_tools=effective_tools,
            resolution_digest=digest,
        )

    def _materialize(self, record: SkillVersionRecord, runtime_version: str) -> SkillPackage:
        """Return the exact package, lazily loading and verifying deferred bytes."""
        if record.package is not None:
            return record.package
        paths = _declared_paths(record.manifest)
        files = self._load_exact(record, paths)
        try:
            package = load_skill_package(record.manifest, files, runtime_version=runtime_version)
        except SkillPackageError:
            raise SkillRegistryIntegrityError(
                "the loaded skill package is invalid or inconsistent"
            ) from None
        if not hmac.compare_digest(package.package_digest, record.package_digest):
            raise SkillRegistryIntegrityError(
                "the loaded skill package does not match the pinned digest"
            )
        return package

    def _load_selected(
        self, record: SkillVersionRecord, selected: tuple[str, ...]
    ) -> tuple[SkillFile, ...]:
        """Load exactly the selected declared paths and verify every byte set."""
        declared = _declared_paths(record.manifest)
        for path in selected:
            if path not in declared:
                raise SkillRegistryIntegrityError(
                    "a selected path is not declared by this exact package"
                )
        if record.package is not None:
            return _selected_files(record.package, selected)
        if record.holder is None:
            raise SkillPackageUnavailableError(
                "the deferred package has no host holder to load from"
            )
        if record.manifest.instructions in selected and record.instruction_sha256 is None:
            # Without a host-pinned instruction digest a selected instruction
            # could not be verified on its own; refuse before reading anything.
            raise SkillPackageUnavailableError(
                "the selected instruction has no pinned digest to verify"
            )
        returned = self._load_exact(record, frozenset(selected))
        return _verified_selected_files(record, selected, returned)

    def _load_exact(self, record: SkillVersionRecord, paths: frozenset[str]) -> dict[str, bytes]:
        """Call the host loader for exactly ``paths`` and require that exact set."""
        loader = self._package_loader
        if loader is None:
            raise SkillPackageUnavailableError(
                "no package loader is installed for deferred package content"
            )
        holder = record.holder
        if holder is None:
            raise SkillPackageUnavailableError(
                "the deferred package has no host holder to load from"
            )
        try:
            returned = loader.load(holder, record.manifest, paths)
        except Exception:
            raise SkillPackageUnavailableError("the package loader could not complete") from None
        returned_object = cast(object, returned)
        if not isinstance(returned_object, Mapping):
            raise SkillRegistryIntegrityError("the package loader returned a non-mapping result")
        returned_mapping = cast("Mapping[object, object]", returned_object)
        returned_keys = set(returned_mapping)
        if returned_keys != set(paths):
            raise SkillRegistryIntegrityError(
                "the package loader did not return exactly the requested paths"
            )
        files: dict[str, bytes] = {}
        for path in paths:
            data = returned_mapping[path]
            if not isinstance(data, bytes):
                raise SkillRegistryIntegrityError("a loaded package file is not bytes")
            files[path] = data
        return files

    def _visit_dependency(
        self,
        owner: Principal,
        dependency: SkillDependency,
        runtime: tuple[int, int, int, int],
    ) -> None:
        record = self._require_approved(owner, dependency.skill_id, dependency.version)
        if not record.manifest.compatibility.contains(runtime):
            raise SkillRuntimeIncompatibleError("a dependency is not compatible with this runtime")
        if dependency.sha256 is not None and not hmac.compare_digest(
            dependency.sha256, record.package_digest
        ):
            raise SkillDependencyError(
                "a declared dependency digest does not match the registered package"
            )

    def _require_approved(
        self, owner: Principal, skill_id: str, version: str
    ) -> SkillVersionRecord:
        key = _key(owner, skill_id, version)
        record = self._records.get(key)
        if record is None:
            raise SkillNotApprovedError("the skill version is not present for this principal")
        if record.state is SkillReviewState.REVOKED:
            raise SkillVersionRevokedError("the skill version has been revoked")
        if record.state is not SkillReviewState.APPROVED:
            raise SkillNotApprovedError("the skill version is not approved for resolution")
        return record

    def _require_capacity(self, owner: Principal, skill_id: str) -> None:
        if len(self._records) >= self._max_records:
            raise SkillRegistryLimitExceededError("the registry record bound is reached")
        versions = sum(
            1
            for (record_owner, tenant, record_skill, _) in self._records
            if record_owner == owner.owner_id
            and tenant == owner.tenant_id
            and record_skill == skill_id
        )
        if versions >= self._max_versions_per_skill:
            raise SkillRegistryLimitExceededError(
                "the skill version bound for this identifier is reached"
            )


# ---------------------------------------------------------------------------
# Deferred selection and manifest-bound verification.
# ---------------------------------------------------------------------------


def _declared_paths(manifest: SkillManifest) -> frozenset[str]:
    """The exact instruction and resource paths declared by one manifest."""
    paths = {manifest.instructions}
    paths.update(resource.path for resource in manifest.resources)
    return frozenset(paths)


def _require_selected_paths(value: object) -> tuple[str, ...]:
    """Validate one bounded, duplicate-free, ordered declared-path request."""
    if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list)):
        raise SkillRegistryInvalidError("paths must be a sequence of declared skill paths")
    items = cast("tuple[object, ...] | list[object]", value)
    if not items:
        raise SkillRegistryInvalidError("at least one selected path is required")
    if len(items) > MAX_SELECTED_PATHS_CEILING:
        raise SkillRegistryLimitExceededError("the selected path set exceeds its bound")
    paths: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise SkillRegistryInvalidError("a selected path must be text")
        try:
            path = require_safe_skill_path(item)
        except SkillManifestInvalidError:
            raise SkillRegistryInvalidError("a selected path is not a safe skill path") from None
        if path in seen:
            raise SkillRegistryInvalidError("the selected path set repeats a path")
        seen.add(path)
        paths.append(path)
    return tuple(paths)


def _selected_files(package: SkillPackage, selected: tuple[str, ...]) -> tuple[SkillFile, ...]:
    """Return the already verified declared files of an in-memory package."""
    files: list[SkillFile] = []
    for path in selected:
        if package.instructions.path == path:
            files.append(package.instructions)
            continue
        for resource in package.resources:
            if resource.path == path:
                files.append(resource)
                break
        else:
            raise SkillRegistryIntegrityError(
                "a selected path is not declared by this exact package"
            )
    return tuple(files)


def _verified_selected_files(
    record: SkillVersionRecord, selected: tuple[str, ...], returned: Mapping[str, bytes]
) -> tuple[SkillFile, ...]:
    """Verify lazily returned bytes against the manifest/pinned instruction."""
    manifest = record.manifest
    resources = {resource.path: resource for resource in manifest.resources}
    files: list[SkillFile] = []
    for path in selected:
        data = returned[path]
        if path == manifest.instructions:
            expected = record.instruction_sha256
            expected_size = record.instruction_size_bytes
            if expected is None or expected_size is None:
                raise SkillPackageUnavailableError(
                    "the selected instruction has no pinned digest to verify"
                )
            actual = hashlib.sha256(data).hexdigest()
            if len(data) != expected_size or not hmac.compare_digest(actual, expected):
                raise SkillRegistryIntegrityError(
                    "a loaded instruction does not match its pinned digest"
                )
            files.append(
                SkillFile(
                    path=path,
                    media_type=INSTRUCTION_MEDIA_TYPE,
                    sha256=actual,
                    size_bytes=len(data),
                    content=data,
                )
            )
            continue
        resource = resources.get(path)
        if resource is None:
            raise SkillRegistryIntegrityError(
                "a selected path is not declared by this exact package"
            )
        actual = hashlib.sha256(data).hexdigest()
        if not hmac.compare_digest(actual, resource.sha256):
            raise SkillRegistryIntegrityError(
                "a loaded resource does not match its declared digest"
            )
        if resource.size_bytes is not None and resource.size_bytes != len(data):
            raise SkillRegistryIntegrityError("a loaded resource does not match its declared size")
        files.append(
            SkillFile(
                path=path,
                media_type=resource.media_type,
                sha256=actual,
                size_bytes=len(data),
                content=data,
            )
        )
    return tuple(files)


# ---------------------------------------------------------------------------
# Package and identity validation.
# ---------------------------------------------------------------------------


def _require_principal(value: object) -> Principal:
    if not isinstance(value, Principal):
        raise SkillRegistryInvalidError("a Principal is required")
    return value


def _require_authority(value: object) -> SkillReviewAuthority:
    if not isinstance(value, SkillReviewAuthority):
        raise SkillRegistryInvalidError("a SkillReviewAuthority is required")
    return value


def _require_candidate_evaluation(
    evaluator: SkillCandidateEvaluator | None,
    owner: Principal,
    record: SkillVersionRecord,
) -> None:
    """Require a trusted, current, exact evaluation for a generated candidate.

    Ordinary local and imported candidates keep the existing review-only path.
    A generated candidate is confirmed only by the evaluator installed on the
    registry at construction, which re-runs its own bounded cases over the
    exact registered package. Nothing the operation supplied is consulted.
    """
    if record.manifest.provenance != "generated":
        return
    if evaluator is None:
        raise SkillEvaluationUnverifiedError(
            "no independent candidate evaluator is installed for a generated candidate"
        )
    if record.package is None:
        raise SkillEvaluationUnverifiedError(
            "a generated candidate must be materialized for independent evaluation"
        )
    request = SkillCandidateEvaluationRequest(
        owner_id=owner.owner_id,
        tenant_id=owner.tenant_id,
        skill_id=record.skill_id,
        version=record.version,
        package_digest=record.package_digest,
        manifest_digest=record.manifest_digest,
        provenance=record.manifest.provenance,
        package=record.package,
    )
    try:
        confirmed = evaluator.confirm(request)
    except Exception:
        raise SkillEvaluationUnverifiedError(
            "the candidate evaluation could not complete"
        ) from None
    if confirmed is not True:
        raise SkillEvaluationUnverifiedError(
            "the exact candidate evaluation did not pass for this generated version"
        )


def _require_verification(
    verifier: SkillReviewVerifier | None,
    authority: SkillReviewAuthority,
    action: SkillReviewAction,
    record: SkillVersionRecord,
    owner: Principal,
) -> None:
    """Ask the host-installed verifier to confirm the exact scoped review facts."""
    if verifier is None:
        raise SkillReviewUnverifiedError("no independent review verifier is installed")
    request = SkillReviewRequest(
        action=action,
        owner_id=owner.owner_id,
        tenant_id=owner.tenant_id,
        reviewer_ref=authority.reviewer_ref,
        policy_ref=authority.policy_ref,
        skill_id=record.skill_id,
        version=record.version,
        package_digest=record.package_digest,
        declared_scopes=frozenset(record.manifest.requested_scopes),
        required_tools=frozenset(record.manifest.requires_tools),
    )
    try:
        confirmed = verifier.verify(request)
    except Exception:
        raise SkillReviewUnverifiedError("the review verification could not complete") from None
    if confirmed is not True:
        raise SkillReviewUnverifiedError(
            "the independent review verification did not confirm this exact request"
        )


def _require_available_tools(value: object) -> frozenset[str]:
    """Bound and normalize the caller supplied set of currently available tools."""
    if not isinstance(value, (set, frozenset)):
        raise SkillRegistryInvalidError("available_tools must be a set of tool names")
    candidates = cast("set[object] | frozenset[object]", value)
    if len(candidates) > MAX_AVAILABLE_TOOLS:
        raise SkillRegistryLimitExceededError("the available tool set exceeds its bound")
    tools: set[str] = set()
    for tool in candidates:
        if not isinstance(tool, str) or not tool or len(tool) > MAX_TOOL_NAME_LENGTH:
            raise SkillRegistryInvalidError("an available tool name is malformed")
        if any(ord(character) < 32 or ord(character) == 127 for character in tool):
            raise SkillRegistryInvalidError("an available tool name contains a control character")
        tools.add(tool)
    return frozenset(tools)


def _require_policy(value: object) -> PolicyContext:
    if not isinstance(value, PolicyContext):
        raise SkillRegistryInvalidError("a PolicyContext is required")
    return value


def _require_bound(name: str, value: object, ceiling: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SkillRegistryInvalidError(f"{name} must be a positive integer")
    if not 0 < value <= ceiling:
        raise SkillRegistryInvalidError(f"{name} exceeds the supported ceiling")
    return value


def _require_identifier(value: object, name: str, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise SkillRegistryInvalidError(f"{name} is malformed")
    return value


def _require_sha256(value: object, name: str) -> str:
    if not isinstance(value, str) or not _SHA256_PATTERN.fullmatch(value):
        raise SkillRegistryInvalidError(f"{name} must be a lowercase hex SHA-256")
    return value


def _require_host_label(name: str, value: object) -> str:
    if not isinstance(value, str) or not _LABEL_PATTERN.fullmatch(value):
        raise SkillRegistryInvalidError(f"{name} must be a bounded host label")
    return value


def _key(principal: Principal, skill_id: str, version: str) -> tuple[UUID, UUID, str, str]:
    return (principal.owner_id, principal.tenant_id, skill_id, version)


def _require_exact_package(package: object) -> SkillPackage:
    """Recheck that a package's manifest, files and digest agree exactly."""
    if not isinstance(package, SkillPackage):
        raise SkillRegistryInvalidError("a SkillPackage is required")
    manifest = require_manifest_integrity(package.manifest)
    if package.instructions.path != manifest.instructions:
        raise SkillRegistryIntegrityError("the instruction document does not match the manifest")
    _require_file(package.instructions)
    if len(package.resources) != len(manifest.resources):
        raise SkillRegistryIntegrityError("the package resources do not match the manifest")
    for file, declared in zip(package.resources, manifest.resources, strict=True):
        size_mismatch = declared.size_bytes is not None and file.size_bytes != declared.size_bytes
        if (
            file.path != declared.path
            or file.media_type != declared.media_type
            or not hmac.compare_digest(file.sha256, declared.sha256)
            or size_mismatch
        ):
            raise SkillRegistryIntegrityError(
                "a package resource descriptor does not match the manifest"
            )
        _require_file(file)
    total = package.instructions.size_bytes + sum(
        resource.size_bytes for resource in package.resources
    )
    if package.total_bytes != total:
        raise SkillRegistryIntegrityError("the package total byte count is inconsistent")
    computed = package_digest(package)
    if not hmac.compare_digest(computed, package.package_digest):
        raise SkillRegistryIntegrityError("the package digest does not match its contents")
    return package


def _require_file(file: SkillFile) -> None:
    expected = hashlib.sha256(file.content).hexdigest()
    if not hmac.compare_digest(expected, file.sha256):
        raise SkillRegistryIntegrityError("a package file does not match its digest")
    if file.size_bytes != len(file.content):
        raise SkillRegistryIntegrityError("a package file does not match its size")


def _lock_of(record: SkillVersionRecord) -> SkillVersionLock:
    return SkillVersionLock(
        skill_id=record.skill_id,
        version=record.version,
        package_digest=record.package_digest,
        manifest_digest=record.manifest_digest,
    )


def _sorted_dependencies(manifest: SkillManifest) -> tuple[SkillDependency, ...]:
    return tuple(sorted(manifest.dependencies, key=lambda item: item.skill_id))


# ---------------------------------------------------------------------------
# Discovery helpers.
# ---------------------------------------------------------------------------


def _entry_of(record: SkillVersionRecord) -> SkillMetadataEntry:
    manifest = record.manifest
    return SkillMetadataEntry(
        skill_id=record.skill_id,
        version=record.version,
        tags=tuple(manifest.tags),
        declared_scopes=frozenset(manifest.requested_scopes),
        required_tools=frozenset(manifest.requires_tools),
        provenance=manifest.provenance,
        runtime_compatibility=manifest.runtime_compatibility,
        state=record.state,
        package_digest=record.package_digest,
        manifest_digest=record.manifest_digest,
    )


def _entry_sort_key(entry: SkillMetadataEntry) -> tuple[str, tuple[int, int, int, int]]:
    return (entry.skill_id, parse_runtime_version(entry.version))


def _entry_matches(entry: SkillMetadataEntry, query: SkillDiscoveryQuery) -> bool:
    if query.name is not None and query.name.casefold() not in entry.skill_id:
        return False
    if query.version is not None and entry.version != query.version:
        return False
    if not query.tags <= frozenset(entry.tags):
        return False
    if not query.capabilities <= entry.capabilities:
        return False
    return True


def _entry_cursor(entry: SkillMetadataEntry) -> str:
    return f"{entry.skill_id}@{entry.version}"


def _cursor_sort_key(cursor: str) -> tuple[str, tuple[int, int, int, int]]:
    match = _DISCOVERY_CURSOR_PATTERN.fullmatch(cursor)
    if match is None:
        raise SkillRegistryInvalidError("the discovery cursor is malformed")
    return (match.group("skill_id"), parse_runtime_version(match.group("version")))


def _require_discovery_query(value: object) -> SkillDiscoveryQuery:
    """Validate and normalize one bounded discovery query."""
    if value is None:
        return SkillDiscoveryQuery()
    if not isinstance(value, SkillDiscoveryQuery):
        raise SkillRegistryInvalidError("query must be a SkillDiscoveryQuery")
    name = _require_optional_discovery_text(
        value.name, "name", _DISCOVERY_NAME_PATTERN, MAX_DISCOVERY_NAME_LENGTH
    )
    version = _require_optional_discovery_text(
        value.version, "version", _VERSION_PATTERN, MAX_DISCOVERY_CURSOR_LENGTH
    )
    cursor = _require_optional_discovery_text(
        value.cursor, "cursor", _DISCOVERY_CURSOR_PATTERN, MAX_DISCOVERY_CURSOR_LENGTH
    )
    return SkillDiscoveryQuery(
        name=name,
        tags=_require_tag_filter(value.tags),
        capabilities=_require_capability_filter(value.capabilities),
        version=version,
        limit=_require_bound("limit", value.limit, MAX_DISCOVERY_RESULTS_CEILING),
        cursor=cursor,
    )


def _require_optional_discovery_text(
    value: object, label: str, pattern: re.Pattern[str], maximum: int
) -> str | None:
    """Validate one optional bounded discovery filter against its grammar."""
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > maximum or pattern.fullmatch(value) is None:
        raise SkillRegistryInvalidError(f"the discovery {label} filter is malformed")
    return value


def _require_tag_filter(value: object) -> frozenset[str]:
    if not isinstance(value, (set, frozenset)):
        raise SkillRegistryInvalidError("discovery tags must be a set of tags")
    candidates = cast("set[object] | frozenset[object]", value)
    if len(candidates) > MAX_DISCOVERY_FILTER_TERMS:
        raise SkillRegistryLimitExceededError("the discovery tag filter exceeds its bound")
    tags: set[str] = set()
    for item in candidates:
        try:
            tags.add(require_safe_tag(item))
        except SkillManifestInvalidError:
            raise SkillRegistryInvalidError("the discovery tag filter is malformed") from None
    return frozenset(tags)


def _require_capability_filter(value: object) -> frozenset[str]:
    if not isinstance(value, (set, frozenset)):
        raise SkillRegistryInvalidError("discovery capabilities must be a set of tokens")
    candidates = cast("set[object] | frozenset[object]", value)
    if len(candidates) > MAX_DISCOVERY_FILTER_TERMS:
        raise SkillRegistryLimitExceededError("the discovery capability filter exceeds its bound")
    capabilities: set[str] = set()
    for item in candidates:
        if not isinstance(item, str) or not _CAPABILITY_PATTERN.fullmatch(item):
            raise SkillRegistryInvalidError("the discovery capability filter is malformed")
        capabilities.add(item)
    return frozenset(capabilities)


# ---------------------------------------------------------------------------
# Scope intersection and prohibited capabilities.
# ---------------------------------------------------------------------------


def _declared_scopes(records: list[SkillVersionRecord]) -> frozenset[str]:
    scopes: set[str] = set()
    for record in records:
        manifest = record.manifest
        for token in (*manifest.requested_scopes, *manifest.requires_tools):
            if _is_prohibited_mail_delivery(token):
                raise SkillProhibitedCapabilityError(
                    "a skill cannot request mail delivery in any form"
                )
        scopes.update(manifest.requested_scopes)
    return frozenset(scopes)


def _is_prohibited_mail_delivery(token: str) -> bool:
    segments = [segment for segment in _SCOPE_SEPARATOR.split(token.lower()) if segment]
    for index, segment in enumerate(segments[:-1]):
        if segment not in _MAIL_TRANSPORT_SEGMENTS:
            continue
        if any(later in _MAIL_DELIVERY_SEGMENTS for later in segments[index + 1 :]):
            return True
    return False


def _require_scope_authority(declared: frozenset[str], policy: PolicyContext) -> frozenset[str]:
    denied = declared & policy.denied_scopes
    if denied:
        raise SkillScopeDeniedError("the host policy explicitly denies a requested scope")
    approval_required = declared & policy.approval_required_scopes
    if approval_required:
        raise SkillScopeUnmetError(
            "a requested scope requires approval that this resolution cannot assume"
        )
    if not declared <= policy.granted_scopes:
        raise SkillScopeUnmetError("a requested scope is not granted by the host policy")
    return declared & policy.granted_scopes


def _require_available_graph_tools(
    records: list[SkillVersionRecord], available: frozenset[str]
) -> frozenset[str]:
    """Every declared tool across the graph must be exactly available now."""
    required: set[str] = set()
    for record in records:
        required.update(record.manifest.requires_tools)
    if not required <= available:
        raise SkillToolUnavailableError(
            "a resolved skill requires a tool that the host has not made available"
        )
    return frozenset(required)


# ---------------------------------------------------------------------------
# Digest.
# ---------------------------------------------------------------------------


def _resolution_digest(
    root: SkillVersionLock,
    locks: tuple[SkillVersionLock, ...],
    scopes: frozenset[str],
    tools: frozenset[str],
    runtime_version: str,
) -> str:
    document: dict[str, JsonValue] = {
        "root": _lock_document(root),
        "locks": [_lock_document(lock) for lock in locks],
        "effective_scopes": cast("list[JsonValue]", sorted(scopes)),
        "effective_tools": cast("list[JsonValue]", sorted(tools)),
        "runtime_version": runtime_version,
    }
    try:
        return canonical_json_digest(
            document,
            schema_version=RESOLUTION_DIGEST_SCHEMA,
            max_bytes=_RESOLUTION_DIGEST_MAX_BYTES,
        )
    except CanonicalJSONError:
        raise SkillRegistryLimitExceededError(
            "the skill resolution exceeds its canonical size bound"
        ) from None


def _lock_document(lock: SkillVersionLock) -> dict[str, JsonValue]:
    return {
        "skill_id": lock.skill_id,
        "version": lock.version,
        "package_digest": lock.package_digest,
        "manifest_digest": lock.manifest_digest,
    }


__all__ = [
    "DEFAULT_MAX_DISCOVERY_RESULTS",
    "DEFAULT_MAX_REGISTRY_RECORDS",
    "DEFAULT_MAX_RESOLUTION_DEPTH",
    "DEFAULT_MAX_RESOLVED_SKILLS",
    "DEFAULT_MAX_VERSIONS_PER_SKILL",
    "MAX_AVAILABLE_TOOLS",
    "MAX_DISCOVERY_FILTER_TERMS",
    "MAX_DISCOVERY_NAME_LENGTH",
    "MAX_DISCOVERY_RESULTS_CEILING",
    "MAX_REGISTRY_RECORDS_CEILING",
    "MAX_RESOLUTION_DEPTH_CEILING",
    "MAX_RESOLVED_SKILLS_CEILING",
    "MAX_SELECTED_PATHS_CEILING",
    "MAX_TOOL_NAME_LENGTH",
    "MAX_VERSIONS_PER_SKILL_CEILING",
    "RESOLUTION_DIGEST_SCHEMA",
    "SkillCandidateEvaluationRequest",
    "SkillCandidateEvaluator",
    "SkillDependencyCycleError",
    "SkillDependencyError",
    "SkillDiscoveryQuery",
    "SkillDiscoveryResult",
    "SkillEvaluationUnverifiedError",
    "SkillMetadataEntry",
    "SkillMetadataResolution",
    "SkillNotApprovedError",
    "SkillPackageHolder",
    "SkillPackageIndex",
    "SkillPackageLoader",
    "SkillPackageUnavailableError",
    "SkillProhibitedCapabilityError",
    "SkillRegistry",
    "SkillRegistryError",
    "SkillRegistryIntegrityError",
    "SkillRegistryInvalidError",
    "SkillRegistryLimitExceededError",
    "SkillResolution",
    "SkillResolutionPinMismatchError",
    "SkillResourceLoad",
    "SkillReviewAction",
    "SkillReviewAuthority",
    "SkillReviewMismatchError",
    "SkillReviewRequest",
    "SkillReviewState",
    "SkillReviewUnverifiedError",
    "SkillReviewVerifier",
    "SkillScopeDeniedError",
    "SkillScopeUnmetError",
    "SkillToolUnavailableError",
    "SkillVersionConflictError",
    "SkillVersionLock",
    "SkillVersionRecord",
    "SkillVersionRevokedError",
]
