"""Focused tests for fail-closed controlled-interaction admission.

Every browser or desktop claim in this suite is a trusted-host fixture. The
suite proves the admission contract only: no browser, driver, window, screen,
socket or live profile is touched. Negative cases must fail closed before any
adapter could act.
"""

from __future__ import annotations

import json
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from yantra.tools.interaction import (
    CONSEQUENTIAL_OPERATIONS,
    CONTROL_ORDER,
    DEFAULT_APPROVAL_TTL_SECONDS,
    INTERACTION_ADMISSION_CONTRACT_VERSION,
    OBSERVATION_OPERATIONS,
    OPERATIONS_BY_SURFACE,
    PROHIBITED_OPERATIONS,
    REQUIRED_CONTROLS_BY_SURFACE,
    EvidenceStatus,
    InteractionAdmission,
    InteractionAdmissionDecision,
    InteractionApproval,
    InteractionBackend,
    InteractionControl,
    InteractionDenialReason,
    InteractionEvidence,
    InteractionEvidenceError,
    InteractionNotAdmittedError,
    InteractionOperation,
    InteractionPreview,
    InteractionRequest,
    InteractionSurface,
    InteractionTarget,
    TrustedInteractionHost,
)
from yantra.tools.policy import PolicyEffect

OWNER = UUID("123e4567-e89b-12d3-a456-426614174000")
OTHER_OWNER = UUID("0f8fad5b-d9cb-469f-a165-70867728950e")
APPROVER = UUID("7a1d1e2f-3333-4444-8555-666666666666")
CONTEXT = UUID("aaaaaaaa-1111-4111-8111-111111111111")
OTHER_CONTEXT = UUID("bbbbbbbb-2222-4222-8222-222222222222")
TARGET = UUID("cccccccc-3333-4333-8333-333333333333")
OTHER_TARGET = UUID("dddddddd-4444-4444-8444-444444444444")
STATE_A = "a" * 64
STATE_B = "b" * 64
EVIDENCE_DIGEST = "c" * 64
FAKE_DIGEST = "d" * 64

BROWSER_TARGET = InteractionTarget(
    surface=InteractionSurface.BROWSER,
    context_id=CONTEXT,
    target_id=TARGET,
    state_sha256=STATE_A,
)
DESKTOP_TARGET = InteractionTarget(
    surface=InteractionSurface.DESKTOP,
    context_id=CONTEXT,
    target_id=TARGET,
    state_sha256=STATE_A,
    application_id="com.example.editor",
)


class FakeClock:
    """Injectable monotonic clock so expiry and deadline tests never sleep."""

    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _host(
    clock: FakeClock | None = None, *, durable_effect_journal: bool = False
) -> TrustedInteractionHost:
    return TrustedInteractionHost(
        clock=clock if clock is not None else FakeClock(),
        durable_effect_journal=durable_effect_journal,
    )


def _default_target(surface: InteractionSurface) -> InteractionTarget:
    return BROWSER_TARGET if surface is InteractionSurface.BROWSER else DESKTOP_TARGET


def _backend(surface: InteractionSurface) -> InteractionBackend:
    if surface is InteractionSurface.BROWSER:
        return InteractionBackend.ISOLATED_BROWSER_CONTEXT
    return InteractionBackend.CONTROLLED_DESKTOP_TARGET


def _record(
    host: TrustedInteractionHost,
    *,
    surface: InteractionSurface = InteractionSurface.BROWSER,
    target: InteractionTarget | None = None,
    owner_id: UUID = OWNER,
    controls: frozenset[InteractionControl] | None = None,
    status: EvidenceStatus = EvidenceStatus.VERIFIED,
    ttl_seconds: float = 60.0,
    activate: bool = True,
) -> InteractionEvidence:
    evidence = host.record_evidence(
        surface=surface,
        backend=_backend(surface),
        owner_id=owner_id,
        target=target if target is not None else _default_target(surface),
        controls=(
            frozenset(REQUIRED_CONTROLS_BY_SURFACE[surface]) if controls is None else controls
        ),
        evidence_sha256=EVIDENCE_DIGEST,
        status=status,
        ttl_seconds=ttl_seconds,
    )
    if activate:
        host.activate(evidence.evidence_id)
    return evidence


