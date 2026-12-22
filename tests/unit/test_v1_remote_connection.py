"""Red-first tests for the outbound relay connection client (spec 21.4-21.7).

All transports are in-memory fakes; no real network is used. Tests that need
Ed25519 keys skip when the optional ``remote`` extra is not installed.
"""

from __future__ import annotations

import ast
import base64
import hashlib
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from yantra.remote.connection import (
    AcceptanceFrame,
    AckFrame,
    AuthFrame,
    ChallengeFrame,
    EnvelopeFrame,
    HeartbeatAckFrame,
    InboundDisposition,
    InstanceIdentity,
    RelayConnection,
    RelayProtocolError,
    RelayQueueOutcome,
    RelaySecurityError,
    RelayState,
    RelayTransport,
    ResultFrame,
    WebsocketsRelayTransport,
    decode_frame,
    encode_frame,
    handshake_signing_bytes,
    verify_handshake_response,
    verify_signature,
)
from yantra.remote.contracts import (
    BindingState,
    DecisionOutcome,
    DeliveryState,
    RelayBinding,
    RemoteChannel,
    RemoteCommand,
    RemoteEnvelope,
    RemoteResult,
    RemoteScope,
    ResultStatus,
)
from yantra.remote.ingress import RemoteIngress, RemoteScopePolicy, ReplayLedger

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
CHANNEL = RemoteChannel.TELEGRAM
CONNECTION_SOURCE = (
    Path(__file__).resolve().parents[2] / "src" / "yantra" / "remote" / "connection.py"
)


class FakeClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


class MemoryKeyStore:
    def __init__(self) -> None:
        self.keys: dict[str, bytes] = {}

    def load(self, instance_id: str) -> bytes | None:
        return self.keys.get(instance_id)

    def save(self, instance_id: str, private_key: bytes) -> None:
        self.keys[instance_id] = private_key

    def delete(self, instance_id: str) -> None:
        self.keys.pop(instance_id, None)


class FakeTransport:
    def __init__(self, inbound: list[bytes] | None = None) -> None:
        self.inbound: deque[bytes] = deque(inbound or [])
        self.sent: list[bytes] = []
        self.closed = False

    async def send(self, data: bytes) -> None:
        self.sent.append(data)

    async def recv(self) -> bytes:
        if not self.inbound:
            raise TimeoutError
        return self.inbound.popleft()

    async def close(self) -> None:
        self.closed = True


def require_crypto() -> None:
    pytest.importorskip("cryptography")


def make_identity(
    instance_id: str = "instance-1",
) -> tuple[InstanceIdentity, MemoryKeyStore]:
    require_crypto()
    keystore = MemoryKeyStore()
    identity = InstanceIdentity.generate(instance_id, keystore)
    return identity, keystore


def make_binding() -> RelayBinding:
    return RelayBinding(
        binding_id="binding-1",
        instance_id="instance-1",
        owner_ref="owner-1",
        channel=CHANNEL,
        user_id="user-1",
        allowed_chat_id="chat-1",
        granted_remote_scopes=frozenset(RemoteScope),
        state=BindingState.ACTIVE,
        created_at=NOW,
    )


def handshake_frames(
    *,
    instance_id: str = "instance-1",
    nonce: str = "nonce-1",
    relay_time: str = "2026-06-01T12:00:00Z",
    accepted: bool = True,
) -> list[bytes]:
    return [
        encode_frame(
            ChallengeFrame(
                nonce=nonce,
                relay_time=relay_time,
                instance_id=instance_id,
            )
        ),
        encode_frame(AcceptanceFrame(accepted=accepted)),
    ]


def make_envelope(
    index: int,
    *,
    issued_at: datetime = NOW,
    expires_at: datetime | None = None,
    sequence: int | None = None,
    command: RemoteCommand = RemoteCommand.START,
) -> tuple[RemoteEnvelope, bytes]:
    body = f"objective {index}".encode()
    envelope = RemoteEnvelope(
        envelope_id=f"env-{index}",
        channel=CHANNEL,
        platform_event_id=f"event-{index}",
        platform_user_id="user-1",
        chat_id="chat-1",
        binding_id="binding-1",
        instance_id="instance-1",
        command=command,
        issued_at=issued_at,
        expires_at=expires_at or (issued_at + timedelta(minutes=5)),
        correlation_id=f"corr-{index}",
        nonce=f"nonce-{index}",
        sequence=index if sequence is None else sequence,
        body_digest=hashlib.sha256(body).hexdigest(),
    )
    return envelope, body


def make_envelope_frame(index: int, cursor: int, **kwargs: object) -> bytes:
    envelope, body = make_envelope(index, **kwargs)
    return encode_frame(
        EnvelopeFrame(
            cursor=cursor,
            envelope=envelope,
            body_b64=base64.b64encode(body).decode("ascii"),
        )
    )


