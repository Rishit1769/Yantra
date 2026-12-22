"""Independent local approval for remote-originated consequential actions.

Approved spec ``dream_build.md`` §22.4 and §21.5: a chat/bot callback is only an
untrusted request hint. Final authorization for a consequential action requires
an independently authenticated local owner decision produced over the host's
owner-authenticated local IPC (Unix socket peer credentials or a Windows named
pipe ACL). The actual IPC transport lives in host composition; this module owns
the challenge contract, verification rules and single-use consumption.
"""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from yantra.tools.approvals import (
    ApprovalDecision,
    ApprovalPreview,
    ApprovalRequest,
    ApprovalStatus,
    ApprovalStore,
    approval_preview_digest,
)
from yantra.tools.policy import PolicyVersion

MAX_LOCAL_APPROVAL_TTL = timedelta(minutes=5)
NONCE_BYTES = 32
_HEX_DIGEST = r"^[a-f0-9]{64}$"


def _utc_now() -> datetime:
    return datetime.now(UTC)


class RandomSource(Protocol):
    """Source of unpredictable bytes for challenge identifiers and nonces."""

    def randbytes(self, n: int) -> bytes: ...


class LocalOwnerAuthenticator(Protocol):
    """OS owner-authenticated local IPC authority.

    Implementations are supplied by host composition (for example a Unix domain
    socket that validates peer credentials or a Windows named pipe with an
    owner-only ACL). This module never performs transport itself.
    """

    @property
    def available(self) -> bool: ...

    def verify(self, session: LocalOwnerSession) -> bool: ...


class UnavailableAuthenticator:
    """Fail-closed stub used when no trusted local UI transport is composed."""

    @property
    def available(self) -> bool:
        return False

    def verify(self, session: LocalOwnerSession) -> bool:
        return False