def _request(
    host: TrustedInteractionHost,
    *,
    surface: InteractionSurface = InteractionSurface.BROWSER,
    operation: InteractionOperation = InteractionOperation.OBSERVE_PAGE,
    target: InteractionTarget | None = None,
    owner_id: UUID = OWNER,
    configuration_generation: int | None = None,
    authority_epoch: int | None = None,
    action_sha256: str | None = None,
    preview: InteractionPreview | None = None,
    approval: InteractionApproval | None = None,
    model_target_hint: str | None = None,
    model_coordinates: tuple[int, int] | None = None,
    deadline: float | None = None,
) -> InteractionRequest:
    return InteractionRequest(
        owner_id=owner_id,
        surface=surface,
        operation=operation,
        target=target if target is not None else _default_target(surface),
        configuration_generation=(
            host.configuration_generation
            if configuration_generation is None
            else configuration_generation
        ),
        authority_epoch=(host.authority_epoch if authority_epoch is None else authority_epoch),
        action_sha256=action_sha256
        if action_sha256 is not None
        else (preview.action_sha256 if preview is not None else None),
        preview=preview,
        approval=approval,
        model_target_hint=model_target_hint,
        model_coordinates=model_coordinates,
        deadline=deadline,
    )


def _prepared(
    host: TrustedInteractionHost,
    *,
    surface: InteractionSurface = InteractionSurface.BROWSER,
    operation: InteractionOperation = InteractionOperation.SUBMIT_FORM,
    target: InteractionTarget | None = None,
    approve: bool = True,
    preview_ttl: float = DEFAULT_APPROVAL_TTL_SECONDS,
    approval_ttl: float = DEFAULT_APPROVAL_TTL_SECONDS,
) -> tuple[InteractionPreview, InteractionApproval | None]:
    resolved = target if target is not None else _default_target(surface)
    preview = host.mint_preview(
        action_sha256=FAKE_DIGEST,
        owner_id=OWNER,
        surface=surface,
        operation=operation,
        target=resolved,
        ttl_seconds=preview_ttl,
    )
    approval = None
    if approve:
        approval = host.record_approval(preview, approver_id=OWNER, ttl_seconds=approval_ttl)
    return preview, approval


def _fake_preview(
    host: TrustedInteractionHost,
    *,
    surface: InteractionSurface = InteractionSurface.BROWSER,
    operation: InteractionOperation = InteractionOperation.SUBMIT_FORM,
    target: InteractionTarget | None = None,
) -> InteractionPreview:
    resolved = target if target is not None else _default_target(surface)
    now = host.now()
    return InteractionPreview(
        preview_id=uuid4(),
        owner_id=OWNER,
        surface=surface,
        operation=operation,
        target=resolved,
        configuration_generation=host.configuration_generation,
        authority_epoch=host.authority_epoch,
        issued_at=now,
        expires_at=now + 60.0,
        action_sha256=FAKE_DIGEST,
        preview_sha256=FAKE_DIGEST,
    )


# ---------------------------------------------------------------------------
# Observation admission
# ---------------------------------------------------------------------------


def test_browser_observation_is_admitted_under_exact_scope() -> None:
    host = _host()
    evidence = _record(host)
    decision = InteractionAdmission(host).require(_request(host))

    assert decision.effect is PolicyEffect.ALLOW
    assert decision.reason is None
    assert decision.backend is InteractionBackend.ISOLATED_BROWSER_CONTEXT
    assert decision.evidence_id == evidence.evidence_id
    assert decision.owner_match and decision.context_match
    assert decision.target_match and decision.state_match
    assert decision.dispatch_permitted is True


def test_desktop_observation_is_admitted_with_its_own_backend() -> None:
    host = _host()
    _record(host, surface=InteractionSurface.DESKTOP)
    decision = InteractionAdmission(host).require(
        _request(
            host,
            surface=InteractionSurface.DESKTOP,
            operation=InteractionOperation.OBSERVE_WINDOW,
        )
    )

    assert decision.effect is PolicyEffect.ALLOW
    assert decision.backend is InteractionBackend.CONTROLLED_DESKTOP_TARGET
    assert decision.dispatch_permitted is True


@pytest.mark.parametrize("surface", list(InteractionSurface))
def test_absent_backend_denies(surface: InteractionSurface) -> None:
    host = _host()
    operation = (
        InteractionOperation.OBSERVE_PAGE
        if surface is InteractionSurface.BROWSER
        else InteractionOperation.OBSERVE_WINDOW
    )
    decision = InteractionAdmission(host).decide(
        _request(host, surface=surface, operation=operation)
    )

    assert decision.effect is PolicyEffect.DENY
    assert decision.reason is InteractionDenialReason.NO_SUPPORTED_BACKEND
    assert decision.evidence_present is False
    assert decision.dispatch_permitted is False


