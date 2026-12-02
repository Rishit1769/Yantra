"""Fail-closed admission for optional browser and desktop interaction (§9.4–9.7, §8.5).

This module is an **admission contract**, not a driver. It never launches a
browser, spawns Playwright, moves a pointer, captures a screen, opens a socket
or reads a live profile. It decides whether evidence reported by a trusted
operator/controller is sufficient to admit one interaction request, and it
revalidates the exact target and state immediately before the caller acts.

Trust model
-----------
:class:`TrustedInteractionHost` is constructed by trusted bootstrap code and is
the only writer of controller evidence, previews and approvals. A controller
record states what the trusted component actually observed: owner, isolated
browser context (or desktop application/window), a bounded state fingerprint,
the controls and OS permissions it can enforce, and the configuration and
authority epochs in force. Records are data; a caller that fabricates one is
outside the trust boundary. Model arguments can only *propose* a target: they
never supply grants, coordinates, permissions or identities.

Browser and desktop capability are deliberately distinct
--------------------------------------------------------
``InteractionBackend.ISOLATED_BROWSER_CONTEXT`` and
``InteractionBackend.CONTROLLED_DESKTOP_TARGET`` belong to separate surfaces
with disjoint mandatory controls. Headless browser capability is not desktop
computer control (§9.5), and a record for one surface cannot claim the other's
controls. A request for an operation that the surface does not support denies.

Admission policy
----------------
Only supported **observation** operations proceed, and only under the exact
scope of the active evidence. Consequential operations can at most be prepared:
they require a host-minted preview bound to the canonical target, state,
operation, configuration generation and authority epoch, plus an exact host
recorded approval. Model-supplied target strings and coordinates are recorded
but never consulted. No consequential action is dispatchable by this contract;
single-use dispatch remains P05 work.

Denial order is fixed and documented in :meth:`InteractionAdmission.decide`.
Prohibited mail-delivery operations are rejected first, before any evidence,
preview or approval field is examined, so no approval can lift that denial
(§1.6, §8.5). Browser evidence without verified egress control over
subresources, or desktop evidence without the required OS permissions, is
refused rather than simulated.

Diagnostics are redacted: :meth:`InteractionAdmissionDecision.as_diagnostics`
exposes stable enums, control names, generations, epochs and identity-match
booleans. Evidence identifiers, owner/context/target identifiers, digests,
model hints and coordinates never appear.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable
from enum import StrEnum
from typing import Final, Self
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from yantra.core.errors import YantraError
from yantra.core.serialization import canonical_json_digest
from yantra.tools.policy import PolicyEffect, Sha256Digest

#: Version of this admission contract; bump when the decision shape or the
#: mandatory control sets change.
INTERACTION_ADMISSION_CONTRACT_VERSION: Final = 1

#: Conservative lifetime of one controller record when no explicit TTL is
#: supplied. Evidence must be refreshed rather than assumed.
DEFAULT_EVIDENCE_TTL_SECONDS: Final = 120.0

#: Conservative lifetime of a preview and of an approval decision.
DEFAULT_PREVIEW_TTL_SECONDS: Final = 60.0
DEFAULT_APPROVAL_TTL_SECONDS: Final = 60.0

#: Model-reported target hints are bounded so they cannot carry a payload.
MAX_MODEL_TARGET_HINT_LENGTH: Final = 512


class InteractionSurface(StrEnum):
    """Interaction family. Browser and desktop capability never merge."""

    BROWSER = "browser"
    DESKTOP = "desktop"


class InteractionBackend(StrEnum):
    """Supported controller backends. A generic ``browser``/``desktop`` value is absent."""

    ISOLATED_BROWSER_CONTEXT = "isolated_browser_context"
    CONTROLLED_DESKTOP_TARGET = "controlled_desktop_target"


class InteractionOperation(StrEnum):
    """Closed operation taxonomy for controlled interaction.

    Observation members may proceed under exact scope. Consequential members
    require a preview and approval and are never dispatched here. Prohibited
    members exist only so a denial can be represented and recorded.
    """

    # Observation
    OBSERVE_PAGE = "observe_page"
    OBSERVE_WINDOW = "observe_window"
    CAPTURE_SCREENSHOT = "capture_screenshot"

    # Consequential
    NAVIGATE = "navigate"
    FILL_FORM = "fill_form"
    SUBMIT_FORM = "submit_form"
    CLICK = "click"
    UPLOAD_FILE = "upload_file"
    DOWNLOAD_FILE = "download_file"
    SEND_MESSAGE = "send_message"
    INVOKE_APP_ACTION = "invoke_app_action"

    # Prohibited mail delivery (§1.6, §8.5)
    MAIL_DELIVERY = "mail_delivery"
    SCHEDULED_MAIL_DELIVERY = "scheduled_mail_delivery"
    SMTP_SUBMIT = "smtp_submit"
    ALTERNATE_MAIL_DELIVERY = "alternate_mail_delivery"


class InteractionControl(StrEnum):
    """Controls and OS permissions a controller must prove before admission."""

    # Browser-only
    ISOLATED_BROWSER_PROFILE = "isolated_browser_profile"
    EGRESS_ENFORCEMENT_ALL_SUBRESOURCES = "egress_enforcement_all_subresources"
    DOWNLOAD_QUARANTINE = "download_quarantine"
    CREDENTIAL_EXCLUSION = "credential_exclusion"

    # Desktop-only
    OS_ACCESSIBILITY_PERMISSION = "os_accessibility_permission"
    OS_SCREEN_CAPTURE_PERMISSION = "os_screen_capture_permission"
    TARGET_WINDOW_VERIFIED = "target_window_verified"
    PROTECTED_CONTENT_EXCLUDED = "protected_content_excluded"


class EvidenceStatus(StrEnum):
    """Lifecycle of one controller record. Only ``VERIFIED`` can be admitted."""

    CANDIDATE = "candidate"
    VERIFIED = "verified"
    REVOKED = "revoked"


OBSERVATION_OPERATIONS: Final[frozenset[InteractionOperation]] = frozenset(
    {
        InteractionOperation.OBSERVE_PAGE,
        InteractionOperation.OBSERVE_WINDOW,
        InteractionOperation.CAPTURE_SCREENSHOT,
    }
)

CONSEQUENTIAL_OPERATIONS: Final[frozenset[InteractionOperation]] = frozenset(
    {
        InteractionOperation.NAVIGATE,
        InteractionOperation.FILL_FORM,
        InteractionOperation.SUBMIT_FORM,
        InteractionOperation.CLICK,
        InteractionOperation.UPLOAD_FILE,
        InteractionOperation.DOWNLOAD_FILE,
        InteractionOperation.SEND_MESSAGE,
        InteractionOperation.INVOKE_APP_ACTION,
    }
)

PROHIBITED_OPERATIONS: Final[frozenset[InteractionOperation]] = frozenset(
    {
        InteractionOperation.MAIL_DELIVERY,
        InteractionOperation.SCHEDULED_MAIL_DELIVERY,
        InteractionOperation.SMTP_SUBMIT,
        InteractionOperation.ALTERNATE_MAIL_DELIVERY,
    }
)

if (OBSERVATION_OPERATIONS | CONSEQUENTIAL_OPERATIONS | PROHIBITED_OPERATIONS) != frozenset(
    InteractionOperation
):
    raise RuntimeError("interaction operation classification is incomplete")
if OBSERVATION_OPERATIONS & CONSEQUENTIAL_OPERATIONS:
    raise RuntimeError("interaction operation classes must be disjoint")
if (OBSERVATION_OPERATIONS | CONSEQUENTIAL_OPERATIONS) & PROHIBITED_OPERATIONS:
    raise RuntimeError("prohibited interaction operations must be disjoint")

CONTROL_ORDER: Final[tuple[InteractionControl, ...]] = tuple(InteractionControl)

_BACKEND_SURFACE: Final[dict[InteractionBackend, InteractionSurface]] = {
    InteractionBackend.ISOLATED_BROWSER_CONTEXT: InteractionSurface.BROWSER,
    InteractionBackend.CONTROLLED_DESKTOP_TARGET: InteractionSurface.DESKTOP,
}

REQUIRED_CONTROLS_BY_SURFACE: Final[dict[InteractionSurface, tuple[InteractionControl, ...]]] = {
    InteractionSurface.BROWSER: (
        InteractionControl.ISOLATED_BROWSER_PROFILE,
        InteractionControl.EGRESS_ENFORCEMENT_ALL_SUBRESOURCES,
        InteractionControl.DOWNLOAD_QUARANTINE,
        InteractionControl.CREDENTIAL_EXCLUSION,
    ),
    InteractionSurface.DESKTOP: (
        InteractionControl.OS_ACCESSIBILITY_PERMISSION,
        InteractionControl.OS_SCREEN_CAPTURE_PERMISSION,
        InteractionControl.TARGET_WINDOW_VERIFIED,
        InteractionControl.PROTECTED_CONTENT_EXCLUDED,
    ),
}

OPERATIONS_BY_SURFACE: Final[dict[InteractionSurface, frozenset[InteractionOperation]]] = {
    InteractionSurface.BROWSER: (
        frozenset(
            {
                InteractionOperation.OBSERVE_PAGE,
                InteractionOperation.CAPTURE_SCREENSHOT,
                InteractionOperation.NAVIGATE,
                InteractionOperation.FILL_FORM,
                InteractionOperation.SUBMIT_FORM,
                InteractionOperation.CLICK,
                InteractionOperation.UPLOAD_FILE,
                InteractionOperation.DOWNLOAD_FILE,
                InteractionOperation.SEND_MESSAGE,
            }
        )
        | PROHIBITED_OPERATIONS
    ),
    InteractionSurface.DESKTOP: (
        frozenset(
            {
                InteractionOperation.OBSERVE_WINDOW,
                InteractionOperation.CAPTURE_SCREENSHOT,
                InteractionOperation.CLICK,
                InteractionOperation.INVOKE_APP_ACTION,
            }
        )
        | PROHIBITED_OPERATIONS
    ),
}


class InteractionDenialReason(StrEnum):
    """Stable, redacted denial categories."""

    NO_SUPPORTED_BACKEND = "no_supported_backend"
    UNSUPPORTED_SURFACE_OPERATION = "unsupported_surface_operation"
    CANDIDATE_EVIDENCE = "candidate_evidence"
    EVIDENCE_REVOKED = "evidence_revoked"
    STALE_GENERATION = "stale_generation"
    STALE_AUTHORITY_EPOCH = "stale_authority_epoch"
    EXPIRED_EVIDENCE = "expired_evidence"
    OWNER_MISMATCH = "owner_mismatch"
    CONTEXT_MISMATCH = "context_mismatch"
    TARGET_MISMATCH = "target_mismatch"
    STALE_TARGET_STATE = "stale_target_state"
    MISSING_CONTROL = "missing_control"
    PREVIEW_REQUIRED = "preview_required"
    PREVIEW_MISMATCH = "preview_mismatch"
    PREVIEW_EXPIRED = "preview_expired"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_MISMATCH = "approval_mismatch"
    APPROVAL_EXPIRED = "approval_expired"
    DURABILITY_UNAVAILABLE = "durability_unavailable"
    DENIED_MAIL_DELIVERY = "denied_mail_delivery"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    EVIDENCE_REPLACED = "evidence_replaced"


class InteractionEvidenceError(YantraError):
    """The trusted host was asked to use or mint evidence it does not own."""

    code = "interaction_evidence_error"


class InteractionNotAdmittedError(YantraError):
    """Interaction was refused; the decision explains the failing condition."""

    code = "interaction_not_admitted"

    def __init__(self, decision: InteractionAdmissionDecision) -> None:
        self.decision = decision
        reason = decision.reason.value if decision.reason is not None else "unknown"
        super().__init__(f"controlled interaction denied: {reason}")


def _require_finite_positive(value: float, field: str) -> float:
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{field} must be a positive finite duration")
    return value


def _has_control_characters(value: str) -> bool:
    return any(ord(character) < 32 or ord(character) == 127 for character in value)


class InteractionTarget(BaseModel):
    """Canonical target identity reported by the trusted controller.

    Identity is structural: surface, isolated context, concrete target and a
    bounded state fingerprint. There is no path, label or free-form selector
    that a model could supply to address a different target.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    surface: InteractionSurface
    context_id: UUID
    target_id: UUID
    state_sha256: Sha256Digest
    application_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$",
    )

    @model_validator(mode="after")
    def surface_shape_is_exact(self) -> Self:
        if self.surface is InteractionSurface.BROWSER:
            if self.application_id is not None:
                raise ValueError("browser targets must not carry an application identifier")
        elif self.application_id is None:
            raise ValueError("desktop targets require an application identifier")
        return self