class Harness:
    def __init__(self, **connection_kwargs: object) -> None:
        require_crypto()
        self.clock = FakeClock()
        self.identity, self.keystore = make_identity()
        self.binding = make_binding()
        self.ledger = ReplayLedger(self.clock)
        self.ingress = RemoteIngress(
            "instance-1",
            {self.binding.binding_id: self.binding},
            RemoteScopePolicy(),
            self.ledger,
            self.clock,
            rate_limit_max=1000,
        )
        self.scripted: list[list[bytes]] = []
        self.transports: list[FakeTransport] = []
        self.sleeps: list[float] = []
        self.random_value = 0.5

        async def factory() -> RelayTransport:
            script = self.scripted.pop(0) if self.scripted else []
            transport = FakeTransport(script)
            self.transports.append(transport)
            return transport

        async def fake_sleep(delay: float) -> None:
            self.sleeps.append(delay)

        self.connection = RelayConnection(
            self.identity,
            factory,
            self.ingress,
            self.clock,
            fake_sleep,
            lambda: self.random_value,
            **connection_kwargs,  # type: ignore[arg-type]
        )

    async def connect(self, moves: list[bytes] | None = None) -> FakeTransport:
        self.scripted.append(list(moves) if moves is not None else handshake_frames())
        await self.connection.connect()
        return self.transports[-1]


# ---------------------------------------------------------------------------
# Lazy optional dependencies and URL policy
# ---------------------------------------------------------------------------


def test_connection_module_has_no_top_level_optional_imports() -> None:
    source = CONNECTION_SOURCE.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert imported
    assert not any(name.startswith(("cryptography", "websockets")) for name in imported)


def test_relay_url_requires_wss_and_localhost_ws_only_in_test_mode() -> None:
    assert WebsocketsRelayTransport("wss://relay.example.com/instance")
    with pytest.raises(ValueError):
        WebsocketsRelayTransport("http://relay.example.com/instance")
    with pytest.raises(ValueError):
        WebsocketsRelayTransport("ws://relay.example.com/instance")
    with pytest.raises(ValueError):
        WebsocketsRelayTransport("ws://relay.example.com/instance", allow_insecure_localhost=True)
    with pytest.raises(ValueError):
        WebsocketsRelayTransport("ws://127.0.0.1:8765/instance")
    assert WebsocketsRelayTransport("ws://127.0.0.1:8765/instance", allow_insecure_localhost=True)
    with pytest.raises(ValueError):
        WebsocketsRelayTransport("wss://user:pass@relay.example.com/instance")


# ---------------------------------------------------------------------------
# Instance identity, keystore and rotation
# ---------------------------------------------------------------------------


def test_identity_is_persisted_and_repr_hides_private_key() -> None:
    identity, keystore = make_identity()
    stored = keystore.load("instance-1")
    assert stored is not None and len(stored) == 32
    assert identity.fingerprint == hashlib.sha256(identity.public_key).hexdigest()
    assert stored.hex() not in repr(identity)
    loaded = InstanceIdentity.load("instance-1", keystore)
    assert loaded is not None and loaded.fingerprint == identity.fingerprint
    assert InstanceIdentity.load("instance-missing", keystore) is None
    assert InstanceIdentity.load_or_create("instance-missing", keystore).instance_id == (
        "instance-missing"
    )


def test_rotation_requires_owner_confirmation() -> None:
    identity, keystore = make_identity()
    other, _ = make_identity_for("other")
    with pytest.raises(RelaySecurityError):
        InstanceIdentity.rotate(identity, keystore, owner_confirmed=False)
    assert keystore.load("instance-1") is not None
    new_identity, proof = InstanceIdentity.rotate(identity, keystore, owner_confirmed=True)
    assert new_identity.fingerprint != identity.fingerprint
    assert proof.verify(identity.public_key) is True
    assert proof.verify(new_identity.public_key) is False
    assert proof.verify(other.public_key) is False
    reloaded = InstanceIdentity.load("instance-1", keystore)
    assert reloaded is not None and reloaded.fingerprint == new_identity.fingerprint


def make_identity_for(instance_id: str) -> tuple[InstanceIdentity, MemoryKeyStore]:
    require_crypto()
    keystore = MemoryKeyStore()
    return InstanceIdentity.generate(instance_id, keystore), keystore


# ---------------------------------------------------------------------------
# Handshake
# ---------------------------------------------------------------------------