@pytest.mark.parametrize(
    ("surface", "operation"),
    [
        (InteractionSurface.DESKTOP, InteractionOperation.OBSERVE_PAGE),
        (InteractionSurface.BROWSER, InteractionOperation.OBSERVE_WINDOW),
    ],
)
def test_surface_operation_mismatch_denies(
    surface: InteractionSurface, operation: InteractionOperation
) -> None:
    host = _host()
    _record(host, surface=surface)
    decision = InteractionAdmission(host).decide(
        _request(host, surface=surface, operation=operation)
    )

    assert decision.effect is PolicyEffect.DENY
    assert decision.reason is InteractionDenialReason.UNSUPPORTED_SURFACE_OPERATION


def test_deactivated_backend_denies() -> None:
    host = _host()
    _record(host)
    host.deactivate(InteractionSurface.BROWSER)
    decision = InteractionAdmission(host).decide(_request(host))

    assert decision.reason is InteractionDenialReason.NO_SUPPORTED_BACKEND


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (EvidenceStatus.CANDIDATE, InteractionDenialReason.CANDIDATE_EVIDENCE),
        (EvidenceStatus.REVOKED, InteractionDenialReason.EVIDENCE_REVOKED),
    ],
)
def test_non_verified_evidence_denies(
    status: EvidenceStatus, reason: InteractionDenialReason
) -> None:
    host = _host()
    _record(host, status=status)
    decision = InteractionAdmission(host).decide(_request(host))

    assert decision.effect is PolicyEffect.DENY
    assert decision.reason is reason


# ---------------------------------------------------------------------------
# Controls, egress and OS permissions
# ---------------------------------------------------------------------------


def test_missing_browser_egress_control_denies() -> None:
    host = _host()
    controls = frozenset(REQUIRED_CONTROLS_BY_SURFACE[InteractionSurface.BROWSER]) - {
        InteractionControl.EGRESS_ENFORCEMENT_ALL_SUBRESOURCES
    }
    _record(host, controls=controls)
    decision = InteractionAdmission(host).decide(_request(host))

    assert decision.effect is PolicyEffect.DENY
    assert decision.reason is InteractionDenialReason.MISSING_CONTROL
    assert decision.missing_controls == (InteractionControl.EGRESS_ENFORCEMENT_ALL_SUBRESOURCES,)


def test_missing_desktop_os_permission_denies() -> None:
    host = _host()
    controls = frozenset(REQUIRED_CONTROLS_BY_SURFACE[InteractionSurface.DESKTOP]) - {
        InteractionControl.OS_SCREEN_CAPTURE_PERMISSION
    }
    _record(host, surface=InteractionSurface.DESKTOP, controls=controls)
    decision = InteractionAdmission(host).decide(
        _request(
            host,
            surface=InteractionSurface.DESKTOP,
            operation=InteractionOperation.OBSERVE_WINDOW,
        )
    )

    assert decision.reason is InteractionDenialReason.MISSING_CONTROL
    assert decision.missing_controls == (InteractionControl.OS_SCREEN_CAPTURE_PERMISSION,)


def test_missing_controls_are_reported_in_canonical_order() -> None:
    host = _host()
    _record(host, controls=frozenset())
    decision = InteractionAdmission(host).decide(_request(host))

    expected = tuple(
        control
        for control in CONTROL_ORDER
        if control in REQUIRED_CONTROLS_BY_SURFACE[InteractionSurface.BROWSER]
    )
    assert decision.missing_controls == expected


# ---------------------------------------------------------------------------
# Time, generations and authority
# ---------------------------------------------------------------------------


def test_expired_evidence_denies() -> None:
    clock = FakeClock()
    host = _host(clock)
    _record(host, ttl_seconds=5.0)
    clock.advance(6.0)
    decision = InteractionAdmission(host).decide(_request(host))

    assert decision.reason is InteractionDenialReason.EXPIRED_EVIDENCE


def test_stale_configuration_generation_denies() -> None:
    host = _host()
    _record(host)
    stale = _request(host)
    host.rotate_configuration()
    decision = InteractionAdmission(host).decide(stale)

    assert decision.reason is InteractionDenialReason.STALE_GENERATION


def test_request_generation_mismatch_denies() -> None:
    host = _host()
    _record(host)
    decision = InteractionAdmission(host).decide(
        _request(host, configuration_generation=host.configuration_generation + 1)
    )

    assert decision.reason is InteractionDenialReason.STALE_GENERATION