class InteractionEvidence(BaseModel):
    """Immutable record of one trusted controller observation.

    Instances are minted by :class:`TrustedInteractionHost`; constructing one
    directly is meaningful only to tests of this data contract and confers no
    authority, because admission reads the host's active record.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_id: UUID
    surface: InteractionSurface
    backend: InteractionBackend
    owner_id: UUID
    target: InteractionTarget
    controls: frozenset[InteractionControl]
    status: EvidenceStatus
    configuration_generation: int = Field(ge=1)
    authority_epoch: int = Field(ge=0)
    evidence_sha256: Sha256Digest
    verified_at: float
    expires_at: float

    @model_validator(mode="after")
    def evidence_is_surface_exact(self) -> Self:
        if _BACKEND_SURFACE[self.backend] is not self.surface:
            raise ValueError("backend does not belong to the evidence surface")
        if self.target.surface is not self.surface:
            raise ValueError("target surface does not match the evidence surface")
        allowed = frozenset(REQUIRED_CONTROLS_BY_SURFACE[self.surface])
        if not self.controls <= allowed:
            raise ValueError("evidence claims a control from another surface")
        if not (math.isfinite(self.verified_at) and math.isfinite(self.expires_at)):
            raise ValueError("evidence timestamps must be finite")
        if self.expires_at <= self.verified_at:
            raise ValueError("evidence expiry must be after verification")
        return self


def _target_payload(target: InteractionTarget) -> dict[str, JsonValue]:
    return {
        "application_id": target.application_id,
        "context_id": str(target.context_id),
        "state_sha256": target.state_sha256,
        "surface": target.surface.value,
        "target_id": str(target.target_id),
    }


class InteractionPreview(BaseModel):
    """Host-minted preview binding a consequential action to exact target state.

    The preview is a record, not an executable capability. It binds owner,
    surface, operation, canonical target and state fingerprint, configuration
    generation, authority epoch and expiry. Any change to those fields must
    invalidate it (§9.6, §9.7).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    preview_id: UUID
    owner_id: UUID
    surface: InteractionSurface
    operation: InteractionOperation
    target: InteractionTarget
    action_sha256: Sha256Digest
    configuration_generation: int = Field(ge=1)
    authority_epoch: int = Field(ge=0)
    issued_at: float
    expires_at: float
    preview_sha256: Sha256Digest

    @model_validator(mode="after")
    def preview_is_consequential_and_ordered(self) -> Self:
        if self.operation not in CONSEQUENTIAL_OPERATIONS:
            raise ValueError("previews exist only for consequential operations")
        if self.target.surface is not self.surface:
            raise ValueError("preview target surface does not match the preview")
        if not (math.isfinite(self.issued_at) and math.isfinite(self.expires_at)):
            raise ValueError("preview timestamps must be finite")
        if self.expires_at <= self.issued_at:
            raise ValueError("preview expiry must follow its issue time")
        return self


