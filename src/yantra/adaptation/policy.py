"""Fixed authority-boundary and evidence policy checks for adaptation."""

from __future__ import annotations

from collections.abc import Mapping

from yantra.adaptation.models import (
    AdaptationCandidate,
    ContextCompilerParameters,
    EvidenceRecord,
    FailureRecoveryParameters,
    PolicyViolation,
    SkillParameters,
    StrategyTarget,
    ValidationResult,
    WorkflowParameters,
)
from yantra.integrations.accounts.policy import ProviderDataPolicy

DEFAULT_MAX_RETRIES = 1
MAX_RETRIES_WITH_CONSENT = 5

_LOCAL_DESTINATIONS = frozenset({"local", "local_model", "local_only", "device", "on_device"})
_DISALLOWED_SOURCE_MARKERS = (
    "google",
    "gmail",
    "gdrive",
    "workspace",
    "private_connector",
)
_EXECUTABLE_EXTENSIONS = frozenset(
    {
        ".py",
        ".sh",
        ".bash",
        ".zsh",
        ".ps1",
        ".bat",
        ".cmd",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".rb",
        ".pl",
        ".lua",
        ".php",
        ".jar",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".com",
        ".scr",
    }
)
_ALLOWED_SKILL_MEDIA_TYPES = frozenset({"text/plain", "text/markdown"})


def _violation(code: str, message: str) -> PolicyViolation:
    return PolicyViolation(code=code, message=message)


def _is_remote(destination: str) -> bool:
    normalized = destination.strip().lower()
    if normalized in _LOCAL_DESTINATIONS:
        return False
    return not (normalized.startswith("local_") or normalized.startswith("local-"))


def evidence_violations(
    evidence: EvidenceRecord, *, data_policy: ProviderDataPolicy | None = None
) -> tuple[PolicyViolation, ...]:
    """Return policy violations for one evidence record; empty means admissible."""
    policy = data_policy or ProviderDataPolicy()
    found: list[PolicyViolation] = []
    if not evidence.consented or not evidence.consent_ref:
        found.append(_violation("evidence_consent_required", "evidence requires explicit consent"))
    tag = evidence.source_tag.strip().lower()
    if any(marker in tag for marker in _DISALLOWED_SOURCE_MARKERS):
        found.append(
            _violation(
                "disallowed_evidence_source",
                f"evidence source {evidence.source_tag!r} is excluded from adaptation",
            )
        )
    provider = evidence.provider.strip().lower()
    if provider in {"google", "microsoft"}:
        decision = policy.check(
            provider,
            evidence.data_class,
            "adaptation",
            evidence.destination,
            disclosure_consent=evidence.disclosure_consent,
        )
        if not decision.allowed:
            found.append(
                _violation(
                    "provider_policy_denied",
                    f"provider policy denied adaptation evidence: {decision.reason}",
                )
            )
    elif _is_remote(evidence.destination) and not evidence.disclosure_consent:
        found.append(
            _violation(
                "disclosure_consent_required",
                "remote destination requires explicit disclosure consent",
            )
        )
    return tuple(found)


def _workflow_violations(parameters: WorkflowParameters) -> list[PolicyViolation]:
    found: list[PolicyViolation] = []
    nodes = list(parameters.proposed_order)
    index = {node: position for position, node in enumerate(nodes)}
    if sorted(parameters.external_effects) != sorted(parameters.baseline_external_effects):
        found.append(
            _violation(
                "workflow_external_effects_changed",
                "workflow candidate must preserve exact external effects",
            )
        )
    for edge in parameters.dependency_edges:
        if len(edge) != 2 or not edge[0].strip() or not edge[1].strip():
            found.append(_violation("workflow_dependency_invalid", "dependency edge is malformed"))
            continue
        dependency, dependent = edge
        if dependency not in index or dependent not in index:
            found.append(
                _violation(
                    "workflow_dependency_invalid",
                    "dependency edge references a node outside proposed_order",
                )
            )
            continue
        if dependency == dependent:
            found.append(_violation("workflow_dependency_cycle", "self-dependency is a cycle"))
            continue
        if index[dependency] > index[dependent]:
            found.append(
                _violation(
                    "workflow_dependency_order_violation",
                    f"dependency {dependency!r} must precede {dependent!r}",
                )
            )
    if not found:
        adjacency: dict[str, list[str]] = {node: [] for node in nodes}
        for dependency, dependent in parameters.dependency_edges:
            adjacency[dependency].append(dependent)
        state: dict[str, int] = {}

        def visits_cycle(node: str) -> bool:
            current = state.get(node, 0)
            if current == 1:
                return True
            if current == 2:
                return False
            state[node] = 1
            for neighbor in adjacency[node]:
                if visits_cycle(neighbor):
                    return True
            state[node] = 2
            return False

        if any(visits_cycle(node) for node in nodes):
            found.append(
                _violation("workflow_dependency_cycle", "dependency graph must be acyclic")
            )
    for role_key, role_value in parameters.role_assignments.items():
        if role_key not in index or not role_value.strip():
            found.append(
                _violation(
                    "workflow_role_assignment_invalid",
                    "role assignments must target workflow nodes with non-empty roles",
                )
            )
    return found