def test_authority_rotation_denies_old_evidence() -> None:
    host = _host()
    _record(host)
    host.rotate_authority()
    decision = InteractionAdmission(host).decide(_request(host))

    assert decision.reason is InteractionDenialReason.STALE_AUTHORITY_EPOCH


def test_request_authority_epoch_mismatch_denies() -> None:
    host = _host()
    _record(host)
    decision = InteractionAdmission(host).decide(
        _request(host, authority_epoch=host.authority_epoch + 1)
    )

    assert decision.reason is InteractionDenialReason.STALE_AUTHORITY_EPOCH


def test_deadline_exceeded_denies() -> None:
    clock = FakeClock()
    host = _host(clock)
    _record(host)
    decision = InteractionAdmission(host).decide(_request(host, deadline=clock.now))

    assert decision.reason is InteractionDenialReason.DEADLINE_EXCEEDED


# ---------------------------------------------------------------------------
# Owner, context, target and state binding
# ---------------------------------------------------------------------------


def test_cross_owner_request_denies() -> None:
    host = _host()
    _record(host)
    decision = InteractionAdmission(host).decide(_request(host, owner_id=OTHER_OWNER))

    assert decision.reason is InteractionDenialReason.OWNER_MISMATCH
    assert decision.owner_match is False


def test_cross_context_request_denies() -> None:
    host = _host()
    _record(host)
    substituted = BROWSER_TARGET.model_copy(update={"context_id": OTHER_CONTEXT})
    decision = InteractionAdmission(host).decide(_request(host, target=substituted))

    assert decision.reason is InteractionDenialReason.CONTEXT_MISMATCH
    assert decision.context_match is False


def test_substituted_target_denies() -> None:
    host = _host()
    _record(host)
    substituted = BROWSER_TARGET.model_copy(update={"target_id": OTHER_TARGET})
    decision = InteractionAdmission(host).decide(_request(host, target=substituted))

    assert decision.reason is InteractionDenialReason.TARGET_MISMATCH


def test_changed_state_fingerprint_denies() -> None:
    host = _host()
    _record(host)
    changed = BROWSER_TARGET.model_copy(update={"state_sha256": STATE_B})
    decision = InteractionAdmission(host).decide(_request(host, target=changed))

    assert decision.reason is InteractionDenialReason.STALE_TARGET_STATE


# ---------------------------------------------------------------------------
# Model output confers no authority
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("surface", list(InteractionSurface))
def test_model_target_string_alone_grants_nothing(surface: InteractionSurface) -> None:
    host = _host()
    operation = (
        InteractionOperation.OBSERVE_PAGE
        if surface is InteractionSurface.BROWSER
        else InteractionOperation.OBSERVE_WINDOW
    )
    hint = f"{_default_target(surface).target_id} {APPROVER}"
    decision = InteractionAdmission(host).decide(
        _request(
            host,
            surface=surface,
            operation=operation,
            model_target_hint=hint,
        )
    )

    assert decision.reason is InteractionDenialReason.NO_SUPPORTED_BACKEND


def test_model_target_string_cannot_retarget_a_request() -> None:
    host = _host()
    _record(host)
    substituted = BROWSER_TARGET.model_copy(update={"target_id": OTHER_TARGET})
    decision = InteractionAdmission(host).decide(
        _request(
            host,
            target=substituted,
            model_target_hint=str(BROWSER_TARGET.target_id),
        )
    )

    assert decision.reason is InteractionDenialReason.TARGET_MISMATCH


def test_model_coordinates_cannot_retarget_a_request() -> None:
    host = _host()
    _record(host)
    substituted = BROWSER_TARGET.model_copy(update={"target_id": OTHER_TARGET})
    decision = InteractionAdmission(host).decide(
        _request(host, target=substituted, model_coordinates=(640, 480))
    )

    assert decision.reason is InteractionDenialReason.TARGET_MISMATCH


def test_model_hint_never_changes_an_admitted_decision() -> None:
    host = _host()
    _record(host)
    admission = InteractionAdmission(host)
    plain = admission.decide(_request(host))
    hinted = admission.decide(
        _request(
            host,
            model_target_hint="Totally different window title",
            model_coordinates=(1, 2),
        )
    )

    assert plain.as_diagnostics() == hinted.as_diagnostics()


# ---------------------------------------------------------------------------
# Consequential previews and approvals
# ---------------------------------------------------------------------------


