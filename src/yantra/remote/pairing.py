"""Host-side pairing protocol: hashed single-use challenges and bindings.

Implements spec 21.2, 21.5 and 21.6.1: short-lived single-use codes or link
tokens, hash-only storage, strict attempt and rate limits, private-chat
requirement, immutable platform identity, explicit host confirmation and
revocable bindings. Display names are never treated as identity.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from yantra.core.errors import YantraError
from yantra.remote.contracts import (
    BindingState,
    BoundedRemoteId,
    RelayBinding,
    RemoteChannel,
    RemoteScope,
)

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8
CODE_ENTROPY_BITS = 40
LINK_TOKEN_BYTES = 32
MAX_CHALLENGE_TTL = timedelta(minutes=10)
MAX_CLAIM_TTL = timedelta(minutes=5)
MAX_FAILED_ATTEMPTS = 5
RATE_LIMIT_MAX_ATTEMPTS = 10
RATE_LIMIT_WINDOW = timedelta(hours=1)
_MAX_IDENTIFIER_LENGTH = 128


class PairingRng(Protocol):
    """Minimal deterministic-injectable randomness source."""

    def token_bytes(self, nbytes: int = 32) -> bytes: ...


class PairingError(YantraError):
    """Pairing or binding operation refused; ``reason`` is a bounded code."""

    code = "remote_pairing_refused"

    def __init__(self, reason: str, message: str | None = None) -> None:
        if not reason or len(reason) > 64 or not reason.replace("_", "").isalnum():
            raise ValueError("pairing refusal reason must be a bounded code")
        self.reason = reason
        super().__init__(message or f"Remote pairing refused: {reason}")


class PairingChallenge(BaseModel):
    """Short-lived challenge returned to the host exactly once (raw secret)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    challenge_id: BoundedRemoteId
    channel: RemoteChannel
    code: str | None = Field(default=None, min_length=CODE_LENGTH, max_length=CODE_LENGTH)
    link_token: str | None = Field(default=None, min_length=32, max_length=128)
    expires_at: datetime

    @field_validator("expires_at")
    @classmethod
    def _validate_expires(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("expires_at must be timezone-aware")
        return value

    @model_validator(mode="after")
    def _validate_secret(self) -> PairingChallenge:
        if (self.code is None) == (self.link_token is None):
            raise ValueError("challenge requires exactly one of code or link_token")
        return self


class PendingClaim(BaseModel):
    """Pairing claim awaiting explicit host confirmation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim_id: BoundedRemoteId
    challenge_id: BoundedRemoteId
    channel: RemoteChannel
    platform_user_id: BoundedRemoteId
    chat_id: BoundedRemoteId
    created_at: datetime
    expires_at: datetime


class ConfirmedIdentity(BaseModel):
    """Host-confirmed immutable platform identity and intended scope grants.

    ``display_name`` is informational only and never participates in identity
    matching or authorization.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform_user_id: BoundedRemoteId
    display_name: str | None = Field(default=None, max_length=128)
    granted_remote_scopes: frozenset[RemoteScope] = frozenset()


@dataclass(slots=True)
class _ChallengeRecord:
    challenge_id: str
    channel: RemoteChannel
    salt: bytes
    digest: str
    expires_at: datetime
    consumed: bool = False
    claimed_by: str | None = None


@dataclass(slots=True)
class _ClaimRecord:
    claim: PendingClaim
    consumed: bool = False


def _hash_secret(secret: str, salt: bytes) -> str:
    return hashlib.sha256(secret.encode("utf-8") + salt).hexdigest()


def _valid_identifier(value: str) -> bool:
    return (
        bool(value)
        and len(value) <= _MAX_IDENTIFIER_LENGTH
        and value[0].isalnum()
        and all(character.isalnum() or character in "_.:@-" for character in value)
    )


class PairingService:
    """Per-instance pairing authority.

    Challenge secrets are stored only as salted SHA-256 digests. Attempts are
    limited to ``MAX_FAILED_ATTEMPTS`` per channel identity and claims to
    ``RATE_LIMIT_MAX_ATTEMPTS`` per channel identity per hour. Confirmation
    requires the exact platform user ID and creates one atomic active binding.
    """

    def __init__(
        self,
        instance_id: str,
        owner_ref: str,
        clock: Callable[[], datetime],
        rng: PairingRng = secrets,
    ) -> None:
        if not _valid_identifier(instance_id) or not _valid_identifier(owner_ref):
            raise ValueError("instance_id and owner_ref must be bounded identifiers")
        self._instance_id = instance_id
        self._owner_ref = owner_ref
        self._clock = clock
        self._rng = rng
        self._challenges: OrderedDict[str, _ChallengeRecord] = OrderedDict()
        self._claims: OrderedDict[str, _ClaimRecord] = OrderedDict()
        self._bindings: dict[str, RelayBinding] = {}
        self._failures: dict[tuple[str, str], int] = {}
        self._rate_window: dict[tuple[str, str], deque[datetime]] = {}
        self._revocation_callbacks: list[Callable[[RelayBinding], None]] = []

    # ------------------------------------------------------------------ helpers
    @property
    def instance_id(self) -> str:
        return self._instance_id

    @property
    def owner_ref(self) -> str:
        return self._owner_ref

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("clock must return timezone-aware datetimes")
        return now

    def _new_id(self, prefix: str, existing: Mapping[str, object]) -> str:
        while True:
            candidate = f"{prefix}-{self._rng.token_bytes(8).hex()}"
            if candidate not in existing:
                return candidate

    def _require_owner(self, owner_ref: str | None) -> None:
        if owner_ref is not None and owner_ref != self._owner_ref:
            raise PairingError("cross_owner", "Remote pairing refused: cross-owner claim.")

    # ---------------------------------------------------------------- challenges
    def create_challenge(
        self,
        channel: RemoteChannel,
        ttl: timedelta = MAX_CHALLENGE_TTL,
        *,
        link_token: bool = False,
        owner_ref: str | None = None,
    ) -> PairingChallenge:
        """Create a short-lived single-use pairing challenge."""

        self._require_owner(owner_ref)
        if ttl <= timedelta(0) or ttl > MAX_CHALLENGE_TTL:
            raise ValueError("challenge ttl must be positive and at most 10 minutes")
        now = self._now()
        self._prune(now)
        salt = self._rng.token_bytes(16)
        secret: str
        code: str | None = None
        token: str | None = None
        if link_token:
            token = (
                base64.urlsafe_b64encode(self._rng.token_bytes(LINK_TOKEN_BYTES))
                .decode("ascii")
                .rstrip("=")
            )
            secret = token
        else:
            bits = int.from_bytes(self._rng.token_bytes(CODE_ENTROPY_BITS // 8), "big")
            characters = [
                CODE_ALPHABET[(bits >> (5 * (CODE_LENGTH - 1 - index))) & 31]
                for index in range(CODE_LENGTH)
            ]
            code = "".join(characters)
            secret = code
        challenge_id = self._new_id("challenge", self._challenges)
        record = _ChallengeRecord(
            challenge_id=challenge_id,
            channel=channel,
            salt=salt,
            digest=_hash_secret(secret, salt),
            expires_at=now + ttl,
        )
        self._challenges[challenge_id] = record
        return PairingChallenge(
            challenge_id=challenge_id,
            channel=channel,
            code=code,
            link_token=token,
            expires_at=record.expires_at,
        )

    def _prune(self, now: datetime) -> None:
        stale_challenges = [
            key
            for key, record in self._challenges.items()
            if record.expires_at <= now and record.consumed
        ]
        for key in stale_challenges:
            del self._challenges[key]
        cutoff = now - RATE_LIMIT_WINDOW
        for key in list(self._rate_window):
            window = self._rate_window[key]
            while window and window[0] <= cutoff:
                window.popleft()
            if not window:
                del self._rate_window[key]

    # --------------------------------------------------------------------- claim
    def claim(
        self,
        code: str,
        channel: RemoteChannel,
        platform_user_id: str,
        chat_id: str,
        is_private_chat: bool,
        *,
        owner_ref: str | None = None,
    ) -> PendingClaim:
        """Redeem a code or link token into a claim awaiting host confirmation."""

        self._require_owner(owner_ref)
        if not is_private_chat:
            raise PairingError("non_private_chat", "Remote pairing refused: private chat required.")
        if not _valid_identifier(platform_user_id) or not _valid_identifier(chat_id):
            raise PairingError("invalid_identity", "Remote pairing refused: invalid identity.")
        if not code or not code.strip():
            raise PairingError("invalid_code", "Remote pairing refused: invalid code.")
        now = self._now()
        self._prune(now)
        identity = (channel.value, platform_user_id)
        if self._failures.get(identity, 0) >= MAX_FAILED_ATTEMPTS:
            raise PairingError("attempts_exhausted", "Remote pairing refused: too many attempts.")
        window = self._rate_window.setdefault(identity, deque())
        if len(window) >= RATE_LIMIT_MAX_ATTEMPTS:
            raise PairingError("rate_limited", "Remote pairing refused: rate limit exceeded.")
        window.append(now)

        candidate = code.strip()
        matched: _ChallengeRecord | None = None
        for record in self._challenges.values():
            if record.channel is not channel:
                continue
            if hmac.compare_digest(_hash_secret(candidate, record.salt), record.digest):
                matched = record
                break
        if matched is None:
            self._failures[identity] = self._failures.get(identity, 0) + 1
            raise PairingError("invalid_code", "Remote pairing refused: invalid or expired code.")
        if matched.consumed:
            self._failures[identity] = self._failures.get(identity, 0) + 1
            raise PairingError("challenge_consumed", "Remote pairing refused: code already used.")
        if matched.expires_at <= now:
            self._failures[identity] = self._failures.get(identity, 0) + 1
            raise PairingError("challenge_expired", "Remote pairing refused: code expired.")

        claim_id = self._new_id("claim", self._claims)
        matched.consumed = True
        matched.claimed_by = claim_id
        expires_at = min(matched.expires_at, now + MAX_CLAIM_TTL)
        claim = PendingClaim(
            claim_id=claim_id,
            challenge_id=matched.challenge_id,
            channel=channel,
            platform_user_id=platform_user_id,
            chat_id=chat_id,
            created_at=now,
            expires_at=expires_at,
        )
        self._claims[claim_id] = _ClaimRecord(claim=claim)
        self._failures[identity] = 0
        return claim

    # ------------------------------------------------------------------- confirm
    def confirm(
        self,
        claim_id: str,
        confirmed_identity: ConfirmedIdentity,
        *,
        owner_ref: str | None = None,
    ) -> RelayBinding:
        """Confirm the exact platform identity and atomically create a binding."""

        self._require_owner(owner_ref)
        record = self._claims.get(claim_id)
        if record is None:
            raise PairingError("unknown_claim", "Remote pairing refused: unknown claim.")
        if record.consumed:
            raise PairingError("claim_consumed", "Remote pairing refused: claim already consumed.")
        now = self._now()
        if record.claim.expires_at <= now:
            raise PairingError("claim_expired", "Remote pairing refused: claim expired.")
        if record.claim.platform_user_id != confirmed_identity.platform_user_id:
            raise PairingError("identity_mismatch", "Remote pairing refused: identity mismatch.")
        binding_id = self._new_id("binding", self._bindings)
        binding = RelayBinding(
            binding_id=binding_id,
            instance_id=self._instance_id,
            owner_ref=self._owner_ref,
            channel=record.claim.channel,
            user_id=record.claim.platform_user_id,
            allowed_chat_id=record.claim.chat_id,
            granted_remote_scopes=frozenset(confirmed_identity.granted_remote_scopes),
            state=BindingState.ACTIVE,
            created_at=now,
        )
        record.consumed = True
        self._bindings[binding_id] = binding
        return binding

    # -------------------------------------------------------------------- revoke
    def register_revocation_callback(self, callback: Callable[[RelayBinding], None]) -> None:
        """Register a host callback invoked when a binding is revoked.

        Callbacks terminate sessions and invalidate pending remote approvals.
        """

        self._revocation_callbacks.append(callback)

    def get_binding(self, binding_id: str) -> RelayBinding | None:
        return self._bindings.get(binding_id)

    @property
    def bindings(self) -> tuple[RelayBinding, ...]:
        return tuple(self._bindings.values())

    def revoke(self, binding_id: str) -> RelayBinding:
        """Revoke a binding, record revoked_at and notify host callbacks."""

        binding = self._bindings.get(binding_id)
        if binding is None:
            raise PairingError("unknown_binding", "Remote pairing refused: unknown binding.")
        if binding.state is BindingState.REVOKED:
            return binding
        revoked = binding.model_copy(
            update={"state": BindingState.REVOKED, "revoked_at": self._now()}
        )
        self._bindings[binding_id] = revoked
        for callback in tuple(self._revocation_callbacks):
            callback(revoked)
        return revoked


__all__ = [
    "CODE_ALPHABET",
    "CODE_LENGTH",
    "LINK_TOKEN_BYTES",
    "MAX_CHALLENGE_TTL",
    "MAX_FAILED_ATTEMPTS",
    "RATE_LIMIT_MAX_ATTEMPTS",
    "ConfirmedIdentity",
    "PairingChallenge",
    "PairingError",
    "PairingRng",
    "PairingService",
    "PendingClaim",
]