def test_handshake_signature_verifies_and_fails_with_another_key() -> None:
    harness = Harness()
    transport = _run(harness.connect())
    challenge = ChallengeFrame(
        nonce="nonce-1",
        relay_time="2026-06-01T12:00:00Z",
        instance_id="instance-1",
    )
    auth_raw = transport.sent[0]
    auth = decode_frame(auth_raw)
    assert isinstance(auth, AuthFrame)
    assert auth.resume_from == 0
    assert verify_handshake_response(challenge, auth) is True

    other, _ = make_identity_for("instance-1")
    signing = handshake_signing_bytes(
        instance_id=challenge.instance_id,
        nonce=challenge.nonce,
        relay_time=challenge.relay_time,
        binding_version=auth.binding_version,
    )
    assert verify_signature(other.public_key, signing, bytes.fromhex(auth.signature)) is False
    swapped = auth.model_copy(
        update={"public_key": other.public_key_hex, "fingerprint": other.fingerprint}
    )
    assert verify_handshake_response(challenge, swapped) is False
    wrong_nonce = challenge.model_copy(update={"nonce": "other-nonce"})
    assert verify_handshake_response(wrong_nonce, auth) is False
    assert harness.connection.state is RelayState.ONLINE


def test_handshake_requires_relay_acceptance_and_closes_transport() -> None:
    harness = Harness()
    harness.scripted.append(handshake_frames(accepted=False))
    with pytest.raises(RelaySecurityError):
        _run(harness.connect())
    transport = harness.transports[-1]
    assert transport.closed is True
    assert harness.connection.state is RelayState.DISCONNECTED


def test_handshake_rejects_challenge_for_another_instance() -> None:
    harness = Harness()
    harness.scripted.append(handshake_frames(instance_id="instance-2"))
    with pytest.raises(RelayProtocolError):
        _run(harness.connect())
    assert harness.transports[-1].closed is True
    assert harness.connection.state is RelayState.DISCONNECTED


# ---------------------------------------------------------------------------
# Backoff, heartbeat and offline detection
# ---------------------------------------------------------------------------


def test_backoff_is_bounded_to_1_60_with_jitter_and_increasing() -> None:
    harness = Harness()
    harness.random_value = 0.5
    delays = [harness.connection.backoff_delay(attempt) for attempt in range(8)]
    assert all(1.0 <= delay <= 60.0 for delay in delays)
    assert delays[0] == 1.0
    assert delays[1] > delays[0]
    assert delays[4] > delays[2]
    assert all(delays[i] <= delays[i + 1] for i in range(len(delays) - 1))
    assert harness.connection.backoff_delay(50) <= 60.0

    harness.random_value = 0.0
    assert harness.connection.backoff_delay(6) == 1.0
    harness.random_value = 0.999
    jittered = harness.connection.backoff_delay(6)
    assert 1.0 < jittered <= 60.0
    with pytest.raises(ValueError):
        harness.connection.backoff_delay(-1)


def test_backoff_uses_injected_sleep() -> None:
    harness = Harness()
    harness.random_value = 0.5
    expected = harness.connection.backoff_delay(2)
    delay = _run(harness.connection.wait_before_reconnect(2))
    assert delay == expected
    assert harness.sleeps == [expected]


def test_heartbeat_loss_marks_offline_after_two_missed() -> None:
    harness = Harness()
    transport = _run(harness.connect())
    assert _run(harness.connection.heartbeat_once()) is False
    assert harness.connection.state is RelayState.ONLINE
    assert harness.connection.missed_heartbeats == 1
    assert transport.closed is False
    assert _run(harness.connection.heartbeat_once()) is False
    assert harness.connection.state is RelayState.OFFLINE
    assert harness.connection.missed_heartbeats == 2
    assert transport.closed is True


def test_heartbeat_ack_keeps_connection_online() -> None:
    harness = Harness()
    moves = handshake_frames() + [
        encode_frame(HeartbeatAckFrame(timestamp=NOW.isoformat())),
    ]
    _run(harness.connect(moves))
    assert _run(harness.connection.heartbeat_once()) is True
    assert harness.connection.state is RelayState.ONLINE
    assert harness.connection.missed_heartbeats == 0


# ---------------------------------------------------------------------------
# Bounded outbound queue and safe results
# ---------------------------------------------------------------------------


def make_result(correlation_id: str, safe_text: str = "accepted") -> RemoteResult:
    return RemoteResult(
        correlation_id=correlation_id,
        status=ResultStatus.ACCEPTED,
        safe_text=safe_text,
        delivery_state=DeliveryState.PROVIDER_ACCEPTED,
    )


def test_outbound_queue_overflow_returns_busy() -> None:
    harness = Harness()
    for index in range(64):
        assert (
            harness.connection.enqueue_result(make_result(f"corr-{index}"))
            is RelayQueueOutcome.QUEUED
        )
    assert harness.connection.enqueue_result(make_result("corr-65")) is RelayQueueOutcome.BUSY
    assert harness.connection.outbound_pending == 64

    tight = Harness(max_queue_bytes=64)
    assert tight.connection.enqueue_result(make_result("corr-1")) is RelayQueueOutcome.BUSY