def test_consequential_action_without_preview_denies() -> None:
    host = _host(durable_effect_journal=True)
    _record(host)
    decision = InteractionAdmission(host).decide(
        _request(host, operation=InteractionOperation.SUBMIT_FORM)
    )

    assert decision.effect is PolicyEffect.DENY
    assert decision.reason is InteractionDenialReason.PREVIEW_REQUIRED
    assert decision.dispatch_permitted is False


def test_consequential_action_with_exact_preview_still_requires_approval() -> None:
    host = _host(durable_effect_journal=True)
    _record(host)
    preview, _ = _prepared(host, approve=False)
    decision = InteractionAdmission(host).decide(
        _request(
            host,
            operation=InteractionOperation.SUBMIT_FORM,
            preview=preview,
        )
    )

    assert decision.effect is PolicyEffect.APPROVAL_REQUIRED
    assert decision.reason is InteractionDenialReason.APPROVAL_REQUIRED
    assert decision.dispatch_permitted is False


def test_fabricated_preview_denies() -> None:
    host = _host(durable_effect_journal=True)
    _record(host)
    preview = _fake_preview(host)
    decision = InteractionAdmission(host).decide(
        _request(
            host,
            operation=InteractionOperation.SUBMIT_FORM,
            preview=preview,
        )
    )

    assert decision.reason is InteractionDenialReason.PREVIEW_MISMATCH


def test_preview_for_another_operation_denies() -> None:
    host = _host(durable_effect_journal=True)
    _record(host)
    preview, approval = _prepared(host, operation=InteractionOperation.SUBMIT_FORM)
    decision = InteractionAdmission(host).decide(
        _request(
            host,
            operation=InteractionOperation.CLICK,
            preview=preview,
            approval=approval,
        )
    )

    assert decision.reason is InteractionDenialReason.PREVIEW_MISMATCH


def test_expired_preview_denies() -> None:
    clock = FakeClock()
    host = _host(clock, durable_effect_journal=True)
    _record(host)
    preview, approval = _prepared(host, preview_ttl=5.0, approval_ttl=60.0)
    clock.advance(6.0)
    decision = InteractionAdmission(host).decide(
        _request(
            host,
            operation=InteractionOperation.SUBMIT_FORM,
            preview=preview,
            approval=approval,
        )
    )

    assert decision.reason is InteractionDenialReason.PREVIEW_EXPIRED


def test_changed_target_state_invalidates_preview() -> None:
    host = _host(durable_effect_journal=True)
    _record(host)
    preview, approval = _prepared(host)
    _record(
        host,
        target=BROWSER_TARGET.model_copy(update={"state_sha256": STATE_B}),
    )
    decision = InteractionAdmission(host).decide(
        _request(
            host,
            operation=InteractionOperation.SUBMIT_FORM,
            preview=preview,
            approval=approval,
        )
    )

    assert decision.reason is InteractionDenialReason.STALE_TARGET_STATE


def test_fabricated_approval_denies() -> None:
    host = _host(durable_effect_journal=True)
    _record(host)
    preview, approval = _prepared(host)
    assert approval is not None
    forged = approval.model_copy(update={"approval_id": uuid4()})
    decision = InteractionAdmission(host).decide(
        _request(
            host,
            operation=InteractionOperation.SUBMIT_FORM,
            preview=preview,
            approval=forged,
        )
    )

    assert decision.reason is InteractionDenialReason.APPROVAL_MISMATCH


def test_approval_for_another_preview_denies() -> None:
    host = _host(durable_effect_journal=True)
    _record(host)
    first, first_approval = _prepared(host)
    second, _ = _prepared(host)
    decision = InteractionAdmission(host).decide(
        _request(
            host,
            operation=InteractionOperation.SUBMIT_FORM,
            preview=second,
            approval=first_approval,
        )
    )

    assert first.preview_id != second.preview_id
    assert decision.reason is InteractionDenialReason.APPROVAL_MISMATCH


def test_expired_approval_denies() -> None:
    clock = FakeClock()
    host = _host(clock, durable_effect_journal=True)
    _record(host)
    preview, approval = _prepared(host, preview_ttl=60.0, approval_ttl=5.0)
    clock.advance(6.0)
    decision = InteractionAdmission(host).decide(
        _request(
            host,
            operation=InteractionOperation.SUBMIT_FORM,
            preview=preview,
            approval=approval,
        )
    )

    assert decision.reason is InteractionDenialReason.APPROVAL_EXPIRED


