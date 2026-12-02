"""Focused tests for fail-closed isolated-worker capability admission.

Every positive case uses a mock trusted host record: the suite proves the
admission contract, never that a real isolation backend exists. Negative cases
are expected to fail closed before any launch could be attempted.
"""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from yantra.tools import workspace
from yantra.tools.isolation import (
    CONTROL_ORDER,
    ISOLATION_ADMISSION_CONTRACT_VERSION,
    REQUIRED_ISOLATION_CONTROLS,
    CapabilityStatus,
    ExecutionClass,
    IsolationAdmission,
    IsolationBackend,
    IsolationCapability,
    IsolationControl,
    IsolationDenialReason,
    IsolationEvidenceError,
    IsolationNotAdmittedError,
    IsolationPlatform,
    IsolationRequest,
    TrustedIsolationHost,
    WorkspaceBinding,
)
from yantra.tools.workspace import WorkspaceRoot

OWNER = UUID("123e4567-e89b-12d3-a456-426614174000")
OTHER_OWNER = UUID("0f8fad5b-d9cb-469f-a165-70867728950e")
INSTANCE_A = UUID("aaaaaaaa-1111-4111-8111-111111111111")
INSTANCE_B = UUID("bbbbbbbb-2222-4222-8222-222222222222")
SHA256 = "a" * 64

WORKSPACE = WorkspaceBinding(owner_id=OWNER, device=16_777_218, inode=42)


class FakeClock:
    """Injectable monotonic clock so expiry and deadline tests never sleep."""

    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _host(
    clock: FakeClock | None = None,
    *,
    platform: IsolationPlatform = IsolationPlatform.MACOS,
) -> TrustedIsolationHost:
    return TrustedIsolationHost(
        platform=platform, clock=clock if clock is not None else FakeClock()
    )


def _record(
    host: TrustedIsolationHost,
    *,
    controls: frozenset[IsolationControl] | None = None,
    status: CapabilityStatus = CapabilityStatus.VERIFIED,
    workspace_binding: WorkspaceBinding = WORKSPACE,
    ttl_seconds: float = 60.0,
    backend_instance_id: UUID = INSTANCE_A,
) -> IsolationCapability:
    return host.record_capability(
        backend=IsolationBackend.VIRTUAL_MACHINE,
        backend_instance_id=backend_instance_id,
        workspace=workspace_binding,
        controls=REQUIRED_ISOLATION_CONTROLS if controls is None else controls,
        evidence_sha256=SHA256,
        status=status,
        ttl_seconds=ttl_seconds,
    )


def _request(**overrides: object) -> IsolationRequest:
    values: dict[str, object] = {
        "execution_class": ExecutionClass.ISOLATED_CODE,
        "workspace": WORKSPACE,
        "configuration_generation": 1,
        "deadline": None,
    }
    values.update(overrides)
    return IsolationRequest(**values)  # type: ignore[arg-type]


def _capability(**overrides: object) -> IsolationCapability:
    values: dict[str, object] = {
        "capability_id": uuid4(),
        "backend": IsolationBackend.VIRTUAL_MACHINE,
        "platform": IsolationPlatform.MACOS,
        "backend_instance_id": INSTANCE_A,
        "configuration_generation": 1,
        "status": CapabilityStatus.VERIFIED,
        "controls": REQUIRED_ISOLATION_CONTROLS,
        "evidence_sha256": SHA256,
        "verified_at": 10.0,
        "expires_at": 70.0,
        "workspace": WORKSPACE,
    }
    values.update(overrides)
    return IsolationCapability(**values)  # type: ignore[arg-type]


# -- trusted classes and missing capability ---------------------------------


@pytest.mark.parametrize(
    "execution_class",
    [ExecutionClass.TRUSTED_IN_PROCESS, ExecutionClass.RESTRICTED_WORKER],
)
def test_trusted_handler_classes_are_never_admitted(execution_class: ExecutionClass) -> None:
    host = _host()
    _record(host)
    admission = IsolationAdmission(host)

    decision = admission.decide(_request(execution_class=execution_class))

    assert decision.allowed is False
    assert decision.reason is IsolationDenialReason.TRUSTED_HANDLER_ONLY
    assert decision.backend is None
    assert decision.evidence_present is False


def test_no_active_backend_denies() -> None:
    host = _host()
    _record(host)

    decision = IsolationAdmission(host).decide(_request())

    assert decision.allowed is False
    assert decision.reason is IsolationDenialReason.NO_SUPPORTED_BACKEND
    assert decision.backend is None


def test_deactivated_backend_denies() -> None:
    host = _host()
    capability = _record(host)
    host.activate(capability.capability_id)
    host.deactivate()

    decision = IsolationAdmission(host).decide(_request())

    assert decision.allowed is False
    assert decision.reason is IsolationDenialReason.NO_SUPPORTED_BACKEND