class InteractionApproval(BaseModel):
    """Exact trusted approval of one preview; never a substitute for local scope."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: UUID
    preview_id: UUID
    owner_id: UUID
    surface: InteractionSurface
    operation: InteractionOperation
    target: InteractionTarget
    configuration_generation: int = Field(ge=1)
    authority_epoch: int = Field(ge=0)
    approver_id: UUID
    decided_at: float
    expires_at: float
    approval_sha256: Sha256Digest

    @model_validator(mode="after")
    def approval_is_consequential_and_ordered(self) -> Self:
        if self.operation not in CONSEQUENTIAL_OPERATIONS:
            raise ValueError("approvals exist only for consequential operations")
        if self.target.surface is not self.surface:
            raise ValueError("approval target surface does not match the approval")
        if not (math.isfinite(self.decided_at) and math.isfinite(self.expires_at)):
            raise ValueError("approval timestamps must be finite")
        if self.expires_at <= self.decided_at:
            raise ValueError("approval expiry must follow its decision time")
        return self


class InteractionRequest(BaseModel):
    """One interaction admission attempt.

    ``model_target_hint`` and ``model_coordinates`` are recorded only so callers
    can carry model output through the boundary; admission never reads them.
    ``deadline`` is an absolute instant on the trusted host's monotonic clock.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_id: UUID
    surface: InteractionSurface
    operation: InteractionOperation
    target: InteractionTarget
    configuration_generation: int = Field(ge=1)
    authority_epoch: int = Field(ge=0)
    deadline: float | None = Field(default=None, allow_inf_nan=False)
    action_sha256: Sha256Digest | None = None
    preview: InteractionPreview | None = None
    approval: InteractionApproval | None = None
    model_target_hint: str | None = Field(default=None, max_length=MAX_MODEL_TARGET_HINT_LENGTH)
    model_coordinates: tuple[int, int] | None = None

    @field_validator("deadline")
    @classmethod
    def _deadline_is_nonnegative(cls, value: float | None) -> float | None:
        if value is not None and (not math.isfinite(value) or value < 0):
            raise ValueError("deadline must be a finite nonnegative monotonic instant")
        return value

    @field_validator("model_target_hint")
    @classmethod
    def _hint_is_bounded_text(cls, value: str | None) -> str | None:
        if value is not None and (_has_control_characters(value) or value != value.strip()):
            raise ValueError("model target hint must be plain bounded text")
        return value

    @model_validator(mode="after")
    def shape_matches_surface(self) -> Self:
        if self.target.surface is not self.surface:
            raise ValueError("request target surface does not match the request")
        if self.model_coordinates is not None:
            x, y = self.model_coordinates
            if not (0 <= x <= 100_000 and 0 <= y <= 100_000):
                raise ValueError("model coordinates are out of bounds")
        return self