def test_outbound_result_redacts_secrets_and_drops_only_after_ack() -> None:
    harness = Harness()
    secret_result = make_result("corr-1", "token api_key=supersecret and Bearer abc.def.ghi")
    assert harness.connection.enqueue_result(secret_result) is RelayQueueOutcome.QUEUED
    transport = _run(harness.connect())
    assert _run(harness.connection.flush_outbound()) == 1
    assert harness.connection.outbound_pending == 1

    result_frames = [
        frame for raw in transport.sent if isinstance((frame := decode_frame(raw)), ResultFrame)
    ]
    assert len(result_frames) == 1
    sent_result = result_frames[0].result
    assert "supersecret" not in sent_result.safe_text
    assert "abc.def.ghi" not in sent_result.safe_text
    assert "[REDACTED]" in sent_result.safe_text
    assert sent_result.correlation_id == "corr-1"

    assert harness.connection.handle_result_ack("unknown") is False
    assert harness.connection.outbound_pending == 1
    assert harness.connection.handle_result_ack("corr-1") is True
    assert harness.connection.outbound_pending == 0
    assert _run(harness.connection.flush_outbound()) == 0


# ---------------------------------------------------------------------------
# Inbound path, resume cursor and expiry
# ---------------------------------------------------------------------------


def test_resume_from_last_acked_skips_acked_messages() -> None:
    harness = Harness()
    assert harness.connection.last_acked_cursor == 0
    first = harness.connection.process_inbound(make_envelope_frame(1, cursor=1))
    assert first.disposition is InboundDisposition.ACCEPTED
    assert first.decision is not None and first.decision.outcome is DecisionOutcome.ACCEPTED
    second = harness.connection.process_inbound(make_envelope_frame(2, cursor=2))
    assert second.disposition is InboundDisposition.ACCEPTED
    assert harness.connection.last_acked_cursor == 2
    assert harness.connection.inbound_pending == 2

    repeated = harness.connection.process_inbound(make_envelope_frame(2, cursor=2))
    assert repeated.disposition is InboundDisposition.IGNORED
    assert repeated.decision is None
    assert harness.connection.inbound_pending == 2

    transport = _run(harness.connect())
    auth = decode_frame(transport.sent[0])
    assert isinstance(auth, AuthFrame)
    assert auth.resume_from == 2

    item = harness.connection.dequeue_inbound()
    assert item is not None and item.cursor == 1
    assert item.raw_body == b"objective 1"
    # Expired queued commands are not dispatched after reconnect.
    harness.clock.advance(timedelta(minutes=10))
    assert harness.connection.dequeue_inbound() is None


def test_expired_inbound_rejected_via_ingress_and_acked() -> None:
    harness = Harness()
    stale_frame = make_envelope_frame(
        1,
        cursor=5,
        issued_at=NOW - timedelta(minutes=6),
        expires_at=NOW - timedelta(minutes=1),
    )
    transport = _run(harness.connect(handshake_frames() + [stale_frame]))
    outcome = _run(harness.connection.receive_once())
    assert outcome is not None
    assert outcome.disposition is InboundDisposition.REJECTED
    assert outcome.decision is not None
    assert outcome.decision.outcome is DecisionOutcome.REJECTED
    assert outcome.decision.reason == "expired"
    assert harness.connection.inbound_pending == 0
    assert harness.connection.last_acked_cursor == 5
    last = decode_frame(transport.sent[-1])
    assert isinstance(last, AckFrame) and last.cursor == 5


def test_inbound_queue_overflow_returns_busy_without_premature_ack() -> None:
    harness = Harness()
    for index in range(1, 65):
        outcome = harness.connection.process_inbound(make_envelope_frame(index, cursor=index))
        assert outcome.disposition is InboundDisposition.ACCEPTED
    overflow = harness.connection.process_inbound(make_envelope_frame(65, cursor=65))
    assert overflow.disposition is InboundDisposition.BUSY
    assert overflow.decision is not None and overflow.decision.outcome is DecisionOutcome.ACCEPTED
    assert harness.connection.inbound_pending == 64
    assert harness.connection.last_acked_cursor == 64


def test_connection_import_is_lazy_safe() -> None:
    import yantra.remote as remote_package

    assert remote_package.RelayConnection is RelayConnection
    assert remote_package.InstanceIdentity is InstanceIdentity


def _run(awaitable: object) -> object:
    import asyncio

    async def runner() -> object:
        return await awaitable  # type: ignore[misc]

    return asyncio.run(runner())
