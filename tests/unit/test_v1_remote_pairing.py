"""Red-first tests for host-side remote pairing (dream_build.md 21.2-21.6.1, 21.7)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from yantra.remote.contracts import BindingState, RemoteChannel, RemoteScope
from yantra.remote.pairing import (
    CODE_ALPHABET,
    MAX_CHALLENGE_TTL,
    MAX_FAILED_ATTEMPTS,
    RATE_LIMIT_MAX_ATTEMPTS,
    ConfirmedIdentity,
    PairingError,
    PairingService,
    PendingClaim,
)

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
CHANNEL = RemoteChannel.TELEGRAM


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


def make_service(clock: FakeClock | None = None) -> PairingService:
    return PairingService(
        instance_id="instance-1",
        owner_ref="owner-1",
        clock=clock or FakeClock(NOW),
    )


def claim_code(service: PairingService, challenge_code: str, **kwargs: object) -> PendingClaim:
    return service.claim(
        challenge_code,
        CHANNEL,
        platform_user_id="user-1",
        chat_id="chat-1",
        is_private_chat=True,
        **kwargs,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# Challenge creation and hash-only storage
# ---------------------------------------------------------------------------


def test_challenge_code_is_8_unambiguous_chars_and_bounded_ttl() -> None:
    service = make_service()
    challenge = service.create_challenge(CHANNEL, timedelta(minutes=10))
    assert challenge.code is not None and len(challenge.code) == 8
    assert all(character in CODE_ALPHABET for character in challenge.code)
    assert "0" not in CODE_ALPHABET and "O" not in CODE_ALPHABET and "I" not in CODE_ALPHABET
    assert len(CODE_ALPHABET) == 32  # 32^8 = 2^40 >= 40 bits
    assert challenge.expires_at == NOW + MAX_CHALLENGE_TTL
    assert challenge.link_token is None


def test_challenge_ttl_over_ten_minutes_rejected() -> None:
    service = make_service()
    with pytest.raises(ValueError):
        service.create_challenge(CHANNEL, timedelta(minutes=11))
    with pytest.raises(ValueError):
        service.create_challenge(CHANNEL, timedelta(0))


def test_only_salted_hash_of_code_is_stored() -> None:
    service = make_service()
    challenge = service.create_challenge(CHANNEL)
    assert challenge.code is not None
    record = service._challenges[challenge.challenge_id]
    assert record.digest != challenge.code
    assert challenge.code not in record.digest
    expected = hashlib.sha256(challenge.code.encode() + record.salt).hexdigest()
    assert record.digest == expected


def test_link_token_challenge_has_32_byte_token_and_no_code() -> None:
    service = make_service()
    challenge = service.create_challenge(CHANNEL, link_token=True)
    assert challenge.code is None
    assert challenge.link_token is not None and len(challenge.link_token) >= 42
    assert challenge.link_token.strip("=") == challenge.link_token


def test_challenge_requires_exactly_one_secret() -> None:
    with pytest.raises(ValidationError):
        from yantra.remote.pairing import PairingChallenge

        PairingChallenge(challenge_id="challenge-1", channel=CHANNEL, expires_at=NOW)


# ---------------------------------------------------------------------------
# Claim refusal paths
# ---------------------------------------------------------------------------


def test_wrong_code_cannot_bind() -> None:
    service = make_service()
    service.create_challenge(CHANNEL)
    with pytest.raises(PairingError) as excinfo:
        claim_code(service, "ZZZZZZZZ")
    assert excinfo.value.reason == "invalid_code"


def test_expired_code_cannot_bind() -> None:
    clock = FakeClock(NOW)
    service = make_service(clock)
    challenge = service.create_challenge(CHANNEL, timedelta(minutes=5))
    assert challenge.code is not None
    clock.advance(timedelta(minutes=5))
    with pytest.raises(PairingError) as excinfo:
        claim_code(service, challenge.code)
    assert excinfo.value.reason == "challenge_expired"


def test_reused_code_cannot_bind_again() -> None:
    service = make_service()
    challenge = service.create_challenge(CHANNEL)
    assert challenge.code is not None
    first = claim_code(service, challenge.code)
    assert first is not None
    with pytest.raises(PairingError) as excinfo:
        claim_code(service, challenge.code)
    assert excinfo.value.reason == "challenge_consumed"


def test_sixth_attempt_locked_even_with_correct_code() -> None:
    service = make_service()
    challenge = service.create_challenge(CHANNEL)
    assert challenge.code is not None
    for _ in range(MAX_FAILED_ATTEMPTS):
        with pytest.raises(PairingError) as excinfo:
            claim_code(service, "WRONGZZZ")
        assert excinfo.value.reason == "invalid_code"
    with pytest.raises(PairingError) as excinfo:
        claim_code(service, challenge.code)
    assert excinfo.value.reason == "attempts_exhausted"


def test_global_rate_limit_per_channel_user() -> None:
    service = make_service()
    for _ in range(RATE_LIMIT_MAX_ATTEMPTS):
        challenge = service.create_challenge(CHANNEL)
        assert challenge.code is not None
        claim_code(service, challenge.code)
    extra = service.create_challenge(CHANNEL)
    assert extra.code is not None
    with pytest.raises(PairingError) as excinfo:
        claim_code(service, extra.code)
    assert excinfo.value.reason == "rate_limited"
    # A different platform user is unaffected.
    other = service.claim(extra.code, CHANNEL, "user-2", "chat-2", True)
    assert other.platform_user_id == "user-2"


def test_non_private_chat_refused() -> None:
    service = make_service()
    challenge = service.create_challenge(CHANNEL)
    assert challenge.code is not None
    with pytest.raises(PairingError) as excinfo:
        service.claim(challenge.code, CHANNEL, "user-1", "group-1", False)
    assert excinfo.value.reason == "non_private_chat"


def test_wrong_channel_refused() -> None:
    service = make_service()
    challenge = service.create_challenge(CHANNEL)
    assert challenge.code is not None
    with pytest.raises(PairingError) as excinfo:
        service.claim(challenge.code, RemoteChannel.DISCORD, "user-1", "chat-1", True)
    assert excinfo.value.reason == "invalid_code"


def test_cross_owner_claim_and_confirm_refused() -> None:
    service = make_service()
    with pytest.raises(PairingError) as excinfo:
        service.create_challenge(CHANNEL, owner_ref="other-owner")
    assert excinfo.value.reason == "cross_owner"
    challenge = service.create_challenge(CHANNEL)
    assert challenge.code is not None
    with pytest.raises(PairingError) as excinfo:
        service.claim(challenge.code, CHANNEL, "user-1", "chat-1", True, owner_ref="other-owner")
    assert excinfo.value.reason == "cross_owner"
    claim = service.claim(challenge.code, CHANNEL, "user-1", "chat-1", True)
    with pytest.raises(PairingError) as excinfo:
        service.confirm(
            claim.claim_id,
            ConfirmedIdentity(platform_user_id="user-1"),
            owner_ref="other-owner",
        )
    assert excinfo.value.reason == "cross_owner"
    assert service.bindings == ()


# ---------------------------------------------------------------------------
# Host confirmation and binding lifecycle
# ---------------------------------------------------------------------------


def test_claim_requires_explicit_host_confirmation_before_binding_exists() -> None:
    service = make_service()
    challenge = service.create_challenge(CHANNEL)
    assert challenge.code is not None
    claim = claim_code(service, challenge.code)
    assert isinstance(claim, PendingClaim)
    assert service.bindings == ()
    binding = service.confirm(
        claim.claim_id,
        ConfirmedIdentity(
            platform_user_id="user-1",
            granted_remote_scopes=frozenset({RemoteScope.START}),
        ),
    )
    assert binding.state is BindingState.ACTIVE
    assert binding.user_id == "user-1"
    assert binding.allowed_chat_id == "chat-1"
    assert binding.owner_ref == "owner-1"
    assert binding.instance_id == "instance-1"
    assert binding.channel is CHANNEL
    assert binding.granted_remote_scopes == frozenset({RemoteScope.START})
    assert service.get_binding(binding.binding_id) == binding


def test_identity_must_match_exact_platform_user_id_not_display_name() -> None:
    service = make_service()
    challenge = service.create_challenge(CHANNEL)
    assert challenge.code is not None
    claim = service.claim(challenge.code, CHANNEL, "user-1", "chat-1", True)
    with pytest.raises(PairingError) as excinfo:
        service.confirm(
            claim.claim_id,
            ConfirmedIdentity(platform_user_id="user-2", display_name="user-1"),
        )
    assert excinfo.value.reason == "identity_mismatch"
    assert service.bindings == ()


def test_claim_expires_before_confirmation() -> None:
    clock = FakeClock(NOW)
    service = make_service(clock)
    challenge = service.create_challenge(CHANNEL, timedelta(minutes=5))
    assert challenge.code is not None
    claim = service.claim(challenge.code, CHANNEL, "user-1", "chat-1", True)
    clock.advance(timedelta(minutes=6))
    with pytest.raises(PairingError) as excinfo:
        service.confirm(claim.claim_id, ConfirmedIdentity(platform_user_id="user-1"))
    assert excinfo.value.reason == "claim_expired"


def test_confirm_replay_refused() -> None:
    service = make_service()
    challenge = service.create_challenge(CHANNEL)
    assert challenge.code is not None
    claim = service.claim(challenge.code, CHANNEL, "user-1", "chat-1", True)
    identity = ConfirmedIdentity(platform_user_id="user-1")
    service.confirm(claim.claim_id, identity)
    with pytest.raises(PairingError) as excinfo:
        service.confirm(claim.claim_id, identity)
    assert excinfo.value.reason == "claim_consumed"
    assert len(service.bindings) == 1


def test_link_token_claim_and_confirm() -> None:
    service = make_service()
    challenge = service.create_challenge(CHANNEL, link_token=True)
    assert challenge.link_token is not None
    claim = service.claim(challenge.link_token, CHANNEL, "user-1", "chat-1", True)
    binding = service.confirm(claim.claim_id, ConfirmedIdentity(platform_user_id="user-1"))
    assert binding.user_id == "user-1"


def test_revoke_records_timestamp_and_invokes_callbacks_once() -> None:
    clock = FakeClock(NOW)
    service = make_service(clock)
    challenge = service.create_challenge(CHANNEL)
    assert challenge.code is not None
    claim = service.claim(challenge.code, CHANNEL, "user-1", "chat-1", True)
    binding = service.confirm(claim.claim_id, ConfirmedIdentity(platform_user_id="user-1"))
    seen: list[str] = []
    service.register_revocation_callback(lambda revoked: seen.append(revoked.binding_id))
    clock.advance(timedelta(minutes=1))
    revoked = service.revoke(binding.binding_id)
    assert revoked.state is BindingState.REVOKED
    assert revoked.revoked_at == NOW + timedelta(minutes=1)
    assert seen == [binding.binding_id]
    again = service.revoke(binding.binding_id)
    assert again == revoked
    assert seen == [binding.binding_id]


def test_revoke_unknown_binding_refused() -> None:
    service = make_service()
    with pytest.raises(PairingError) as excinfo:
        service.revoke("binding-missing")
    assert excinfo.value.reason == "unknown_binding"