# -- evidence quality -------------------------------------------------------


def test_candidate_capability_denies() -> None:
    host = _host()
    capability = _record(host, status=CapabilityStatus.CANDIDATE)
    host.activate(capability.capability_id)

    decision = IsolationAdmission(host).decide(_request())

    assert decision.allowed is False
    assert decision.reason is IsolationDenialReason.CANDIDATE_CAPABILITY
    assert decision.evidence_present is True


def test_revoked_capability_denies() -> None:
    host = _host()
    capability = _record(host)
    host.activate(capability.capability_id)
    host.revoke(capability.capability_id)

    decision = IsolationAdmission(host).decide(_request())

    assert decision.allowed is False
    assert decision.reason is IsolationDenialReason.CAPABILITY_REVOKED


def test_incomplete_evidence_denies_with_canonical_missing_controls() -> None:
    host = _host()
    incomplete = REQUIRED_ISOLATION_CONTROLS - {
        IsolationControl.CREDENTIAL_EXCLUSION,
        IsolationControl.NETWORK_EGRESS,
    }
    capability = _record(host, controls=incomplete)
    host.activate(capability.capability_id)

    decision = IsolationAdmission(host).decide(_request())

    expected = tuple(control for control in CONTROL_ORDER if control not in incomplete)
    assert decision.allowed is False
    assert decision.reason is IsolationDenialReason.MISSING_CONTROL
    assert decision.missing_controls == expected
    assert decision.missing_controls == (
        IsolationControl.NETWORK_EGRESS,
        IsolationControl.CREDENTIAL_EXCLUSION,
    )


def test_expired_evidence_denies() -> None:
    clock = FakeClock(now=100.0)
    host = _host(clock)
    capability = _record(host, ttl_seconds=60.0)
    host.activate(capability.capability_id)
    clock.advance(60.0)

    decision = IsolationAdmission(host).decide(_request())

    assert decision.allowed is False
    assert decision.reason is IsolationDenialReason.EXPIRED_CAPABILITY


# -- configuration generation and backend identity -------------------------


def test_stale_configuration_generation_denies_before_launch() -> None:
    host = _host()
    capability = _record(host)
    host.activate(capability.capability_id)
    generation = host.rotate_configuration()

    decision = IsolationAdmission(host).decide(_request(configuration_generation=generation))

    assert generation == 2
    assert decision.allowed is False
    assert decision.reason is IsolationDenialReason.STALE_GENERATION
    assert decision.capability_generation == 1
    assert decision.configuration_generation == 2


def test_request_generation_mismatch_denies() -> None:
    host = _host()
    capability = _record(host)
    host.activate(capability.capability_id)
    host.rotate_configuration()

    decision = IsolationAdmission(host).decide(_request(configuration_generation=1))

    assert decision.allowed is False
    assert decision.reason is IsolationDenialReason.STALE_GENERATION


def test_revalidation_detects_replaced_backend() -> None:
    host = _host()
    capability = _record(host)
    host.activate(capability.capability_id)
    admission = IsolationAdmission(host)
    request = _request()
    first = admission.decide(request)
    assert first.allowed is True

    replacement = _record(host, backend_instance_id=INSTANCE_B)
    host.activate(replacement.capability_id)

    second = admission.revalidate(first, request)

    assert second.allowed is False
    assert second.reason is IsolationDenialReason.BACKEND_NOT_ACTIVE


def test_revalidation_denies_after_deactivation() -> None:
    host = _host()
    capability = _record(host)
    host.activate(capability.capability_id)
    admission = IsolationAdmission(host)
    request = _request()
    first = admission.decide(request)
    assert first.allowed is True

    host.deactivate()

    assert admission.revalidate(first, request).reason is IsolationDenialReason.NO_SUPPORTED_BACKEND


# -- workspace and owner identity ------------------------------------------


def test_owner_mismatch_denies() -> None:
    host = _host()
    capability = _record(host)
    host.activate(capability.capability_id)
    substituted = WorkspaceBinding(
        owner_id=OTHER_OWNER, device=WORKSPACE.device, inode=WORKSPACE.inode
    )

    decision = IsolationAdmission(host).decide(_request(workspace=substituted))

    assert decision.allowed is False
    assert decision.reason is IsolationDenialReason.OWNER_MISMATCH


def test_substituted_workspace_denies() -> None:
    host = _host()
    capability = _record(host)
    host.activate(capability.capability_id)
    substituted = WorkspaceBinding(
        owner_id=OWNER, device=WORKSPACE.device, inode=WORKSPACE.inode + 1
    )

    decision = IsolationAdmission(host).decide(_request(workspace=substituted))

    assert decision.allowed is False
    assert decision.reason is IsolationDenialReason.WORKSPACE_MISMATCH