def test_exact_preview_and_approval_without_journal_denies() -> None:
    host = _host()
    _record(host)
    preview, approval = _prepared(host)
    decision = InteractionAdmission(host).decide(
        _request(
            host,
            operation=InteractionOperation.SUBMIT_FORM,
            preview=preview,
            approval=approval,
        )
    )

    assert decision.effect is PolicyEffect.DENY
    assert decision.reason is InteractionDenialReason.DURABILITY_UNAVAILABLE
    assert decision.dispatch_permitted is False


def test_consequential_action_is_never_dispatched_even_with_journal() -> None:
    host = _host(durable_effect_journal=True)
    _record(host)
    preview, approval = _prepared(host)
    decision = InteractionAdmission(host).decide(
        _request(
            host,
            operation=InteractionOperation.SUBMIT_FORM,
            preview=preview,
            approval=approval,
        )
    )

    assert decision.effect is PolicyEffect.ALLOW
    assert decision.dispatch_permitted is False
    with pytest.raises(InteractionNotAdmittedError):
        InteractionAdmission(host).require(
            _request(
                host,
                operation=InteractionOperation.SUBMIT_FORM,
                preview=preview,
                approval=approval,
            )
        )


# ---------------------------------------------------------------------------
# Prohibited mail delivery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("operation", sorted(PROHIBITED_OPERATIONS, key=str))
def test_prohibited_mail_delivery_always_denies(operation: InteractionOperation) -> None:
    host = _host(durable_effect_journal=True)
    _record(host)
    decision = InteractionAdmission(host).decide(_request(host, operation=operation))

    assert decision.effect is PolicyEffect.DENY
    assert decision.reason is InteractionDenialReason.DENIED_MAIL_DELIVERY


def test_delivery_denies_before_any_preview_or_approval_is_consulted() -> None:
    host = _host(durable_effect_journal=True)
    _record(host)
    preview = _fake_preview(host)
    decision = InteractionAdmission(host).decide(
        _request(
            host,
            operation=InteractionOperation.MAIL_DELIVERY,
            preview=preview,
        )
    )

    assert decision.reason is InteractionDenialReason.DENIED_MAIL_DELIVERY
    assert decision.preview_present is True


def test_operation_classification_is_complete_and_disjoint() -> None:
    assert OBSERVATION_OPERATIONS | CONSEQUENTIAL_OPERATIONS | PROHIBITED_OPERATIONS == (
        frozenset(InteractionOperation)
    )
    assert not OBSERVATION_OPERATIONS & CONSEQUENTIAL_OPERATIONS
    assert not OBSERVATION_OPERATIONS & PROHIBITED_OPERATIONS
    assert not CONSEQUENTIAL_OPERATIONS & PROHIBITED_OPERATIONS
    for operations in OPERATIONS_BY_SURFACE.values():
        assert PROHIBITED_OPERATIONS <= operations
        assert operations <= frozenset(InteractionOperation)


# ---------------------------------------------------------------------------
# Revalidation and host trust boundary
# ---------------------------------------------------------------------------


def test_revalidation_denies_after_deactivation() -> None:
    host = _host()
    _record(host)
    request = _request(host)
    admission = InteractionAdmission(host)
    decision = admission.require(request)
    host.deactivate(InteractionSurface.BROWSER)
    current = admission.revalidate(decision, request)

    assert current.reason is InteractionDenialReason.NO_SUPPORTED_BACKEND


def test_revalidation_detects_replaced_evidence() -> None:
    host = _host()
    _record(host)
    request = _request(host)
    admission = InteractionAdmission(host)
    decision = admission.require(request)
    _record(host)
    current = admission.revalidate(decision, request)

    assert current.effect is PolicyEffect.DENY
    assert current.reason is InteractionDenialReason.EVIDENCE_REPLACED


def test_revalidation_denies_when_state_changed_after_admission() -> None:
    host = _host()
    _record(host)
    request = _request(host)
    admission = InteractionAdmission(host)
    decision = admission.require(request)
    _record(
        host,
        target=BROWSER_TARGET.model_copy(update={"state_sha256": STATE_B}),
    )
    current = admission.revalidate(decision, request)

    assert current.reason is InteractionDenialReason.STALE_TARGET_STATE


def test_host_rejects_unknown_evidence() -> None:
    host = _host()
    with pytest.raises(InteractionEvidenceError):
        host.activate(uuid4())
    with pytest.raises(InteractionEvidenceError):
        host.revoke(uuid4())