def interaction_preview_digest(
    *,
    owner_id: UUID,
    surface: InteractionSurface,
    operation: InteractionOperation,
    target: InteractionTarget,
    action_sha256: Sha256Digest,
    configuration_generation: int,
    authority_epoch: int,
    issued_at: float,
    expires_at: float,
) -> Sha256Digest:
    """Return the canonical digest binding a preview to its exact target and state."""
    payload: dict[str, JsonValue] = {
        "action_sha256": action_sha256,
        "authority_epoch": authority_epoch,
        "configuration_generation": configuration_generation,
        "expires_at": expires_at,
        "issued_at": issued_at,
        "operation": operation.value,
        "owner_id": str(owner_id),
        "surface": surface.value,
        "target": _target_payload(target),
    }
    return canonical_json_digest(payload, schema_version="interaction.preview/1")


def interaction_approval_digest(
    *,
    approval_id: UUID,
    preview_id: UUID,
    owner_id: UUID,
    surface: InteractionSurface,
    operation: InteractionOperation,
    target: InteractionTarget,
    configuration_generation: int,
    authority_epoch: int,
    approver_id: UUID,
    decided_at: float,
    expires_at: float,
) -> Sha256Digest:
    """Return the canonical digest binding an approval to one preview."""
    payload: dict[str, JsonValue] = {
        "approval_id": str(approval_id),
        "approver_id": str(approver_id),
        "authority_epoch": authority_epoch,
        "configuration_generation": configuration_generation,
        "decided_at": decided_at,
        "expires_at": expires_at,
        "operation": operation.value,
        "owner_id": str(owner_id),
        "preview_id": str(preview_id),
        "surface": surface.value,
        "target": _target_payload(target),
    }
    return canonical_json_digest(payload, schema_version="interaction.approval/1")