# -- deadline ---------------------------------------------------------------


def test_deadline_exceeded_denies_before_launch() -> None:
    clock = FakeClock(now=100.0)
    host = _host(clock)
    capability = _record(host)
    host.activate(capability.capability_id)

    decision = IsolationAdmission(host).decide(_request(deadline=100.0))

    assert decision.allowed is False
    assert decision.reason is IsolationDenialReason.DEADLINE_EXCEEDED


# -- positive mock contract -------------------------------------------------


def test_positive_mock_admits_and_diagnostics_are_redacted() -> None:
    host = _host()
    capability = _record(host)
    host.activate(capability.capability_id)

    decision = IsolationAdmission(host).require(_request())

    assert decision.allowed is True
    assert decision.reason is None
    assert decision.backend is IsolationBackend.VIRTUAL_MACHINE
    assert decision.platform is IsolationPlatform.MACOS
    assert decision.missing_controls == ()
    assert decision.required_controls == CONTROL_ORDER

    diagnostics = decision.as_diagnostics()
    encoded = json.dumps(diagnostics, sort_keys=True)
    assert str(OWNER) not in encoded
    assert str(capability.capability_id) not in encoded
    assert SHA256 not in encoded
    assert {"allowed": True, "reason": None, "evidence_present": True} == {
        key: diagnostics[key] for key in ("allowed", "reason", "evidence_present")
    }
    assert diagnostics["contract_version"] == ISOLATION_ADMISSION_CONTRACT_VERSION


def test_require_raises_typed_redacted_error() -> None:
    host = _host()
    admission = IsolationAdmission(host)

    with pytest.raises(IsolationNotAdmittedError) as caught:
        admission.require(_request())

    error = caught.value
    assert error.code == "isolation_not_admitted"
    assert error.decision.reason is IsolationDenialReason.NO_SUPPORTED_BACKEND
    assert str(OWNER) not in str(error)
    assert "no_supported_backend" in str(error)


# -- typed rejection of unknown or malformed values ------------------------


def test_unknown_backend_is_rejected() -> None:
    with pytest.raises(ValueError):
        IsolationBackend("trusted_handler_subprocess")
    with pytest.raises(ValidationError):
        _capability(backend="subprocess")


def test_unknown_control_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _capability(controls={"root_shell"})
    with pytest.raises(ValueError):
        IsolationControl("full_host_access")


def test_unknown_platform_and_status_are_rejected() -> None:
    with pytest.raises(ValueError):
        IsolationPlatform("plan9")
    with pytest.raises(ValidationError):
        _capability(status="assumed")


def test_capability_requires_digest_and_ordered_expiry() -> None:
    with pytest.raises(ValidationError):
        _capability(evidence_sha256="not-a-digest")
    with pytest.raises(ValidationError):
        _capability(expires_at=10.0)


def test_request_rejects_non_finite_deadline() -> None:
    with pytest.raises(ValidationError):
        _request(deadline=float("inf"))


def test_host_rejects_unknown_or_foreign_capability() -> None:
    host = _host()
    with pytest.raises(IsolationEvidenceError):
        host.activate(uuid4())

    other_host = _host(platform=IsolationPlatform.LINUX)
    foreign = _capability(platform=IsolationPlatform.WINDOWS)
    with pytest.raises(IsolationEvidenceError):
        other_host.activate(foreign.capability_id)


# -- binding to the real workspace primitive -------------------------------

_CAPABILITIES = workspace.workspace_capabilities()
requires_workspace_io = pytest.mark.skipif(
    not (_CAPABILITIES.safe_read and _CAPABILITIES.safe_create and _CAPABILITIES.safe_replace),
    reason="host lacks the required workspace filesystem primitives",
)


@requires_workspace_io
def test_workspace_binding_matches_real_root_identity(tmp_path: Path) -> None:
    root = WorkspaceRoot.open(tmp_path, owner_id=OWNER)
    binding = WorkspaceBinding.from_root(root)
    host = _host()
    capability = _record(host, workspace_binding=binding)
    host.activate(capability.capability_id)

    decision = IsolationAdmission(host).decide(_request(workspace=binding))

    assert binding.owner_id == OWNER
    assert binding.device == root.identity.device
    assert binding.inode == root.identity.inode
    assert decision.allowed is True


def test_reactivation_does_not_restore_a_prior_admission() -> None:
    host = _host()
    capability = _record(host)
    host.activate(capability.capability_id)
    admission = IsolationAdmission(host)
    request = _request()
    first = admission.require(request)

    host.deactivate()
    host.activate(capability.capability_id)

    assert admission.revalidate(first, request).reason is IsolationDenialReason.BACKEND_NOT_ACTIVE
    assert admission.decide(request).allowed