class LocalOwnerSession(BaseModel):
    """Proof that the local owner authenticated to the host's local IPC.

    Only a host-composed :class:`LocalOwnerAuthenticator` can issue and verify
    these; remote channels cannot construct or transmit one.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: UUID
    owner_id: UUID
    host_id: str = Field(min_length=1, max_length=128)


class LocalApprovalChallenge(BaseModel):
    """Single-use random challenge bound to one exact approval action."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    challenge_id: UUID
    owner_id: UUID
    host_id: str = Field(min_length=1, max_length=128)
    approval_id: UUID
    action_digest: str = Field(pattern=_HEX_DIGEST)
    policy_version: PolicyVersion
    grant_version: int = Field(strict=True, ge=1, le=2_147_483_647)
    expires_at: datetime
    nonce: bytes = Field(min_length=NONCE_BYTES, max_length=NONCE_BYTES)

    @field_validator("expires_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("local approval timestamps must be timezone-aware")
        return value


class LocalApprovalRequired(BaseModel):
    """Safe remote-facing notification that local confirmation is needed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_ref: str = Field(min_length=1, max_length=256)
    host_id: str = Field(min_length=1, max_length=128)
    message: str = "Local confirmation required on the host. Remote input cannot approve."


class LocalApprovalDenied(Exception):
    """Raised when a local decision attempt fails verification and is denied."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _PendingChallenge:
    __slots__ = ("binding_id", "challenge", "preview", "request", "state")

    def __init__(
        self,
        *,
        challenge: LocalApprovalChallenge,
        request: ApprovalRequest,
        preview: ApprovalPreview,
        binding_id: UUID | None,
    ) -> None:
        self.challenge = challenge
        self.request = request
        self.preview = preview
        self.binding_id = binding_id
        self.state = "pending"


class LocalApprovalBroker:
    """Host-owned authority that issues and consumes local approval challenges."""

    def __init__(
        self,
        *,
        host_id: str,
        store: ApprovalStore,
        authenticator: LocalOwnerAuthenticator | None = None,
        clock: Callable[[], datetime] = _utc_now,
        rng: RandomSource | None = None,
        local_only_required: bool = True,
    ) -> None:
        if not host_id:
            raise ValueError("host identifier is required")
        self._host_id = host_id
        self._store = store
        self._authenticator: LocalOwnerAuthenticator = (
            UnavailableAuthenticator() if authenticator is None else authenticator
        )
        self._clock = clock
        self._rng: RandomSource = secrets.SystemRandom() if rng is None else rng
        self._local_only_required = local_only_required
        self._lock = Lock()
        self._challenges: dict[UUID, _PendingChallenge] = {}
        self._current_versions: dict[UUID, tuple[str, int]] = {}

    @property
    def host_id(self) -> str:
        return self._host_id

    @property
    def local_only_required(self) -> bool:
        """Whether sensitive remote actions require local-only confirmation."""

        return self._local_only_required

    def prepare(
        self,
        request: ApprovalRequest,
        preview: ApprovalPreview,
        *,
        owner_id: UUID,
        policy_version: PolicyVersion,
        grant_version: int,
        ttl: timedelta,
        binding_id: UUID | None = None,
    ) -> tuple[LocalApprovalChallenge, str]:
        """Create a single-use challenge and an opaque remote notification hint.

        ``preview`` must be rendered by trusted host state; it is never returned
        to the remote channel. The returned hint contains only the host alias
        and the opaque challenge reference.
        """

        if ttl <= timedelta(0) or ttl > MAX_LOCAL_APPROVAL_TTL:
            raise ValueError("local approval ttl must be positive and at most five minutes")
        if request.owner_id is not None and request.owner_id != owner_id:
            raise ValueError("owner identifier does not match the approval request")
        if preview.tool_name != request.tool_name:
            raise ValueError("preview tool name does not match the approval request")
        if preview.execution_id != request.invocation_id:
            raise ValueError("preview execution does not match the approval request")
        if preview.arguments_sha256 != request.arguments_sha256:
            raise ValueError("preview arguments digest does not match the approval request")
        if preview.expires_at > request.expires_at:
            raise ValueError("preview expiry exceeds the approval request expiry")
        if request.preview is not None and request.preview != preview:
            raise ValueError("preview does not match the trusted approval request preview")

        now = self._clock()
        expires_at = min(request.expires_at, now + ttl)
        if expires_at <= now:
            raise ValueError("approval request is already expired")

        action_digest = approval_preview_digest(preview)
        challenge_id = self._new_uuid()
        nonce = self._rng.randbytes(NONCE_BYTES)
        challenge = LocalApprovalChallenge(
            challenge_id=challenge_id,
            owner_id=owner_id,
            host_id=self._host_id,
            approval_id=request.request_id,
            action_digest=action_digest,
            policy_version=policy_version,
            grant_version=grant_version,
            expires_at=expires_at,
            nonce=nonce,
        )
        pending = _PendingChallenge(
            challenge=challenge,
            request=request,
            preview=preview,
            binding_id=binding_id,
        )
        with self._lock:
            self._store.register(request, preview)
            self._challenges[challenge_id] = pending
            self._current_versions[owner_id] = (policy_version, grant_version)
        hint = f"Local confirmation required on {self._host_id} [ref:{challenge_id}]"
        return challenge, hint

    def decide(
        self,
        challenge_id: UUID,
        decision: Literal["allow", "deny"],
        *,
        local_session: LocalOwnerSession,
        presented_nonce: bytes,
        presented_action_digest: str,
    ) -> ApprovalDecision:
        """Record an authenticated local decision and consume the challenge once."""

        with self._lock:
            pending = self._challenges.get(challenge_id)
            if pending is None or pending.state != "pending":
                raise LocalApprovalDenied("unknown or already consumed challenge")

            def reject(reason: str) -> LocalApprovalDenied:
                pending.state = "invalidated"
                del self._challenges[challenge_id]
                self._store.revoke(pending.request.request_id)
                return LocalApprovalDenied(reason)

            if not self._authenticator.available or not self._authenticator.verify(local_session):
                raise reject("local owner authentication required")
            challenge = pending.challenge
            request = pending.request
            if local_session.host_id != challenge.host_id or challenge.host_id != self._host_id:
                raise reject("local session host mismatch")
            if local_session.owner_id != challenge.owner_id:
                raise reject("local session owner mismatch")
            if not hmac.compare_digest(presented_nonce, challenge.nonce):
                raise reject("challenge nonce mismatch")
            if not hmac.compare_digest(
                presented_action_digest.encode("utf-8"),
                challenge.action_digest.encode("utf-8"),
            ):
                raise reject("action digest mismatch")
            current = self._current_versions.get(challenge.owner_id)
            if current != (challenge.policy_version, challenge.grant_version):
                raise reject("policy or grant version changed")
            if self._clock() >= challenge.expires_at:
                raise reject("challenge expired")

            if decision == "deny":
                pending.state = "decided"
                del self._challenges[challenge_id]
                self._store.revoke(request.request_id)
                return ApprovalDecision(
                    request_id=request.request_id,
                    status=ApprovalStatus.DENIED,
                    authorization_sha256=request.authorization_sha256,
                    execution_id=request.invocation_id,
                    preview_sha256=(
                        challenge.action_digest if request.preview is not None else None
                    ),
                    approver_principal_id=request.owner_id,
                    approver_tenant_id=request.tenant_id,
                    approver_instance_id=request.instance_id,
                )

            if decision != "allow":
                raise reject("unsupported local decision")

            approved = ApprovalDecision(
                request_id=request.request_id,
                status=ApprovalStatus.APPROVED,
                authorization_sha256=request.authorization_sha256,
                execution_id=request.invocation_id,
                preview_sha256=(challenge.action_digest if request.preview is not None else None),
                approver_principal_id=request.owner_id,
                approver_tenant_id=request.tenant_id,
                approver_instance_id=request.instance_id,
            )
            if not self._store.consume(request, pending.preview, approved):
                raise reject("approval store refused consumption")
            pending.state = "decided"
            del self._challenges[challenge_id]
            return approved

    def remote_hint(
        self, approval_ref: str, channel_payload: object | None = None
    ) -> LocalApprovalRequired:
        """Return a notification hint; remote input can never approve or mutate state."""

        del channel_payload
        return LocalApprovalRequired(approval_ref=approval_ref, host_id=self._host_id)

    def update_versions(
        self, owner_id: UUID, *, policy_version: PolicyVersion, grant_version: int
    ) -> None:
        """Record new policy/grant versions; older outstanding challenges fail closed."""

        with self._lock:
            self._current_versions[owner_id] = (policy_version, grant_version)

    def invalidate(self, approval_id: UUID) -> None:
        """Make outstanding challenges for one approval unusable."""

        with self._lock:
            for challenge_id, pending in list(self._challenges.items()):
                if pending.challenge.approval_id == approval_id:
                    pending.state = "invalidated"
                    del self._challenges[challenge_id]
            self._store.revoke(approval_id)

    def invalidate_for_binding(self, binding_id: UUID) -> None:
        """Make outstanding challenges bound to a revoked channel binding unusable."""

        with self._lock:
            approvals: set[UUID] = set()
            for challenge_id, pending in list(self._challenges.items()):
                if pending.binding_id == binding_id:
                    approvals.add(pending.challenge.approval_id)
                    pending.state = "invalidated"
                    del self._challenges[challenge_id]
            for approval_id in approvals:
                self._store.revoke(approval_id)

    def _new_uuid(self) -> UUID:
        return UUID(bytes=self._rng.randbytes(16), version=4)