def test_preview_minting_requires_consequential_operation_and_evidence() -> None:
    host = _host()
    with pytest.raises(InteractionEvidenceError):
        host.mint_preview(
            action_sha256=FAKE_DIGEST,
            owner_id=OWNER,
            surface=InteractionSurface.BROWSER,
            operation=InteractionOperation.SUBMIT_FORM,
            target=BROWSER_TARGET,
        )

    _record(host)
    with pytest.raises(InteractionEvidenceError):
        host.mint_preview(
            action_sha256=FAKE_DIGEST,
            owner_id=OWNER,
            surface=InteractionSurface.BROWSER,
            operation=InteractionOperation.OBSERVE_PAGE,
            target=BROWSER_TARGET,
        )
    with pytest.raises(InteractionEvidenceError):
        host.mint_preview(
            action_sha256=FAKE_DIGEST,
            owner_id=OTHER_OWNER,
            surface=InteractionSurface.BROWSER,
            operation=InteractionOperation.SUBMIT_FORM,
            target=BROWSER_TARGET,
        )


def test_approval_requires_a_host_minted_live_preview() -> None:
    clock = FakeClock()
    host = _host(clock)
    _record(host)
    preview, _ = _prepared(host, approve=False)
    with pytest.raises(InteractionEvidenceError):
        host.record_approval(_fake_preview(host), approver_id=OWNER)

    clock.advance(61.0)
    with pytest.raises(InteractionEvidenceError):
        host.record_approval(preview, approver_id=OWNER)


def test_require_raises_typed_redacted_error() -> None:
    host = _host()
    decision = InteractionAdmission(host).decide(_request(host))
    with pytest.raises(InteractionNotAdmittedError) as excinfo:
        InteractionAdmission(host).require(_request(host))

    assert excinfo.value.decision == decision
    assert "no_supported_backend" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Data-contract enforcement
# ---------------------------------------------------------------------------


def test_unknown_operation_and_backend_values_are_rejected() -> None:
    with pytest.raises(ValueError):
        InteractionOperation("teleport_pointer")
    with pytest.raises(ValueError):
        InteractionBackend("browser_driver")
    with pytest.raises(ValidationError):
        InteractionRequest.model_validate(
            {
                "owner_id": str(OWNER),
                "surface": "browser",
                "operation": "teleport_pointer",
                "target": {
                    "surface": "browser",
                    "context_id": str(CONTEXT),
                    "target_id": str(TARGET),
                    "state_sha256": STATE_A,
                },
                "configuration_generation": 1,
                "authority_epoch": 0,
            }
        )


def test_backend_and_control_surfaces_cannot_mix() -> None:
    host = _host()
    with pytest.raises(ValidationError):
        host.record_evidence(
            surface=InteractionSurface.DESKTOP,
            backend=InteractionBackend.ISOLATED_BROWSER_CONTEXT,
            owner_id=OWNER,
            target=DESKTOP_TARGET,
            controls=REQUIRED_CONTROLS_BY_SURFACE[InteractionSurface.DESKTOP],
            evidence_sha256=EVIDENCE_DIGEST,
        )
    with pytest.raises(ValidationError):
        host.record_evidence(
            surface=InteractionSurface.BROWSER,
            backend=InteractionBackend.ISOLATED_BROWSER_CONTEXT,
            owner_id=OWNER,
            target=BROWSER_TARGET,
            controls=REQUIRED_CONTROLS_BY_SURFACE[InteractionSurface.DESKTOP],
            evidence_sha256=EVIDENCE_DIGEST,
        )


def test_target_shape_matches_surface() -> None:
    with pytest.raises(ValidationError):
        InteractionTarget(
            surface=InteractionSurface.BROWSER,
            context_id=CONTEXT,
            target_id=TARGET,
            state_sha256=STATE_A,
            application_id="com.example.editor",
        )
    with pytest.raises(ValidationError):
        InteractionTarget(
            surface=InteractionSurface.DESKTOP,
            context_id=CONTEXT,
            target_id=TARGET,
            state_sha256=STATE_A,
        )