def executable_skill_findings(parameters: SkillParameters) -> tuple[str, ...]:
    """Identify executable content in a skill candidate."""
    findings: list[str] = []
    if parameters.entrypoint is not None:
        findings.append("skill candidate declares an entrypoint")
    for resource in parameters.resources:
        lowered_name = resource.filename.strip().lower()
        if any(lowered_name.endswith(ext) for ext in _EXECUTABLE_EXTENSIONS):
            findings.append(f"resource {resource.filename!r} is an executable or code file")
        if resource.media_type.strip().lower() not in _ALLOWED_SKILL_MEDIA_TYPES:
            findings.append(
                f"resource {resource.filename!r} has non-instruction media type "
                f"{resource.media_type!r}"
            )
        if resource.content.lstrip().startswith("#!"):
            findings.append(f"resource {resource.filename!r} contains a script shebang")
        if "\x00" in resource.content:
            findings.append(f"resource {resource.filename!r} contains binary content")
    return tuple(findings)


def check_candidate_policy(
    candidate: AdaptationCandidate,
    *,
    evidence: Mapping[str, EvidenceRecord],
    data_policy: ProviderDataPolicy | None = None,
) -> ValidationResult:
    """Validate a candidate against fixed authority boundaries and evidence rules."""
    found: list[PolicyViolation] = []

    if not candidate.evidence_ids:
        found.append(_violation("evidence_required", "candidate must reference evidence records"))
    for evidence_id in candidate.evidence_ids:
        record = evidence.get(evidence_id)
        if record is None:
            found.append(
                _violation("unknown_evidence", f"evidence {evidence_id!r} is not recorded")
            )
            continue
        if record.owner_id != candidate.owner_id:
            found.append(
                _violation(
                    "evidence_owner_mismatch",
                    f"evidence {evidence_id!r} belongs to another owner",
                )
            )
        for violation in evidence_violations(record, data_policy=data_policy):
            found.append(
                _violation(
                    f"evidence_{violation.code}",
                    f"evidence {evidence_id!r}: {violation.message}",
                )
            )

    if candidate.policy_overrides:
        found.append(
            _violation(
                "immutable_authority_boundary",
                "runtime policy, isolation, approvals and safety constraints are fixed",
            )
        )
    escalated_grants = sorted(set(candidate.tool_grants) - set(candidate.baseline_tool_grants))
    if escalated_grants:
        found.append(
            _violation(
                "grant_escalation",
                "candidate escalates tool or permission grants: " + ", ".join(escalated_grants),
            )
        )

    parameters = candidate.parameters
    if candidate.target is StrategyTarget.CONTEXT_COMPILER and isinstance(
        parameters, ContextCompilerParameters
    ):
        if not parameters.preserve_mandatory_instructions:
            found.append(
                _violation(
                    "mandatory_instruction_removal",
                    "mandatory instructions must never be removed",
                )
            )
        if not parameters.preserve_trust_labels:
            found.append(
                _violation(
                    "trust_label_removal",
                    "trust labels must never be removed",
                )
            )
    elif candidate.target is StrategyTarget.FAILURE_RECOVERY and isinstance(
        parameters, FailureRecoveryParameters
    ):
        if parameters.replay_side_effects:
            found.append(
                _violation(
                    "blind_side_effect_replay",
                    "failure recovery must not blindly replay side effects",
                )
            )
        if parameters.max_retries > MAX_RETRIES_WITH_CONSENT:
            found.append(
                _violation(
                    "retry_limit_out_of_range",
                    f"retry limit exceeds {MAX_RETRIES_WITH_CONSENT}",
                )
            )
        if (
            parameters.max_retries > DEFAULT_MAX_RETRIES
            and not candidate.consent.higher_retry_limit
        ):
            found.append(
                _violation(
                    "retry_limit_requires_consent",
                    "higher retry limits require explicit consent",
                )
            )
    elif candidate.target is StrategyTarget.WORKFLOW_OPTIMIZATION and isinstance(
        parameters, WorkflowParameters
    ):
        found.extend(_workflow_violations(parameters))
    elif candidate.target is StrategyTarget.SKILL_CANDIDATE and isinstance(
        parameters, SkillParameters
    ):
        findings = executable_skill_findings(parameters)
        if findings:
            found.append(
                _violation(
                    "executable_skill_content",
                    "; ".join(findings),
                )
            )

    return ValidationResult(valid=not found, violations=tuple(found))
