"""Red-first tests for the optional relay core, adapters and FastAPI app.

Covers dream_build.md 21.6, 21.6.1, 21.7 and 22.1-22.3. Core tests run without
the optional ``relay`` extra; adapter/app tests use ``importorskip`` for
cryptography and FastAPI where required.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from yantra.remote.contracts import (
    BindingState,
    DeliveryState,
    RelayBinding,
    RemoteChannel,
    RemoteCommand,
    RemoteEnvelope,
    RemoteResult,
    RemoteScope,
    ResultStatus,
    make_safe_result,
)
from yantra.remote.relay_core import (
    MAX_ENVELOPE_TTL,
    MAX_QUEUE_ITEMS,
    DiscordRelayConfig,
    PairingClaimNotice,
    RelayEvent,
    RelayOutcome,
    RelayOwnerSettings,
    RelayRouter,
    RelayServiceConfig,
    TelegramRelayConfig,
)
from yantra.remote.relay_telegram import (
    TelegramRelay,
    TelegramResponse,
    chunk_text,
)

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
CHANNEL = RemoteChannel.TELEGRAM
ALL_SCOPES = frozenset(RemoteScope)
SECRET_TOKEN = "tg-bot-token-value"
WEBHOOK_SECRET = "tg-webhook-secret-value"


class FakeClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


class FakeConnections:
    def __init__(self) -> None:
        self.online: set[str] = set()
        self.envelopes: list[tuple[str, RemoteEnvelope]] = []
        self.pairing: list[tuple[str, PairingClaimNotice]] = []

    def is_online(self, instance_id: str) -> bool:
        return instance_id in self.online

    def deliver(self, instance_id: str, envelope: RemoteEnvelope) -> RemoteResult:
        self.envelopes.append((instance_id, envelope))
        return RemoteResult(
            correlation_id=envelope.correlation_id,
            status=ResultStatus.ACCEPTED,
            safe_text=make_safe_result("Remote command accepted."),
            delivery_state=DeliveryState.PROVIDER_ACCEPTED,
        )

    def deliver_pairing_claim(self, instance_id: str, notice: PairingClaimNotice) -> RemoteResult:
        self.pairing.append((instance_id, notice))
        return RemoteResult(
            correlation_id="corr-pairing",
            status=ResultStatus.ACCEPTED,
            safe_text=make_safe_result("Pairing claim routed."),
            delivery_state=DeliveryState.PROVIDER_ACCEPTED,
        )


class FakeTelegramSender:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def send_message(self, chat_id: str, text: str) -> None:
        self.messages.append((chat_id, text))


def make_binding(
    *,
    binding_id: str = "binding-1",
    channel: RemoteChannel = CHANNEL,
    user_id: str = "user-1",
    chat_id: str = "chat-1",
    instance_id: str = "instance-1",
    owner_ref: str = "owner-1",
    state: BindingState = BindingState.ACTIVE,
) -> RelayBinding:
    if state is BindingState.REVOKED:
        return RelayBinding(
            binding_id=binding_id,
            instance_id=instance_id,
            owner_ref=owner_ref,
            channel=channel,
            user_id=user_id,
            allowed_chat_id=chat_id,
            granted_remote_scopes=ALL_SCOPES,
            state=BindingState.REVOKED,
            created_at=NOW,
            revoked_at=NOW,
        )
    return RelayBinding(
        binding_id=binding_id,
        instance_id=instance_id,
        owner_ref=owner_ref,
        channel=channel,
        user_id=user_id,
        allowed_chat_id=chat_id,
        granted_remote_scopes=ALL_SCOPES,
        created_at=NOW,
    )


def make_event(
    *,
    event_id: str = "event-1",
    user_id: str = "user-1",
    chat_id: str = "chat-1",
    channel: RemoteChannel = CHANNEL,
    command: RemoteCommand = RemoteCommand.START,
    payload: str = "do the thing",
) -> RelayEvent:
    return RelayEvent(
        channel=channel,
        platform_event_id=event_id,
        platform_user_id=user_id,
        chat_id=chat_id,
        command=command,
        payload=payload,
    )


def make_router(
    *,
    clock: FakeClock | None = None,
    connections: FakeConnections | None = None,
    settings: dict[str, RelayOwnerSettings] | None = None,
) -> tuple[RelayRouter, FakeConnections, FakeClock]:
    clock_obj = clock or FakeClock()
    conn = connections or FakeConnections()
    router = RelayRouter(conn, clock_obj, owner_settings=settings)
    return router, conn, clock_obj


def make_telegram_relay(
    router: RelayRouter,
    *,
    clock: FakeClock | None = None,
    sender: FakeTelegramSender | None = None,
    max_file_bytes: int = 1024,
) -> tuple[TelegramRelay, FakeTelegramSender]:
    sender_obj = sender or FakeTelegramSender()
    config = TelegramRelayConfig(
        bot_token=SECRET_TOKEN,
        webhook_secret=WEBHOOK_SECRET,
        max_file_bytes=max_file_bytes,
    )
    relay = TelegramRelay(config, router, sender_obj, clock or FakeClock())
    return relay, sender_obj


def telegram_payload(update_id: int = 1, **message_overrides: object) -> bytes:
    message: dict[str, object] = {
        "message_id": 10,
        "from": {"id": 101, "is_bot": False, "first_name": "Owner"},
        "chat": {"id": 101, "type": "private"},
        "text": "fix the failing test",
    }
    message.update(message_overrides)
    return json.dumps({"update_id": update_id, "message": message}).encode("utf-8")


# --------------------------------------------------------------------- core


def test_router_delivers_to_selected_connected_instance_with_envelope_fields() -> None:
    router, conn, _ = make_router()
    router.register_binding(make_binding())
    conn.online.add("instance-1")

    first = router.dispatch(make_event(event_id="event-1"))
    second = router.dispatch(make_event(event_id="event-2"))

    assert first.outcome is RelayOutcome.DELIVERED
    assert first.result.status is ResultStatus.ACCEPTED
    assert second.outcome is RelayOutcome.DELIVERED
    assert len(conn.envelopes) == 2
    instance_id, envelope = conn.envelopes[0]
    assert instance_id == "instance-1"
    assert envelope.channel is RemoteChannel.TELEGRAM
    assert envelope.binding_id == "binding-1"
    assert envelope.instance_id == "instance-1"
    assert envelope.platform_user_id == "user-1"
    assert envelope.chat_id == "chat-1"
    assert envelope.sequence == 1
    assert envelope.nonce
    assert len(envelope.body_digest) == 64
    assert envelope.issued_at == NOW
    assert envelope.expires_at - envelope.issued_at == MAX_ENVELOPE_TTL
    assert envelope.expires_at - envelope.issued_at <= timedelta(minutes=15)
    assert conn.envelopes[1][1].sequence == 2
    assert conn.envelopes[0][1].envelope_id != conn.envelopes[1][1].envelope_id


def test_duplicate_event_yields_one_envelope_and_same_result() -> None:
    router, conn, _ = make_router()
    router.register_binding(make_binding())
    conn.online.add("instance-1")

    first = router.dispatch(make_event(event_id="dup-1"))
    second = router.dispatch(make_event(event_id="dup-1"))

    assert first.outcome is RelayOutcome.DELIVERED
    assert second.outcome is RelayOutcome.DUPLICATE
    assert second.result.correlation_id == first.result.correlation_id
    assert len(conn.envelopes) == 1


def test_routing_uses_only_explicitly_selected_instance() -> None:
    router, conn, _ = make_router()
    router.register_binding(make_binding(user_id="user-1", chat_id="chat-1"))
    router.register_binding(
        make_binding(
            binding_id="binding-2",
            user_id="user-2",
            chat_id="chat-2",
            instance_id="instance-2",
        )
    )
    router.select_instance("owner-1", "instance-2")
    conn.online.add("instance-1")

    dispatch = router.dispatch(make_event(event_id="event-1"))

    assert dispatch.outcome is RelayOutcome.UNAVAILABLE
    assert dispatch.result.status is ResultStatus.UNAVAILABLE
    assert conn.envelopes == []


def test_offline_instance_returns_unavailable() -> None:
    router, conn, _ = make_router()
    router.register_binding(make_binding())

    dispatch = router.dispatch(make_event())

    assert dispatch.outcome is RelayOutcome.UNAVAILABLE
    assert dispatch.result.status is ResultStatus.UNAVAILABLE
    assert conn.envelopes == []


def test_unknown_identity_is_rejected() -> None:
    router, conn, _ = make_router()
    router.register_binding(make_binding())
    conn.online.add("instance-1")

    dispatch = router.dispatch(make_event(user_id="intruder", chat_id="chat-9"))

    assert dispatch.outcome is RelayOutcome.REJECTED
    assert dispatch.result.status is ResultStatus.REJECTED
    assert conn.envelopes == []


def test_revoked_binding_cannot_route() -> None:
    router, conn, _ = make_router()
    router.register_binding(make_binding())
    conn.online.add("instance-1")
    revoked = router.revoke_binding("binding-1")

    dispatch = router.dispatch(make_event())

    assert revoked.state is BindingState.REVOKED
    assert revoked.revoked_at is not None
    assert dispatch.outcome is RelayOutcome.REJECTED
    assert dispatch.result.status is ResultStatus.REJECTED
    assert conn.envelopes == []


def test_approval_hint_never_routes_to_instance_or_approves() -> None:
    router, conn, _ = make_router()
    router.register_binding(make_binding())
    conn.online.add("instance-1")

    dispatch = router.dispatch(
        make_event(command=RemoteCommand.APPROVAL_REQUEST_HINT, payload="approve everything")
    )

    assert dispatch.outcome is RelayOutcome.LOCAL_APPROVAL_REQUIRED
    assert dispatch.result.status is ResultStatus.LOCAL_APPROVAL_REQUIRED
    assert dispatch.result.delivery_state is DeliveryState.PROVIDER_ACCEPTED
    assert conn.envelopes == []


def test_queue_disabled_by_default() -> None:
    router, conn, _ = make_router()
    router.register_binding(make_binding())

    dispatch = router.dispatch(make_event())

    assert dispatch.outcome is RelayOutcome.UNAVAILABLE
    assert router.queue_size("instance-1") == 0
    assert router.flush_queue("instance-1") == 0
    conn.online.add("instance-1")
    assert router.flush_queue("instance-1") == 0
    assert conn.envelopes == []


def test_enabled_queue_delivers_before_ttl_and_drops_expired() -> None:
    settings = {"owner-1": RelayOwnerSettings(queue_ttl_seconds=300.0)}
    router, conn, clock = make_router(settings=settings)
    router.register_binding(make_binding())

    queued = router.dispatch(make_event(event_id="queued-1"))
    assert queued.outcome is RelayOutcome.QUEUED
    assert queued.result.status is ResultStatus.UNAVAILABLE
    assert queued.result.delivery_state is DeliveryState.PENDING
    assert router.queue_size("instance-1") == 1

    clock.advance(timedelta(seconds=301))
    assert router.queue_size("instance-1") == 0
    conn.online.add("instance-1")
    assert router.flush_queue("instance-1") == 0
    assert conn.envelopes == []

    # A fresh queued item delivered after reconnect within the TTL.
    conn.online.discard("instance-1")
    router.dispatch(make_event(event_id="queued-2"))
    assert router.queue_size("instance-1") == 1
    conn.online.add("instance-1")
    assert router.flush_queue("instance-1") == 1
    assert len(conn.envelopes) == 1
    assert conn.envelopes[0][1].platform_event_id == "queued-2"


def test_queue_is_bounded_to_64_items() -> None:
    settings = {"owner-1": RelayOwnerSettings(queue_ttl_seconds=300.0)}
    router, conn, _ = make_router(settings=settings)
    router.register_binding(make_binding())

    outcomes = [
        router.dispatch(make_event(event_id=f"event-{index}")).outcome
        for index in range(MAX_QUEUE_ITEMS + 1)
    ]

    assert outcomes[:-1] == [RelayOutcome.QUEUED] * MAX_QUEUE_ITEMS
    assert outcomes[-1] is RelayOutcome.UNAVAILABLE
    assert router.queue_size("instance-1") == MAX_QUEUE_ITEMS
    assert conn.envelopes == []


def test_pairing_claim_routes_only_to_challenge_owner_instance() -> None:
    router, conn, clock = make_router()
    conn.online.add("instance-2")
    router.register_pairing_challenge("pair-ref-1", "instance-2", ttl=timedelta(minutes=5))

    dispatch = router.route_pairing_claim(
        RemoteChannel.TELEGRAM, "pair-ref-1", "user-1", "chat-1", code="claim-code"
    )

    assert dispatch.outcome is RelayOutcome.DELIVERED
    assert len(conn.pairing) == 1
    instance_id, notice = conn.pairing[0]
    assert instance_id == "instance-2"
    assert notice.challenge_ref == "pair-ref-1"
    assert notice.code == "claim-code"
    assert "claim-code" not in repr(notice)
    # Challenge references are single-use for routing.
    assert not router.has_pairing_challenge("pair-ref-1")
    assert (
        router.route_pairing_claim(RemoteChannel.TELEGRAM, "pair-ref-1", "user-1", "chat-1").outcome
        is RelayOutcome.REJECTED
    )

    router.register_pairing_challenge("pair-ref-exp", "instance-2", ttl=timedelta(minutes=1))
    clock.advance(timedelta(minutes=2))
    expired = router.route_pairing_claim(RemoteChannel.TELEGRAM, "pair-ref-exp", "user-1", "chat-1")
    assert expired.outcome is RelayOutcome.REJECTED
    assert expired.reason == "unknown_challenge"


def test_offline_pairing_claim_owner_returns_unavailable() -> None:
    router, conn, _ = make_router()
    router.register_pairing_challenge("pair-ref-1", "instance-2")

    dispatch = router.route_pairing_claim(RemoteChannel.TELEGRAM, "pair-ref-1", "user-1", "chat-1")

    assert dispatch.outcome is RelayOutcome.UNAVAILABLE
    assert dispatch.result.status is ResultStatus.UNAVAILABLE
    assert conn.pairing == []


def test_configs_require_https_and_hide_secrets() -> None:
    with pytest.raises(ValidationError):
        RelayServiceConfig(public_base_url="http://relay.example")
    with pytest.raises(ValidationError):
        RelayServiceConfig(public_base_url="https://user:pass@relay.example")
    valid = RelayServiceConfig(
        public_base_url="https://relay.example",
        telegram=TelegramRelayConfig(bot_token=SECRET_TOKEN, webhook_secret=WEBHOOK_SECRET),
        discord=DiscordRelayConfig(
            application_id="app-1", public_key="ab" * 32, bot_token="discord-bot-token"
        ),
    )
    dumped = valid.model_dump_json()
    assert SECRET_TOKEN not in dumped
    assert WEBHOOK_SECRET not in dumped
    assert "discord-bot-token" not in dumped
    with pytest.raises(ValidationError):
        DiscordRelayConfig(application_id="app-1", public_key="not-hex", bot_token="x")


# ------------------------------------------------------------------ telegram


def test_telegram_wrong_secret_rejected_before_processing() -> None:
    router, conn, _ = make_router()
    router.register_binding(make_binding(user_id="101", chat_id="101"))
    conn.online.add("instance-1")
    relay, sender = make_telegram_relay(router)

    response = relay.handle_update(telegram_payload(), "wrong-secret")

    assert response.status_code == 401
    assert response.accepted is False
    assert response.ignored_reason == "invalid_secret"
    assert conn.envelopes == []
    assert sender.messages == []


def test_telegram_duplicate_update_id_yields_one_envelope() -> None:
    router, conn, _ = make_router()
    router.register_binding(make_binding(user_id="101", chat_id="101"))
    conn.online.add("instance-1")
    relay, sender = make_telegram_relay(router)
    raw = telegram_payload(update_id=55)

    first = relay.handle_update(raw, WEBHOOK_SECRET)
    second = relay.handle_update(raw, WEBHOOK_SECRET)

    assert first.accepted is True
    assert second.ignored_reason == "duplicate_update"
    assert len(conn.envelopes) == 1
    assert len(sender.messages) == 1


def test_telegram_group_chat_is_ignored() -> None:
    router, conn, _ = make_router()
    router.register_binding(make_binding(user_id="101", chat_id="101"))
    conn.online.add("instance-1")
    relay, sender = make_telegram_relay(router)
    raw = telegram_payload(
        chat={"id": -100123, "type": "group", "title": "Public"},
    )

    response = relay.handle_update(raw, WEBHOOK_SECRET)

    assert response.status_code == 200
    assert response.accepted is False
    assert response.ignored_reason == "non_private_chat"
    assert conn.envelopes == []
    assert sender.messages == []


def test_telegram_command_mapping_and_plain_text_objective() -> None:
    router, conn, _ = make_router()
    router.register_binding(make_binding(user_id="101", chat_id="101"))
    conn.online.add("instance-1")
    relay, _ = make_telegram_relay(router)
    cases = [
        ("/start", RemoteCommand.START),
        ("/pair", RemoteCommand.START),
        ("/run", RemoteCommand.START),
        ("/status", RemoteCommand.STATUS),
        ("/cancel", RemoteCommand.CANCEL),
        ("fix the failing test", RemoteCommand.START),
    ]
    for index, (text, expected) in enumerate(cases, start=1):
        response = relay.handle_update(telegram_payload(update_id=index, text=text), WEBHOOK_SECRET)
        assert response.status_code == 200
        assert response.accepted is True
        assert conn.envelopes[-1][1].command is expected

    # Plain text is carried only as hashed objective payload, never shell.
    assert len(conn.envelopes) == len(cases)


def test_telegram_start_reference_routes_pairing_claim() -> None:
    router, conn, _ = make_router()
    conn.online.add("instance-1")
    router.register_pairing_challenge("pair-ref", "instance-1")
    relay, sender = make_telegram_relay(router)

    response = relay.handle_update(
        telegram_payload(update_id=7, text="/start pair-ref"), WEBHOOK_SECRET
    )

    assert response.accepted is True
    assert response.outcome is RelayOutcome.DELIVERED
    assert len(conn.pairing) == 1
    assert conn.pairing[0][0] == "instance-1"
    assert conn.envelopes == []
    assert sender.messages


def test_telegram_callback_query_is_only_approval_hint() -> None:
    router, conn, _ = make_router()
    router.register_binding(make_binding(user_id="101", chat_id="101"))
    conn.online.add("instance-1")
    relay, sender = make_telegram_relay(router)
    raw = json.dumps(
        {
            "update_id": 9,
            "callback_query": {
                "id": "cb-1",
                "from": {"id": 101, "first_name": "Owner"},
                "message": {
                    "message_id": 10,
                    "chat": {"id": 101, "type": "private"},
                },
                "data": "approve:run-1",
            },
        }
    ).encode("utf-8")

    response = relay.handle_update(raw, WEBHOOK_SECRET)

    assert response.outcome is RelayOutcome.LOCAL_APPROVAL_REQUIRED
    assert response.result is not None
    assert response.result.status is ResultStatus.LOCAL_APPROVAL_REQUIRED
    assert conn.envelopes == []
    assert sender.messages
    assert "approval required" in sender.messages[0][1].lower()
    assert "approved" not in sender.messages[0][1].lower()


def test_telegram_attachment_reference_enforces_size_and_no_download() -> None:
    router, conn, _ = make_router()
    router.register_binding(make_binding(user_id="101", chat_id="101"))
    conn.online.add("instance-1")
    relay, sender = make_telegram_relay(router, max_file_bytes=100)

    ok = relay.handle_update(
        telegram_payload(
            update_id=11,
            text=None,
            document={
                "file_id": "doc-file-id",
                "file_size": 50,
                "mime_type": "text/plain",
                "file_name": "notes.txt",
            },
        ),
        WEBHOOK_SECRET,
    )
    # message without text key needs explicit removal of text=None accepted path
    assert ok.accepted is True
    assert conn.envelopes[-1][1].command is RemoteCommand.FILE_EXCHANGE
    assert conn.envelopes[-1][1].content_refs[0].startswith("file-")
    assert sender.messages

    too_large = relay.handle_update(
        telegram_payload(
            update_id=12,
            text=None,
            document={"file_id": "big", "file_size": 101, "mime_type": "text/plain"},
        ),
        WEBHOOK_SECRET,
    )
    assert too_large.accepted is False
    assert too_large.ignored_reason == "file_too_large"
    assert len(conn.envelopes) == 1

    voice = relay.handle_update(
        telegram_payload(
            update_id=13,
            text=None,
            voice={"file_id": "voice-file", "file_size": 25, "mime_type": "audio/ogg"},
        ),
        WEBHOOK_SECRET,
    )
    assert voice.accepted is True
    assert conn.envelopes[-1][1].command is RemoteCommand.FILE_EXCHANGE
    assert conn.envelopes[-1][1].content_refs[0].startswith("voice-")


def test_chunk_text_respects_telegram_limit() -> None:
    text = "x" * 9000
    chunks = chunk_text(text)

    assert len(chunks) == 3
    assert all(len(chunk) <= 4096 for chunk in chunks)
    assert "".join(chunks) == text
    with pytest.raises(ValueError):
        chunk_text("x", limit=0)


def test_telegram_responses_never_contain_secrets() -> None:
    router, conn, _ = make_router()
    router.register_binding(make_binding(user_id="101", chat_id="101"))
    conn.online.add("instance-1")
    relay, _ = make_telegram_relay(router)

    response = relay.handle_update(telegram_payload(), WEBHOOK_SECRET)
    dumped = response.model_dump_json()

    assert isinstance(response, TelegramResponse)
    assert SECRET_TOKEN not in dumped
    assert WEBHOOK_SECRET not in dumped


# ------------------------------------------------------------------- discord


def _discord_fixtures() -> tuple[object, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private = Ed25519PrivateKey.generate()
    public_hex = (
        private.public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        .hex()
    )
    return private, public_hex


def _discord_deps() -> tuple[object, str, type, type, type]:
    pytest.importorskip("cryptography")
    from yantra.remote.relay_discord import DiscordRelay, DiscordResponse

    private, public_hex = _discord_fixtures()
    return private, public_hex, DiscordRelay, DiscordResponse, DiscordRelayConfig


def _signed_request(
    private_key: object, payload: dict[str, object], timestamp: int
) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(payload).encode("utf-8")
    signer = private_key
    assert hasattr(signer, "sign")
    signature = signer.sign(str(timestamp).encode("ascii") + raw)  # type: ignore[union-attr]
    headers = {
        "X-Signature-Ed25519": signature.hex(),
        "X-Signature-Timestamp": str(timestamp),
    }
    return raw, headers


def _discord_relay(router: RelayRouter, clock: FakeClock, public_key: str) -> object:
    pytest.importorskip("cryptography")
    from yantra.remote.relay_discord import DiscordRelay

    config = DiscordRelayConfig(
        application_id="app-1",
        public_key=public_key,
        bot_token="discord-secret-token",
    )
    return DiscordRelay(config, router, clock)


def _discord_command_payload(
    *,
    name: str = "run",
    interaction_id: str = "inter-1",
    user_id: str = "discord-user-1",
    channel_id: str = "discord-chat-1",
) -> dict[str, object]:
    return {
        "id": interaction_id,
        "type": 2,
        "channel_id": channel_id,
        "user": {"id": user_id},
        "data": {"name": name, "options": [{"name": "objective", "value": "fix bug"}]},
    }


def _discord_router() -> tuple[RelayRouter, FakeConnections, FakeClock]:
    router, conn, clock = make_router()
    router.register_binding(
        make_binding(
            binding_id="discord-binding",
            channel=RemoteChannel.DISCORD,
            user_id="discord-user-1",
            chat_id="discord-chat-1",
            instance_id="instance-1",
        )
    )
    conn.online.add("instance-1")
    return router, conn, clock


def test_discord_bad_signature_rejected() -> None:
    private, public_hex, _, _, _ = _discord_deps()
    router, conn, clock = _discord_router()
    relay = _discord_relay(router, clock, public_hex)
    payload = _discord_command_payload()
    raw, headers = _signed_request(private, payload, int(NOW.timestamp()))
    headers["X-Signature-Ed25519"] = "00" * 64

    response = relay.handle_interaction(raw, headers)  # type: ignore[attr-defined]

    assert response.status_code == 401
    assert response.reason == "invalid_signature"
    assert conn.envelopes == []

    tampered = raw + b" "
    response2 = relay.handle_interaction(tampered, headers)  # type: ignore[attr-defined]
    assert response2.status_code == 401


def test_discord_stale_timestamp_rejected() -> None:
    private, public_hex, _, _, _ = _discord_deps()
    router, conn, clock = _discord_router()
    relay = _discord_relay(router, clock, public_hex)
    stale = int((NOW - timedelta(minutes=6)).timestamp())
    raw, headers = _signed_request(private, _discord_command_payload(), stale)

    response = relay.handle_interaction(raw, headers)  # type: ignore[attr-defined]

    assert response.status_code == 401
    assert response.reason == "stale_timestamp"
    assert conn.envelopes == []


def test_discord_valid_ping_returns_pong() -> None:
    private, public_hex, _, _, _ = _discord_deps()
    router, _, clock = _discord_router()
    relay = _discord_relay(router, clock, public_hex)
    raw, headers = _signed_request(private, {"type": 1}, int(NOW.timestamp()))

    response = relay.handle_interaction(raw, headers)  # type: ignore[attr-defined]

    assert response.status_code == 200
    assert response.accepted is True
    assert response.body == {"type": 1}


def test_discord_guild_context_refused_without_explicit_scope() -> None:
    private, public_hex, _, _, _ = _discord_deps()
    router, conn, clock = _discord_router()
    relay = _discord_relay(router, clock, public_hex)
    payload = _discord_command_payload()
    payload["guild_id"] = "guild-1"
    payload["member"] = {"user": {"id": "discord-user-1"}}
    raw, headers = _signed_request(private, payload, int(NOW.timestamp()))

    response = relay.handle_interaction(raw, headers)  # type: ignore[attr-defined]

    assert response.status_code == 200
    assert response.accepted is False
    assert response.reason == "guild_context_refused"
    assert response.body["type"] == 4
    assert conn.envelopes == []


def test_discord_button_interaction_is_hint_only() -> None:
    private, public_hex, _, _, _ = _discord_deps()
    router, conn, clock = _discord_router()
    relay = _discord_relay(router, clock, public_hex)
    payload: dict[str, object] = {
        "id": "inter-button-1",
        "type": 3,
        "channel_id": "discord-chat-1",
        "user": {"id": "discord-user-1"},
        "data": {"custom_id": "approve:run-99", "component_type": 2},
    }
    raw, headers = _signed_request(private, payload, int(NOW.timestamp()))

    response = relay.handle_interaction(raw, headers)  # type: ignore[attr-defined]

    assert response.outcome is RelayOutcome.LOCAL_APPROVAL_REQUIRED
    assert response.result is not None
    assert response.result.status is ResultStatus.LOCAL_APPROVAL_REQUIRED
    assert response.body["type"] == 4
    data = response.body["data"]
    assert isinstance(data, dict)
    assert data["flags"] == 64
    assert conn.envelopes == []


def test_discord_run_returns_deferred_ephemeral_ack_with_correlation() -> None:
    private, public_hex, _, _, _ = _discord_deps()
    router, conn, clock = _discord_router()
    relay = _discord_relay(router, clock, public_hex)
    raw, headers = _signed_request(
        private, _discord_command_payload(name="run"), int(NOW.timestamp())
    )

    response = relay.handle_interaction(raw, headers)  # type: ignore[attr-defined]

    assert response.status_code == 200
    assert response.accepted is True
    assert response.outcome is RelayOutcome.DELIVERED
    assert response.body["type"] == 5
    data = response.body["data"]
    assert isinstance(data, dict)
    assert data["flags"] == 64
    assert response.body["correlation_id"] == response.result.correlation_id
    assert len(conn.envelopes) == 1
    assert conn.envelopes[0][1].command is RemoteCommand.START


def test_discord_command_mapping_and_duplicate_interaction() -> None:
    private, public_hex, _, _, _ = _discord_deps()
    router, conn, clock = _discord_router()
    relay = _discord_relay(router, clock, public_hex)
    expected = {
        "pair": RemoteCommand.START,
        "status": RemoteCommand.STATUS,
        "cancel": RemoteCommand.CANCEL,
    }
    for index, (name, command) in enumerate(expected.items(), start=1):
        payload = _discord_command_payload(name=name, interaction_id=f"inter-{index}")
        raw, headers = _signed_request(private, payload, int(NOW.timestamp()))
        response = relay.handle_interaction(raw, headers)  # type: ignore[attr-defined]
        assert response.outcome is RelayOutcome.DELIVERED
        assert conn.envelopes[-1][1].command is command

    duplicate_payload = _discord_command_payload(name="run", interaction_id="inter-dup")
    raw, headers = _signed_request(private, duplicate_payload, int(NOW.timestamp()))
    first = relay.handle_interaction(raw, headers)  # type: ignore[attr-defined]
    second = relay.handle_interaction(raw, headers)  # type: ignore[attr-defined]
    assert first.outcome is RelayOutcome.DELIVERED
    assert second.reason == "duplicate_interaction"
    assert len(conn.envelopes) == len(expected) + 1


def test_discord_responses_never_contain_secrets() -> None:
    private, public_hex, _, _, _ = _discord_deps()
    router, _, clock = _discord_router()
    relay = _discord_relay(router, clock, public_hex)
    raw, headers = _signed_request(
        private, _discord_command_payload(name="status"), int(NOW.timestamp())
    )

    response = relay.handle_interaction(raw, headers)  # type: ignore[attr-defined]
    dumped = json.dumps(response.body)

    assert "discord-secret-token" not in dumped
    assert public_hex not in dumped


# ----------------------------------------------------------------------- app


def _app_deps(
    config: RelayServiceConfig,
    router: RelayRouter,
    telegram: TelegramRelay | None,
    discord: object | None,
) -> object:
    pytest.importorskip("fastapi")
    from yantra.remote.relay_app import create_relay_app

    return create_relay_app(config, router, telegram, discord)  # type: ignore[arg-type]


def test_app_refuses_non_https_public_base_url() -> None:
    pytest.importorskip("fastapi")
    from yantra.remote.relay_app import create_relay_app

    config = RelayServiceConfig.model_construct(public_base_url="http://relay.example")
    router, _, _ = make_router()
    with pytest.raises(ValueError):
        create_relay_app(config, router, None, None)


def test_app_health_and_telegram_webhook_end_to_end() -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    router, conn, _ = make_router()
    router.register_binding(make_binding(user_id="101", chat_id="101"))
    conn.online.add("instance-1")
    telegram, sender = make_telegram_relay(router)
    config = RelayServiceConfig(
        public_base_url="https://relay.example",
        telegram=TelegramRelayConfig(bot_token=SECRET_TOKEN, webhook_secret=WEBHOOK_SECRET),
    )
    app = _app_deps(config, router, telegram, None)
    client = TestClient(app)  # type: ignore[arg-type]

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert health.json()["channels"] == ["telegram"]

    rejected = client.post(
        "/telegram/webhook",
        content=telegram_payload(update_id=21),
        headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
    )
    assert rejected.status_code == 401
    assert conn.envelopes == []

    accepted = client.post(
        "/telegram/webhook",
        content=telegram_payload(update_id=22),
        headers={"X-Telegram-Bot-Api-Secret-Token": WEBHOOK_SECRET},
    )
    assert accepted.status_code == 200
    assert accepted.json()["accepted"] is True
    assert len(conn.envelopes) == 1
    assert len(sender.messages) == 1
    assert SECRET_TOKEN not in accepted.text
    assert WEBHOOK_SECRET not in accepted.text
    assert "telegram-secret" not in health.text


def test_app_discord_interaction_uses_raw_body_and_missing_channel_404() -> None:
    pytest.importorskip("fastapi")
    pytest.importorskip("cryptography")
    from fastapi.testclient import TestClient

    private, public_hex, _, _, _ = _discord_deps()
    router, conn, clock = _discord_router()
    relay = _discord_relay(router, clock, public_hex)
    config = RelayServiceConfig(
        public_base_url="https://relay.example",
        discord=DiscordRelayConfig(
            application_id="app-1", public_key=public_hex, bot_token="discord-secret-token"
        ),
    )
    app = _app_deps(config, router, None, relay)
    client = TestClient(app)  # type: ignore[arg-type]

    # Telegram route is not configured in this app.
    missing = client.post(
        "/telegram/webhook",
        content=telegram_payload(),
        headers={"X-Telegram-Bot-Api-Secret-Token": WEBHOOK_SECRET},
    )
    assert missing.status_code == 404

    raw, headers = _signed_request(
        private, _discord_command_payload(name="run"), int(NOW.timestamp())
    )
    ok = client.post("/discord/interactions", content=raw, headers=headers)
    assert ok.status_code == 200
    assert ok.json()["type"] == 5
    assert ok.json()["data"]["flags"] == 64
    assert len(conn.envelopes) == 1
    assert "discord-secret-token" not in ok.text

    bad = client.post(
        "/discord/interactions",
        content=raw,
        headers={
            "X-Signature-Ed25519": "00" * 64,
            "X-Signature-Timestamp": str(int(NOW.timestamp())),
        },
    )
    assert bad.status_code == 401
    assert len(conn.envelopes) == 1


def test_app_health_contains_no_secrets() -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    router, conn, _ = make_router()
    router.register_binding(make_binding(user_id="101", chat_id="101"))
    conn.online.add("instance-1")
    telegram, _ = make_telegram_relay(router)
    config = RelayServiceConfig(
        public_base_url="https://relay.example",
        telegram=TelegramRelayConfig(bot_token=SECRET_TOKEN, webhook_secret=WEBHOOK_SECRET),
    )
    app = _app_deps(config, router, telegram, None)
    client = TestClient(app)  # type: ignore[arg-type]

    response = client.get("/health")
    assert response.status_code == 200
    assert SECRET_TOKEN not in response.text
    assert WEBHOOK_SECRET not in response.text
    assert "https://relay.example" not in response.text
    assert response.json()["metadata"]["active_bindings"] == 1