class InteractionAdmissionDecision(BaseModel):
    """Immutable outcome of one admission evaluation.

    ``dispatch_permitted`` is true only for an admitted observation. A
    consequential action is never dispatched by this contract version, even
    when preview, approval and durability evidence are all present.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    effect: PolicyEffect
    reason: InteractionDenialReason | None = None
    surface: InteractionSurface
    operation: InteractionOperation
    backend: InteractionBackend | None = None
    required_controls: tuple[InteractionControl, ...]
    missing_controls: tuple[InteractionControl, ...] = ()
    configuration_generation: int
    evidence_generation: int | None = None
    authority_epoch: int
    evidence_epoch: int | None = None
    evidence_id: UUID | None = None
    activation_revision: int = Field(ge=0)
    owner_match: bool = False
    context_match: bool = False
    target_match: bool = False
    state_match: bool = False
    evidence_present: bool = False
    preview_present: bool = False
    approval_present: bool = False
    dispatch_permitted: bool = False

    @model_validator(mode="after")
    def outcome_is_consistent(self) -> Self:
        if (self.effect is PolicyEffect.ALLOW) != (self.reason is None):
            raise ValueError("reason must be absent exactly when the effect is allow")
        if (
            self.effect is PolicyEffect.APPROVAL_REQUIRED
            and self.reason is not InteractionDenialReason.APPROVAL_REQUIRED
        ):
            raise ValueError("approval-required decisions must use the approval reason")
        if self.effect is PolicyEffect.DENY and self.reason in {
            None,
            InteractionDenialReason.APPROVAL_REQUIRED,
        }:
            raise ValueError("deny decisions require a denial reason")
        if self.effect is PolicyEffect.APPROVAL_REQUIRED and (
            self.operation not in CONSEQUENTIAL_OPERATIONS
        ):
            raise ValueError("only consequential operations can await approval")
        if self.effect is PolicyEffect.ALLOW and self.operation in PROHIBITED_OPERATIONS:
            raise ValueError("prohibited operations can never be allowed")
        if self.dispatch_permitted:
            if self.effect is not PolicyEffect.ALLOW:
                raise ValueError("dispatch requires an allow decision")
            if self.operation not in OBSERVATION_OPERATIONS:
                raise ValueError("this contract never dispatches a consequential action")
        return self

    def as_diagnostics(self) -> dict[str, object]:
        """Return a JSON-safe, redacted operator view."""

        return {
            "contract_version": INTERACTION_ADMISSION_CONTRACT_VERSION,
            "effect": self.effect.value,
            "reason": None if self.reason is None else self.reason.value,
            "surface": self.surface.value,
            "operation": self.operation.value,
            "backend": None if self.backend is None else self.backend.value,
            "required_controls": [control.value for control in self.required_controls],
            "missing_controls": [control.value for control in self.missing_controls],
            "configuration_generation": self.configuration_generation,
            "evidence_generation": self.evidence_generation,
            "authority_epoch": self.authority_epoch,
            "evidence_epoch": self.evidence_epoch,
            "owner_match": self.owner_match,
            "context_match": self.context_match,
            "target_match": self.target_match,
            "state_match": self.state_match,
            "evidence_present": self.evidence_present,
            "preview_present": self.preview_present,
            "approval_present": self.approval_present,
            "dispatch_permitted": self.dispatch_permitted,
        }


class TrustedInteractionHost:
    """Trusted component that owns controller evidence, previews and approvals.

    Constructed by trusted bootstrap code. It records what a controller probe
    actually observed, tracks one active record per surface, and rotates the
    configuration generation or authority epoch when either changes. It
    performs no probing, launches nothing and makes no platform claim.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        durable_effect_journal: bool = False,
    ) -> None:
        self._clock = clock
        self._generation = 1
        self._authority_epoch = 0
        self._activation_revision = 0
        self._evidence: dict[UUID, InteractionEvidence] = {}
        self._active: dict[InteractionSurface, UUID] = {}
        self._previews: dict[UUID, InteractionPreview] = {}
        self._approvals: dict[UUID, InteractionApproval] = {}
        #: Trusted bootstrap claim that the P05 effect journal is available.
        #: It never makes a consequential action dispatchable in this contract.
        self.durable_effect_journal = bool(durable_effect_journal)

    # -- read-only state ----------------------------------------------------

    @property
    def configuration_generation(self) -> int:
        return self._generation

    @property
    def authority_epoch(self) -> int:
        return self._authority_epoch

    @property
    def activation_revision(self) -> int:
        return self._activation_revision

    def now(self) -> float:
        """Current instant on this host's injected monotonic clock."""
        return self._clock()

    def active_evidence(self, surface: InteractionSurface) -> InteractionEvidence | None:
        """The currently activated controller record for one surface, if any."""
        evidence_id = self._active.get(surface)
        if evidence_id is None:
            return None
        return self._evidence.get(evidence_id)

    def preview(self, preview_id: UUID) -> InteractionPreview | None:
        return self._previews.get(preview_id)

    def approval(self, approval_id: UUID) -> InteractionApproval | None:
        return self._approvals.get(approval_id)

    # -- evidence lifecycle -------------------------------------------------

    def record_evidence(
        self,
        *,
        surface: InteractionSurface,
        backend: InteractionBackend,
        owner_id: UUID,
        target: InteractionTarget,
        controls: Iterable[InteractionControl],
        evidence_sha256: str,
        status: EvidenceStatus = EvidenceStatus.VERIFIED,
        ttl_seconds: float = DEFAULT_EVIDENCE_TTL_SECONDS,
    ) -> InteractionEvidence:
        """Record one controller observation under the current epochs.

        The record is not activated by this call; ``activate`` is a separate
        trusted decision so a candidate or failed probe cannot be admitted by
        accident.
        """
        _require_finite_positive(ttl_seconds, "evidence ttl")
        verified_at = self.now()
        evidence = InteractionEvidence(
            evidence_id=uuid4(),
            surface=surface,
            backend=backend,
            owner_id=owner_id,
            target=target,
            controls=frozenset(controls),
            status=status,
            configuration_generation=self._generation,
            authority_epoch=self._authority_epoch,
            evidence_sha256=evidence_sha256,
            verified_at=verified_at,
            expires_at=verified_at + ttl_seconds,
        )
        self._evidence[evidence.evidence_id] = evidence
        return evidence

    def activate(self, evidence_id: UUID) -> None:
        """Make one recorded evidence the active controller for its surface."""
        evidence = self._evidence.get(evidence_id)
        if evidence is None:
            raise InteractionEvidenceError("evidence is not recorded by this host")
        if self._active.get(evidence.surface) != evidence_id:
            self._active[evidence.surface] = evidence_id
            self._activation_revision += 1

    def deactivate(self, surface: InteractionSurface) -> None:
        """Withdraw the active controller for one surface; later admission fails closed."""
        if self._active.pop(surface, None) is not None:
            self._activation_revision += 1

    def revoke(self, evidence_id: UUID) -> InteractionEvidence:
        """Mark recorded evidence revoked; it can never be admitted again."""
        evidence = self._evidence.get(evidence_id)
        if evidence is None:
            raise InteractionEvidenceError("evidence is not recorded by this host")
        revoked = evidence.model_copy(update={"status": EvidenceStatus.REVOKED})
        self._evidence[evidence_id] = revoked
        return revoked

    def rotate_configuration(self) -> int:
        """Advance the configuration generation; existing evidence becomes stale."""
        self._generation += 1
        return self._generation

    def rotate_authority(self) -> int:
        """Advance the authority epoch; existing evidence, previews and approvals go stale."""
        self._authority_epoch += 1
        return self._authority_epoch

    # -- consequential preparation -----------------------------------------

    def mint_preview(
        self,
        *,
        owner_id: UUID,
        surface: InteractionSurface,
        operation: InteractionOperation,
        target: InteractionTarget,
        action_sha256: Sha256Digest,
        ttl_seconds: float = DEFAULT_PREVIEW_TTL_SECONDS,
    ) -> InteractionPreview:
        """Mint a preview for one consequential action under exact active evidence."""
        if operation not in CONSEQUENTIAL_OPERATIONS:
            raise InteractionEvidenceError("previews exist only for consequential operations")
        _require_finite_positive(ttl_seconds, "preview ttl")
        self._require_exact_evidence(owner_id=owner_id, surface=surface, target=target)
        issued_at = self.now()
        preview = InteractionPreview(
            preview_id=uuid4(),
            owner_id=owner_id,
            surface=surface,
            operation=operation,
            target=target,
            action_sha256=action_sha256,
            configuration_generation=self._generation,
            authority_epoch=self._authority_epoch,
            issued_at=issued_at,
            expires_at=issued_at + ttl_seconds,
            preview_sha256=interaction_preview_digest(
                owner_id=owner_id,
                surface=surface,
                operation=operation,
                target=target,
                action_sha256=action_sha256,
                configuration_generation=self._generation,
                authority_epoch=self._authority_epoch,
                issued_at=issued_at,
                expires_at=issued_at + ttl_seconds,
            ),
        )
        self._previews[preview.preview_id] = preview
        return preview

    def record_approval(
        self,
        preview: InteractionPreview,
        *,
        approver_id: UUID,
        ttl_seconds: float = DEFAULT_APPROVAL_TTL_SECONDS,
    ) -> InteractionApproval:
        """Record an exact trusted approval for a preview minted by this host."""
        _require_finite_positive(ttl_seconds, "approval ttl")
        stored = self._previews.get(preview.preview_id)
        if stored is None or stored != preview:
            raise InteractionEvidenceError("preview was not minted by this host")
        if approver_id != preview.owner_id:
            raise InteractionEvidenceError("approver is not the authorized owner")
        if self.now() >= preview.expires_at:
            raise InteractionEvidenceError("preview has expired")
        decided_at = self.now()
        approval_id = uuid4()
        expires_at = decided_at + ttl_seconds
        approval = InteractionApproval(
            approval_id=approval_id,
            preview_id=preview.preview_id,
            owner_id=preview.owner_id,
            surface=preview.surface,
            operation=preview.operation,
            target=preview.target,
            configuration_generation=preview.configuration_generation,
            authority_epoch=preview.authority_epoch,
            approver_id=approver_id,
            decided_at=decided_at,
            expires_at=expires_at,
            approval_sha256=interaction_approval_digest(
                approval_id=approval_id,
                preview_id=preview.preview_id,
                owner_id=preview.owner_id,
                surface=preview.surface,
                operation=preview.operation,
                target=preview.target,
                configuration_generation=preview.configuration_generation,
                authority_epoch=preview.authority_epoch,
                approver_id=approver_id,
                decided_at=decided_at,
                expires_at=expires_at,
            ),
        )
        self._approvals[approval_id] = approval
        return approval

    def _require_exact_evidence(
        self,
        *,
        owner_id: UUID,
        surface: InteractionSurface,
        target: InteractionTarget,
    ) -> InteractionEvidence:
        evidence = self.active_evidence(surface)
        if evidence is None:
            raise InteractionEvidenceError("no active evidence for this surface")
        if evidence.status is not EvidenceStatus.VERIFIED:
            raise InteractionEvidenceError("active evidence is not verified")
        if evidence.owner_id != owner_id:
            raise InteractionEvidenceError("owner does not match the active evidence")
        if evidence.target != target:
            raise InteractionEvidenceError("target does not match the active evidence")
        if evidence.configuration_generation != self._generation:
            raise InteractionEvidenceError("evidence predates the current configuration")
        if evidence.authority_epoch != self._authority_epoch:
            raise InteractionEvidenceError("evidence predates the current authority epoch")
        if self.now() >= evidence.expires_at:
            raise InteractionEvidenceError("active evidence has expired")
        return evidence