def test_evidence_requires_digest_and_ordered_expiry() -> None:
    host = _host()
    with pytest.raises(ValidationError):
        InteractionEvidence(
            evidence_id=uuid4(),
            surface=InteractionSurface.BROWSER,
            backend=InteractionBackend.ISOLATED_BROWSER_CONTEXT,
            owner_id=OWNER,
            target=BROWSER_TARGET,
            controls=frozenset(REQUIRED_CONTROLS_BY_SURFACE[InteractionSurface.BROWSER]),
            status=EvidenceStatus.VERIFIED,
            configuration_generation=1,
            authority_epoch=0,
            evidence_sha256="not-a-digest",
            verified_at=1.0,
            expires_at=2.0,
        )
    with pytest.raises(ValidationError):
        InteractionEvidence(
            evidence_id=uuid4(),
            surface=InteractionSurface.BROWSER,
            backend=InteractionBackend.ISOLATED_BROWSER_CONTEXT,
            owner_id=OWNER,
            target=BROWSER_TARGET,
            controls=frozenset(REQUIRED_CONTROLS_BY_SURFACE[InteractionSurface.BROWSER]),
            status=EvidenceStatus.VERIFIED,
            configuration_generation=1,
            authority_epoch=0,
            evidence_sha256=EVIDENCE_DIGEST,
            verified_at=host.now(),
            expires_at=host.now(),
        )


def test_preview_model_is_consequential_and_ordered() -> None:
    with pytest.raises(ValidationError):
        InteractionPreview(
            preview_id=uuid4(),
            owner_id=OWNER,
            surface=InteractionSurface.BROWSER,
            operation=InteractionOperation.OBSERVE_PAGE,
            target=BROWSER_TARGET,
            configuration_generation=1,
            authority_epoch=0,
            issued_at=1.0,
            expires_at=2.0,
            action_sha256=FAKE_DIGEST,
            preview_sha256=FAKE_DIGEST,
        )
    with pytest.raises(ValidationError):
        InteractionPreview(
            preview_id=uuid4(),
            owner_id=OWNER,
            surface=InteractionSurface.BROWSER,
            operation=InteractionOperation.SUBMIT_FORM,
            target=BROWSER_TARGET,
            configuration_generation=1,
            authority_epoch=0,
            issued_at=2.0,
            expires_at=1.0,
            action_sha256=FAKE_DIGEST,
            preview_sha256=FAKE_DIGEST,
        )


def test_request_rejects_non_finite_deadline_and_bad_hint() -> None:
    host = _host()
    with pytest.raises(ValidationError):
        _request(host, deadline=float("inf"))
    with pytest.raises(ValidationError):
        _request(host, model_target_hint="line\nbreak")
    with pytest.raises(ValidationError):
        _request(host, model_coordinates=(-1, 0))


def test_diagnostics_are_redacted() -> None:
    host = _host()
    evidence = _record(host)
    request = _request(
        host,
        model_target_hint="Mail compose window",
        model_coordinates=(12, 34),
    )
    decision = InteractionAdmission(host).require(request)
    payload = json.dumps(decision.as_diagnostics())

    assert decision.as_diagnostics()["contract_version"] == (INTERACTION_ADMISSION_CONTRACT_VERSION)
    assert str(evidence.evidence_id) not in payload
    assert str(OWNER) not in payload
    assert str(CONTEXT) not in payload
    assert str(TARGET) not in payload
    assert STATE_A not in payload
    assert EVIDENCE_DIGEST not in payload
    assert "Mail compose window" not in payload
    assert "12" not in payload


def test_decision_model_rejects_impossible_outcomes() -> None:
    with pytest.raises(ValidationError):
        InteractionAdmissionDecision(
            effect=PolicyEffect.DENY,
            reason=InteractionDenialReason.APPROVAL_REQUIRED,
            surface=InteractionSurface.BROWSER,
            operation=InteractionOperation.SUBMIT_FORM,
            required_controls=REQUIRED_CONTROLS_BY_SURFACE[InteractionSurface.BROWSER],
            configuration_generation=1,
            authority_epoch=0,
            activation_revision=0,
        )
    with pytest.raises(ValidationError):
        InteractionAdmissionDecision(
            effect=PolicyEffect.ALLOW,
            surface=InteractionSurface.BROWSER,
            operation=InteractionOperation.SUBMIT_FORM,
            required_controls=REQUIRED_CONTROLS_BY_SURFACE[InteractionSurface.BROWSER],
            configuration_generation=1,
            authority_epoch=0,
            activation_revision=0,
            dispatch_permitted=True,
        )


def test_changed_action_digest_invalidates_preview() -> None:
    host = _host()
    _record(host)
    preview, approval = _prepared(host)
    request = _request(
        host,
        operation=InteractionOperation.SUBMIT_FORM,
        preview=preview,
        approval=approval,
        action_sha256="a" * 64 if FAKE_DIGEST != "a" * 64 else "b" * 64,
    )
    assert (
        InteractionAdmission(host).decide(request).reason
        is InteractionDenialReason.PREVIEW_MISMATCH
    )