class InteractionAdmission:
    """Fail-closed evaluator over a trusted host's active evidence."""

    def __init__(self, host: TrustedInteractionHost) -> None:
        self._host = host

    def decide(self, request: InteractionRequest) -> InteractionAdmissionDecision:
        """Evaluate one request without launching anything.

        Denial order:

        1. prohibited mail-delivery operation -> ``denied_mail_delivery``;
        2. operation not supported by the surface -> ``unsupported_surface_operation``;
        3. caller deadline passed -> ``deadline_exceeded``;
        4. no active evidence for the surface -> ``no_supported_backend``;
        5. candidate / revoked evidence;
        6. stale configuration generation;
        7. stale authority epoch;
        8. expired evidence;
        9. owner, context, target or state mismatch;
        10. any mandatory control missing;
        11. consequential: preview required, exact, live; then approval required,
            exact, live; then durability;
        12. observation: allow with dispatch permitted.
        """
        host = self._host
        now = host.now()
        required = REQUIRED_CONTROLS_BY_SURFACE[request.surface]

        if request.operation in PROHIBITED_OPERATIONS:
            return self._decision(
                request,
                None,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.DENIED_MAIL_DELIVERY,
            )
        if request.operation not in OPERATIONS_BY_SURFACE[request.surface]:
            return self._decision(
                request,
                None,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.UNSUPPORTED_SURFACE_OPERATION,
            )
        if request.deadline is not None and request.deadline <= now:
            return self._decision(
                request,
                None,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.DEADLINE_EXCEEDED,
            )

        evidence = host.active_evidence(request.surface)
        if evidence is None:
            return self._decision(
                request,
                None,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.NO_SUPPORTED_BACKEND,
            )
        if evidence.status is EvidenceStatus.CANDIDATE:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.CANDIDATE_EVIDENCE,
            )
        if evidence.status is EvidenceStatus.REVOKED:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.EVIDENCE_REVOKED,
            )
        if (
            request.configuration_generation != host.configuration_generation
            or evidence.configuration_generation != host.configuration_generation
        ):
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.STALE_GENERATION,
            )
        if (
            request.authority_epoch != host.authority_epoch
            or evidence.authority_epoch != host.authority_epoch
        ):
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.STALE_AUTHORITY_EPOCH,
            )
        if now >= evidence.expires_at:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.EXPIRED_EVIDENCE,
            )
        if request.owner_id != evidence.owner_id:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.OWNER_MISMATCH,
            )
        if request.target.context_id != evidence.target.context_id:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.CONTEXT_MISMATCH,
            )
        if request.target.target_id != evidence.target.target_id:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.TARGET_MISMATCH,
            )
        if request.target.state_sha256 != evidence.target.state_sha256:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.STALE_TARGET_STATE,
            )

        missing = tuple(control for control in required if control not in evidence.controls)
        if missing:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.MISSING_CONTROL,
                missing=missing,
            )

        if request.operation not in CONSEQUENTIAL_OPERATIONS:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.ALLOW,
                reason=None,
                dispatch_permitted=True,
            )

        preview = request.preview
        if preview is None:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.PREVIEW_REQUIRED,
            )
        stored_preview = host.preview(preview.preview_id)
        if stored_preview is None or stored_preview != preview:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.PREVIEW_MISMATCH,
            )
        if preview.authority_epoch != host.authority_epoch:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.STALE_AUTHORITY_EPOCH,
            )
        if (
            preview.owner_id != request.owner_id
            or preview.surface is not request.surface
            or preview.operation is not request.operation
            or preview.target != request.target
            or preview.action_sha256 != request.action_sha256
            or preview.configuration_generation != host.configuration_generation
        ):
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.PREVIEW_MISMATCH,
            )
        if now >= preview.expires_at:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.PREVIEW_EXPIRED,
            )

        approval = request.approval
        if approval is None:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.APPROVAL_REQUIRED,
                reason=InteractionDenialReason.APPROVAL_REQUIRED,
            )
        stored_approval = host.approval(approval.approval_id)
        if stored_approval is None or stored_approval != approval:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.APPROVAL_MISMATCH,
            )
        if approval.authority_epoch != host.authority_epoch:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.STALE_AUTHORITY_EPOCH,
            )
        if (
            approval.preview_id != preview.preview_id
            or approval.owner_id != request.owner_id
            or approval.surface is not request.surface
            or approval.operation is not request.operation
            or approval.target != request.target
            or approval.configuration_generation != host.configuration_generation
        ):
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.APPROVAL_MISMATCH,
            )
        if now >= approval.expires_at:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.APPROVAL_EXPIRED,
            )

        if not host.durable_effect_journal:
            return self._decision(
                request,
                evidence,
                required,
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.DURABILITY_UNAVAILABLE,
            )
        # Even with journal, preview and approval, this contract issues no
        # consequential dispatch; P05 supplies the single-use claim.
        return self._decision(
            request,
            evidence,
            required,
            effect=PolicyEffect.ALLOW,
            reason=None,
            dispatch_permitted=False,
        )

    def revalidate(
        self,
        decision: InteractionAdmissionDecision,
        request: InteractionRequest,
    ) -> InteractionAdmissionDecision:
        """Re-check an admitted decision immediately before the caller acts."""
        if decision.effect is not PolicyEffect.ALLOW:
            return decision
        current = self.decide(request)
        if current.effect is not PolicyEffect.ALLOW:
            return current
        if (
            current.evidence_id != decision.evidence_id
            or current.activation_revision != decision.activation_revision
        ):
            return self._decision(
                request,
                self._host.active_evidence(request.surface),
                REQUIRED_CONTROLS_BY_SURFACE[request.surface],
                effect=PolicyEffect.DENY,
                reason=InteractionDenialReason.EVIDENCE_REPLACED,
            )
        return current

    def require(self, request: InteractionRequest) -> InteractionAdmissionDecision:
        """Return a dispatchable observation or raise a typed, redacted error."""
        decision = self.decide(request)
        if decision.effect is not PolicyEffect.ALLOW or not decision.dispatch_permitted:
            raise InteractionNotAdmittedError(decision)
        return decision

    # -- internals ----------------------------------------------------------

    def _decision(
        self,
        request: InteractionRequest,
        evidence: InteractionEvidence | None,
        required: tuple[InteractionControl, ...],
        *,
        effect: PolicyEffect,
        reason: InteractionDenialReason | None,
        missing: tuple[InteractionControl, ...] = (),
        dispatch_permitted: bool = False,
    ) -> InteractionAdmissionDecision:
        owner_match = evidence is not None and request.owner_id == evidence.owner_id
        context_match = (
            evidence is not None
            and owner_match
            and request.target.context_id == evidence.target.context_id
        )
        target_match = (
            context_match
            and evidence is not None
            and request.target.target_id == evidence.target.target_id
        )
        state_match = (
            target_match
            and evidence is not None
            and request.target.state_sha256 == evidence.target.state_sha256
        )
        return InteractionAdmissionDecision(
            effect=effect,
            reason=reason,
            surface=request.surface,
            operation=request.operation,
            backend=None if evidence is None else evidence.backend,
            required_controls=required,
            missing_controls=missing,
            configuration_generation=request.configuration_generation,
            evidence_generation=(None if evidence is None else evidence.configuration_generation),
            authority_epoch=request.authority_epoch,
            evidence_epoch=None if evidence is None else evidence.authority_epoch,
            evidence_id=None if evidence is None else evidence.evidence_id,
            activation_revision=self._host.activation_revision,
            owner_match=owner_match,
            context_match=context_match,
            target_match=target_match,
            state_match=state_match,
            evidence_present=evidence is not None,
            preview_present=request.preview is not None,
            approval_present=request.approval is not None,
            dispatch_permitted=dispatch_permitted,
        )


__all__ = [
    "CONSEQUENTIAL_OPERATIONS",
    "CONTROL_ORDER",
    "DEFAULT_APPROVAL_TTL_SECONDS",
    "DEFAULT_EVIDENCE_TTL_SECONDS",
    "DEFAULT_PREVIEW_TTL_SECONDS",
    "INTERACTION_ADMISSION_CONTRACT_VERSION",
    "MAX_MODEL_TARGET_HINT_LENGTH",
    "OBSERVATION_OPERATIONS",
    "OPERATIONS_BY_SURFACE",
    "PROHIBITED_OPERATIONS",
    "REQUIRED_CONTROLS_BY_SURFACE",
    "EvidenceStatus",
    "InteractionAdmission",
    "InteractionAdmissionDecision",
    "InteractionApproval",
    "InteractionBackend",
    "InteractionControl",
    "InteractionDenialReason",
    "InteractionEvidence",
    "InteractionEvidenceError",
    "InteractionNotAdmittedError",
    "InteractionOperation",
    "InteractionPreview",
    "InteractionRequest",
    "InteractionSurface",
    "InteractionTarget",
    "TrustedInteractionHost",
    "interaction_approval_digest",
    "interaction_preview_digest",
]
