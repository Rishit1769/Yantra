"""Host-side outbound authenticated relay connection (spec 21.4, 21.5, 21.7).

The host always dials out over authenticated TLS; it never opens an inbound
listening socket. ``cryptography`` and ``websockets`` are optional ``remote``
extra dependencies imported lazily so ``import yantra.remote`` works without
installing the extra.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Literal, Protocol
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter

from yantra.core.errors import YantraError
from yantra.remote.contracts import (
    BoundedRemoteId,
    DecisionOutcome,
    RemoteEnvelope,
    RemoteResult,
    make_safe_result,
)
from yantra.remote.ingress import RemoteDecision, RemoteIngress
from yantra.security.credentials import CredentialManager, CredentialUnavailableError

MAX_FRAME_BYTES = 256 * 1024
DEFAULT_HEARTBEAT_INTERVAL = 30.0
MISSED_HEARTBEATS_OFFLINE = 2
MIN_BACKOFF_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 60.0
MAX_RELAY_QUEUE_ITEMS = 64
DEFAULT_RELAY_QUEUE_BYTES = 256 * 1024
DEFAULT_RELAY_QUEUE_TTL = timedelta(minutes=5)
DEFAULT_KEYRING_SERVICE = "yantra-remote-instance"
_MAX_BACKOFF_EXPONENT = 30
_MAX_B64_BODY_LENGTH = 128 * 1024

_HEX64 = r"^[0-9a-f]{64}$"
_HEX128 = r"^[0-9a-f]{128}$"
_INSTANCE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
_RELAY_TIME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,63}$")


class RelayConnectionError(YantraError):
    """Base error for outbound relay connection failures."""

    code = "relay_connection_error"


class RelayProtocolError(RelayConnectionError):
    """Malformed, unexpected or unauthenticated relay protocol message."""

    code = "relay_protocol_error"


class RelaySecurityError(RelayConnectionError):
    """Handshake authentication, key storage or key rotation refusal."""

    code = "relay_security_error"


class RelayState(StrEnum):
    """Lifecycle state of the host relay connection."""

    DISCONNECTED = "disconnected"
    ONLINE = "online"
    OFFLINE = "offline"
    CLOSED = "closed"


def _require_aware(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return value


# ---------------------------------------------------------------------------
# Lazy optional dependencies
# ---------------------------------------------------------------------------


def _ed25519_modules() -> tuple[Any, Any, Any]:
    """Lazily import Ed25519 primitives (optional ``remote`` extra)."""

    try:
        ed25519: Any = importlib.import_module("cryptography.hazmat.primitives.asymmetric.ed25519")
        serialization: Any = importlib.import_module("cryptography.hazmat.primitives.serialization")
        exceptions: Any = importlib.import_module("cryptography.exceptions")
    except ImportError as exc:
        raise RelaySecurityError(
            "install the yantra[remote] extra to use remote instance keys"
        ) from exc
    return ed25519, serialization, exceptions


def _websockets_module() -> Any:
    """Lazily import websockets (optional ``remote`` extra)."""

    try:
        return importlib.import_module("websockets")
    except ImportError as exc:
        raise RelayConnectionError(
            "install the yantra[remote] extra to use relay websockets"
        ) from exc


# ---------------------------------------------------------------------------
# Canonical signing bytes and signature verification
# ---------------------------------------------------------------------------


def handshake_signing_bytes(
    *,
    instance_id: str,
    nonce: str,
    relay_time: str,
    binding_version: int,
) -> bytes:
    """Canonical handshake bytes: ``yantra-relay-auth-v1|...`` (spec 21.5)."""

    return f"yantra-relay-auth-v1|{instance_id}|{nonce}|{relay_time}|{binding_version}".encode()


def rotation_signing_bytes(
    *,
    instance_id: str,
    old_fingerprint: str,
    new_fingerprint: str,
    new_public_key: str,
) -> bytes:
    """Canonical key-rotation proof bytes signed by the old instance key."""

    return (
        f"yantra-relay-key-rotation-v1|{instance_id}|{old_fingerprint}|"
        f"{new_fingerprint}|{new_public_key}"
    ).encode()


def public_key_fingerprint(public_key: bytes) -> str:
    """SHA-256 hex fingerprint of a raw Ed25519 public key."""

    return hashlib.sha256(public_key).hexdigest()


def verify_signature(public_key: bytes, data: bytes, signature: bytes) -> bool:
    """Verify an Ed25519 signature; any malformed input verifies false."""

    ed25519, _serialization, exceptions = _ed25519_modules()
    try:
        key = ed25519.Ed25519PublicKey.from_public_bytes(public_key)
    except ValueError:
        return False
    try:
        key.verify(signature, data)
    except exceptions.InvalidSignature:
        return False
    return True


# ---------------------------------------------------------------------------
# Instance keys and keystores
# ---------------------------------------------------------------------------


class KeyStore(Protocol):
    """Persistence boundary for per-instance raw Ed25519 private keys."""

    def load(self, instance_id: str) -> bytes | None: ...

    def save(self, instance_id: str, private_key: bytes) -> None: ...

    def delete(self, instance_id: str) -> None: ...


class CredentialManagerKeyStore:
    """Default ``KeyStore`` backed by the existing keyring credential scheme."""

    def __init__(
        self,
        credential_manager: CredentialManager | None = None,
        *,
        service: str = DEFAULT_KEYRING_SERVICE,
    ) -> None:
        if not service or "/" in service or len(service) > 128:
            raise ValueError("keyring service name must be a bounded non-path value")
        self._manager = credential_manager
        self._service = service

    def _reference(self, instance_id: str) -> str:
        if not _INSTANCE_ID.fullmatch(instance_id) or "/" in instance_id:
            raise ValueError("instance_id must be a bounded identifier")
        return f"keyring://{self._service}/{instance_id}"

    def _credential_manager(self) -> CredentialManager:
        if self._manager is None:
            self._manager = CredentialManager()
        return self._manager

    def load(self, instance_id: str) -> bytes | None:
        reference = self._reference(instance_id)
        try:
            secret = self._credential_manager().resolve(reference)
        except CredentialUnavailableError:
            return None
        try:
            return bytes.fromhex(secret.get_secret_value())
        except ValueError:
            return None

    def save(self, instance_id: str, private_key: bytes) -> None:
        if len(private_key) != 32:
            raise ValueError("Ed25519 private key must be 32 raw bytes")
        reference = self._reference(instance_id)
        self._credential_manager().store(reference, SecretStr(private_key.hex()))

    def delete(self, instance_id: str) -> None:
        self._credential_manager().delete(self._reference(instance_id))


class KeyRotationProof(BaseModel):
    """Proof that the old instance key authorized rotation to a new key."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    instance_id: BoundedRemoteId
    old_fingerprint: str = Field(pattern=_HEX64)
    new_fingerprint: str = Field(pattern=_HEX64)
    new_public_key: str = Field(pattern=_HEX64)
    signature: str = Field(pattern=_HEX128)

    def verify(self, old_public_key: bytes) -> bool:
        """Verify the proof signature and fingerprints against the old public key."""

        if public_key_fingerprint(old_public_key) != self.old_fingerprint:
            return False
        new_public = bytes.fromhex(self.new_public_key)
        if public_key_fingerprint(new_public) != self.new_fingerprint:
            return False
        try:
            signature = bytes.fromhex(self.signature)
        except ValueError:
            return False
        signing = rotation_signing_bytes(
            instance_id=self.instance_id,
            old_fingerprint=self.old_fingerprint,
            new_fingerprint=self.new_fingerprint,
            new_public_key=self.new_public_key,
        )
        return verify_signature(old_public_key, signing, signature)


class InstanceIdentity:
    """Host instance Ed25519 identity; private key persisted via ``KeyStore``.

    The ``__repr__`` never includes private key material.
    """

    __slots__ = ("_fingerprint", "_instance_id", "_private_key", "_public_key")

    def __init__(self, instance_id: str, private_key: bytes, public_key: bytes) -> None:
        if not _INSTANCE_ID.fullmatch(instance_id):
            raise ValueError("instance_id must be a bounded identifier")
        if len(private_key) != 32 or len(public_key) != 32:
            raise ValueError("Ed25519 keys must be 32 raw bytes")
        self._instance_id = instance_id
        self._private_key = private_key
        self._public_key = public_key
        self._fingerprint = public_key_fingerprint(public_key)

    @property
    def instance_id(self) -> str:
        return self._instance_id

    @property
    def public_key(self) -> bytes:
        return self._public_key

    @property
    def public_key_hex(self) -> str:
        return self._public_key.hex()

    @property
    def fingerprint(self) -> str:
        return self._fingerprint

    def __repr__(self) -> str:
        return (
            f"InstanceIdentity(instance_id={self._instance_id!r}, "
            f"fingerprint={self._fingerprint!r})"
        )

    @classmethod
    def generate(cls, instance_id: str, keystore: KeyStore) -> InstanceIdentity:
        """Generate a new Ed25519 key pair and store the private key."""

        if not _INSTANCE_ID.fullmatch(instance_id):
            raise ValueError("instance_id must be a bounded identifier")
        ed25519, serialization, _exceptions = _ed25519_modules()
        private_key = ed25519.Ed25519PrivateKey.generate()
        private_bytes: bytes = private_key.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        public_bytes: bytes = private_key.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        )
        identity = cls(instance_id, private_bytes, public_bytes)
        keystore.save(instance_id, private_bytes)
        return identity

    @classmethod
    def load(cls, instance_id: str, keystore: KeyStore) -> InstanceIdentity | None:
        """Load an existing identity from the keystore, or return ``None``."""

        private_bytes = keystore.load(instance_id)
        if private_bytes is None:
            return None
        if len(private_bytes) != 32:
            raise RelaySecurityError("stored instance private key has an invalid length")
        ed25519, serialization, _exceptions = _ed25519_modules()
        try:
            private_key = ed25519.Ed25519PrivateKey.from_private_bytes(private_bytes)
        except ValueError as exc:
            raise RelaySecurityError("stored instance private key is not a valid key") from exc
        public_bytes: bytes = private_key.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        )
        return cls(instance_id, private_bytes, public_bytes)

    @classmethod
    def load_or_create(cls, instance_id: str, keystore: KeyStore) -> InstanceIdentity:
        existing = cls.load(instance_id, keystore)
        if existing is not None:
            return existing
        return cls.generate(instance_id, keystore)

    def sign(self, data: bytes) -> bytes:
        """Sign bytes with the instance Ed25519 private key."""

        ed25519, _serialization, _exceptions = _ed25519_modules()
        private_key = ed25519.Ed25519PrivateKey.from_private_bytes(self._private_key)
        signature: bytes = private_key.sign(data)
        return signature

    def verify(self, data: bytes, signature: bytes) -> bool:
        return verify_signature(self._public_key, data, signature)

    @classmethod
    def rotate(
        cls,
        old_identity: InstanceIdentity,
        keystore: KeyStore,
        *,
        owner_confirmed: bool,
    ) -> tuple[InstanceIdentity, KeyRotationProof]:
        """Rotate to a new key with an old-key-signed proof.

        Requires explicit owner confirmation; a relay compromise alone cannot
        rotate the host key (spec 21.5).
        """

        if not owner_confirmed:
            raise RelaySecurityError("key rotation requires explicit owner confirmation")
        new_identity = cls.generate(old_identity.instance_id, keystore)
        signing = rotation_signing_bytes(
            instance_id=old_identity.instance_id,
            old_fingerprint=old_identity.fingerprint,
            new_fingerprint=new_identity.fingerprint,
            new_public_key=new_identity.public_key_hex,
        )
        signature = old_identity.sign(signing)
        proof = KeyRotationProof(
            instance_id=old_identity.instance_id,
            old_fingerprint=old_identity.fingerprint,
            new_fingerprint=new_identity.fingerprint,
            new_public_key=new_identity.public_key_hex,
            signature=signature.hex(),
        )
        return new_identity, proof


# ---------------------------------------------------------------------------
# Wire frames
# ---------------------------------------------------------------------------


class ChallengeFrame(BaseModel):
    """Relay-to-host authentication challenge."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["challenge"] = "challenge"
    nonce: BoundedRemoteId
    relay_time: str = Field(min_length=1, max_length=64, pattern=_RELAY_TIME.pattern)
    instance_id: BoundedRemoteId


class AuthFrame(BaseModel):
    """Host signature response to a relay challenge."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["auth"] = "auth"
    instance_id: BoundedRemoteId
    public_key: str = Field(pattern=_HEX64)
    fingerprint: str = Field(pattern=_HEX64)
    binding_version: int = Field(ge=1, le=2_147_483_647)
    signature: str = Field(pattern=_HEX128)
    resume_from: int = Field(default=0, ge=0, le=2**63 - 1)


class AcceptanceFrame(BaseModel):
    """Relay acceptance required before any traffic."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["accepted"] = "accepted"
    accepted: bool
    cursor: int | None = Field(default=None, ge=0, le=2**63 - 1)
    reason: str | None = Field(default=None, max_length=128)


class HeartbeatFrame(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["heartbeat"] = "heartbeat"
    timestamp: str = Field(min_length=1, max_length=64)


class HeartbeatAckFrame(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["heartbeat_ack"] = "heartbeat_ack"
    timestamp: str = Field(min_length=1, max_length=64)


class EnvelopeFrame(BaseModel):
    """Inbound remote envelope delivery with a monotonic relay cursor."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["envelope"] = "envelope"
    cursor: int = Field(ge=0, le=2**63 - 1)
    envelope: RemoteEnvelope
    body_b64: str = Field(max_length=_MAX_B64_BODY_LENGTH)


class AckFrame(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["ack"] = "ack"
    cursor: int = Field(ge=0, le=2**63 - 1)


class BusyFrame(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["busy"] = "busy"
    reason: str = Field(default="busy", min_length=1, max_length=64)


class ResultFrame(BaseModel):
    """Outbound safe result; only ``RemoteResult`` fields are transmitted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["result"] = "result"
    result: RemoteResult


class ResultAckFrame(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["result_ack"] = "result_ack"
    correlation_id: BoundedRemoteId


WireFrame = Annotated[
    ChallengeFrame
    | AuthFrame
    | AcceptanceFrame
    | HeartbeatFrame
    | HeartbeatAckFrame
    | EnvelopeFrame
    | AckFrame
    | BusyFrame
    | ResultFrame
    | ResultAckFrame,
    Field(discriminator="type"),
]

_WIRE_ADAPTER: TypeAdapter[WireFrame] = TypeAdapter(WireFrame)


def encode_frame(frame: WireFrame) -> bytes:
    """Encode one wire frame as UTF-8 JSON bytes."""

    return frame.model_dump_json().encode("utf-8")


def decode_frame(data: bytes) -> WireFrame:
    """Decode and validate one wire frame."""

    try:
        return _WIRE_ADAPTER.validate_json(data)
    except Exception as exc:
        raise RelayProtocolError("invalid relay protocol frame") from exc


def verify_handshake_response(challenge: ChallengeFrame, response: AuthFrame) -> bool:
    """Relay-side verification of the host handshake response."""

    if response.instance_id != challenge.instance_id:
        return False
    try:
        public_key = bytes.fromhex(response.public_key)
        signature = bytes.fromhex(response.signature)
    except ValueError:
        return False
    if public_key_fingerprint(public_key) != response.fingerprint:
        return False
    signing = handshake_signing_bytes(
        instance_id=challenge.instance_id,
        nonce=challenge.nonce,
        relay_time=challenge.relay_time,
        binding_version=response.binding_version,
    )
    return verify_signature(public_key, signing, signature)


# ---------------------------------------------------------------------------
# Transport boundary
# ---------------------------------------------------------------------------


class RelayTransport(Protocol):
    """Bidirectional authenticated byte-frame transport."""

    async def send(self, data: bytes) -> None: ...

    async def recv(self) -> bytes: ...

    async def close(self) -> None: ...


def _validate_relay_url(url: str, *, allow_insecure_localhost: bool) -> None:
    parsed = urlsplit(url)
    if parsed.scheme not in {"wss", "ws"}:
        raise ValueError("relay url must use wss://")
    if not parsed.hostname:
        raise ValueError("relay url must include a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("relay url must not contain credentials")
    if parsed.scheme == "ws" and (not allow_insecure_localhost or parsed.hostname != "127.0.0.1"):
        raise ValueError("ws:// relay url is only allowed for 127.0.0.1 in test mode")


class WebsocketsRelayTransport:
    """Default outbound-only WebSocket transport for the relay endpoint."""

    def __init__(
        self,
        url: str,
        *,
        allow_insecure_localhost: bool = False,
        max_frame_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        if max_frame_bytes < 1 or max_frame_bytes > MAX_FRAME_BYTES:
            raise ValueError("max_frame_bytes must be between 1 and 256 KiB")
        _validate_relay_url(url, allow_insecure_localhost=allow_insecure_localhost)
        self._url = url
        self._max_frame_bytes = max_frame_bytes
        self._connection: Any = None

    @classmethod
    async def connect(
        cls,
        url: str,
        *,
        allow_insecure_localhost: bool = False,
        max_frame_bytes: int = MAX_FRAME_BYTES,
    ) -> WebsocketsRelayTransport:
        """Open an outbound WebSocket connection to the relay."""

        transport = cls(
            url,
            allow_insecure_localhost=allow_insecure_localhost,
            max_frame_bytes=max_frame_bytes,
        )
        websockets = _websockets_module()
        try:
            transport._connection = await websockets.connect(
                url,
                max_size=max_frame_bytes,
                open_timeout=10.0,
            )
        except Exception as exc:
            raise RelayConnectionError("relay websocket connection failed") from exc
        return transport

    async def send(self, data: bytes) -> None:
        if self._connection is None:
            raise RelayConnectionError("relay websocket transport is not connected")
        if len(data) > self._max_frame_bytes:
            raise RelayProtocolError("relay frame exceeds maximum frame size")
        try:
            await self._connection.send(data)
        except Exception as exc:
            raise RelayConnectionError("relay websocket send failed") from exc

    async def recv(self) -> bytes:
        if self._connection is None:
            raise RelayConnectionError("relay websocket transport is not connected")
        try:
            message: Any = await self._connection.recv()
        except TimeoutError:
            raise
        except Exception as exc:
            raise RelayConnectionError("relay websocket receive failed") from exc
        data = message.encode("utf-8") if isinstance(message, str) else bytes(message)
        if len(data) > self._max_frame_bytes:
            raise RelayProtocolError("relay frame exceeds maximum frame size")
        return data

    async def close(self) -> None:
        connection = self._connection
        self._connection = None
        if connection is not None:
            try:
                await connection.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Connection queues and decisions
# ---------------------------------------------------------------------------


class RelayQueueOutcome(StrEnum):
    """Bounded queue outcome for outbound results."""

    QUEUED = "queued"
    BUSY = "busy"


class InboundDisposition(StrEnum):
    """Host disposition for one inbound relay message."""

    ACCEPTED = "accepted"
    LOCAL_APPROVAL_REQUIRED = "local_approval_required"
    REJECTED = "rejected"
    DUPLICATE = "duplicate"
    BUSY = "busy"
    IGNORED = "ignored"


class InboundOutcome(BaseModel):
    """Result of processing one inbound relay frame."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    disposition: InboundDisposition
    cursor: int = Field(ge=0, le=2**63 - 1)
    decision: RemoteDecision | None = None


@dataclass(slots=True, frozen=True)
class InboundQueueItem:
    """Host-executable accepted remote request awaiting local dispatch."""

    decision: RemoteDecision
    raw_body: bytes
    cursor: int
    expires_at: datetime


@dataclass(slots=True)
class _InboundItem:
    delivery: InboundQueueItem
    size_bytes: int


@dataclass(slots=True)
class _OutboundItem:
    result: RemoteResult
    payload: bytes
    expires_at: datetime
    sent: bool = False


class RelayConnection:
    """Outbound relay client with handshake, heartbeats, backoff and queues.

    ``transport_factory`` returns a connected transport supporting the relay
    frame protocol. Queues are bounded to 64 items and a byte cap; overflow
    returns ``busy`` instead of buffering without limit. Every inbound envelope
    passes through ``RemoteIngress.accept`` before it can be dispatched, and
    outbound results are dropped only after the relay acknowledges them.
    """

    def __init__(
        self,
        identity: InstanceIdentity,
        transport_factory: Callable[[], Awaitable[RelayTransport]],
        ingress: RemoteIngress,
        clock: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]],
        random: Callable[[], float],
        *,
        heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL,
        heartbeat_timeout: float | None = None,
        binding_version: int = 1,
        max_queue_items: int = MAX_RELAY_QUEUE_ITEMS,
        max_queue_bytes: int = DEFAULT_RELAY_QUEUE_BYTES,
        queue_ttl: timedelta = DEFAULT_RELAY_QUEUE_TTL,
        max_frame_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        if heartbeat_interval <= 0:
            raise ValueError("heartbeat_interval must be positive")
        if binding_version < 1 or binding_version > 2_147_483_647:
            raise ValueError("binding_version must be a positive 32-bit integer")
        if max_queue_items < 1 or max_queue_items > MAX_RELAY_QUEUE_ITEMS:
            raise ValueError("max_queue_items must be between 1 and 64")
        if max_queue_bytes < 1:
            raise ValueError("max_queue_bytes must be positive")
        if queue_ttl <= timedelta(0):
            raise ValueError("queue_ttl must be positive")
        if max_frame_bytes < 1 or max_frame_bytes > MAX_FRAME_BYTES:
            raise ValueError("max_frame_bytes must be between 1 and 256 KiB")
        self._identity = identity
        self._transport_factory = transport_factory
        self._ingress = ingress
        self._clock = clock
        self._sleep = sleep
        self._random = random
        self._heartbeat_interval = heartbeat_interval
        self._heartbeat_timeout = (
            heartbeat_interval if heartbeat_timeout is None else heartbeat_timeout
        )
        if self._heartbeat_timeout <= 0:
            raise ValueError("heartbeat_timeout must be positive")
        self._binding_version = binding_version
        self._max_queue_items = max_queue_items
        self._max_queue_bytes = max_queue_bytes
        self._queue_ttl = queue_ttl
        self._max_frame_bytes = max_frame_bytes
        self._state = RelayState.DISCONNECTED
        self._transport: RelayTransport | None = None
        self._missed_heartbeats = 0
        self._last_acked_cursor = 0
        self._inbound: list[_InboundItem] = []
        self._inbound_bytes = 0
        self._outbound: list[_OutboundItem] = []
        self._outbound_bytes = 0

    # ---------------------------------------------------------------- properties
    @property
    def state(self) -> RelayState:
        return self._state

    @property
    def online(self) -> bool:
        return self._state is RelayState.ONLINE

    @property
    def missed_heartbeats(self) -> int:
        return self._missed_heartbeats

    @property
    def last_acked_cursor(self) -> int:
        return self._last_acked_cursor

    @property
    def inbound_pending(self) -> int:
        return len(self._inbound)

    @property
    def outbound_pending(self) -> int:
        return len(self._outbound)

    def _now(self) -> datetime:
        return _require_aware(self._clock(), "clock")

    # ------------------------------------------------------------------ handshake
    async def connect(self) -> AuthFrame:
        """Open a transport, authenticate the instance and await acceptance."""

        transport = await self._transport_factory()
        try:
            challenge_frame = await self._recv_frame(transport)
            if not isinstance(challenge_frame, ChallengeFrame):
                raise RelayProtocolError("expected relay challenge frame")
            if challenge_frame.instance_id != self._identity.instance_id:
                raise RelayProtocolError("relay challenge instance mismatch")
            signing = handshake_signing_bytes(
                instance_id=challenge_frame.instance_id,
                nonce=challenge_frame.nonce,
                relay_time=challenge_frame.relay_time,
                binding_version=self._binding_version,
            )
            signature = self._identity.sign(signing)
            auth = AuthFrame(
                instance_id=self._identity.instance_id,
                public_key=self._identity.public_key_hex,
                fingerprint=self._identity.fingerprint,
                binding_version=self._binding_version,
                signature=signature.hex(),
                resume_from=self._last_acked_cursor,
            )
            await transport.send(encode_frame(auth))
            acceptance = await self._recv_frame(transport)
            if not isinstance(acceptance, AcceptanceFrame):
                raise RelayProtocolError("expected relay acceptance frame")
            if not acceptance.accepted:
                raise RelaySecurityError("relay rejected the instance handshake")
        except BaseException:
            await transport.close()
            raise
        self._transport = transport
        self._state = RelayState.ONLINE
        self._missed_heartbeats = 0
        return auth

    async def _recv_frame(self, transport: RelayTransport) -> WireFrame:
        raw = await transport.recv()
        if len(raw) > self._max_frame_bytes:
            raise RelayProtocolError("relay frame exceeds maximum frame size")
        return decode_frame(raw)

    # --------------------------------------------------------------- backoff/sleep
    def backoff_delay(self, attempt: int) -> float:
        """Exponential backoff with jitter bounded to [1, 60] seconds."""

        if attempt < 0:
            raise ValueError("attempt must be non-negative")
        exponent = min(attempt, _MAX_BACKOFF_EXPONENT)
        cap = min(MAX_BACKOFF_SECONDS, MIN_BACKOFF_SECONDS * float(2**exponent))
        if cap <= MIN_BACKOFF_SECONDS:
            return MIN_BACKOFF_SECONDS
        jitter = self._random()
        jitter = min(1.0, max(0.0, jitter))
        return MIN_BACKOFF_SECONDS + jitter * (cap - MIN_BACKOFF_SECONDS)

    async def wait_before_reconnect(self, attempt: int) -> float:
        """Sleep for the jittered backoff delay and return it."""

        delay = self.backoff_delay(attempt)
        await self._sleep(delay)
        return delay

    # ---------------------------------------------------------------- heartbeat
    async def heartbeat_once(self) -> bool:
        """Send one heartbeat and await its ack; two misses mark offline."""

        if self._state is not RelayState.ONLINE or self._transport is None:
            return False
        transport = self._transport
        frame = HeartbeatFrame(timestamp=self._now().isoformat())
        await transport.send(encode_frame(frame))
        try:
            received = await asyncio.wait_for(
                self._recv_frame(transport),
                timeout=self._heartbeat_timeout,
            )
        except TimeoutError:
            return await self._record_missed_heartbeat()
        except RelayConnectionError:
            return await self._record_missed_heartbeat()
        if isinstance(received, HeartbeatAckFrame):
            self._missed_heartbeats = 0
            return True
        return await self._record_missed_heartbeat()

    async def _record_missed_heartbeat(self) -> bool:
        self._missed_heartbeats += 1
        if self._missed_heartbeats >= MISSED_HEARTBEATS_OFFLINE:
            await self._mark_offline()
        return False

    async def _mark_offline(self) -> None:
        self._state = RelayState.OFFLINE
        transport = self._transport
        self._transport = None
        if transport is not None:
            try:
                await transport.close()
            except Exception:
                pass

    async def close(self) -> None:
        self._state = RelayState.CLOSED
        transport = self._transport
        self._transport = None
        if transport is not None:
            await transport.close()

    # ------------------------------------------------------------ inbound path
    async def receive_once(self) -> InboundOutcome | None:
        """Receive and route one relay frame; returns envelope outcomes only."""

        if self._state is not RelayState.ONLINE or self._transport is None:
            return None
        frame = await self._recv_frame(self._transport)
        if isinstance(frame, EnvelopeFrame):
            outcome = self.process_inbound_frame(frame)
            await self._send_ack(outcome)
            return outcome
        if isinstance(frame, ResultAckFrame):
            self.handle_result_ack(frame.correlation_id)
            return None
        if isinstance(frame, HeartbeatAckFrame):
            self._missed_heartbeats = 0
            return None
        if isinstance(frame, HeartbeatFrame):
            await self._transport.send(encode_frame(HeartbeatAckFrame(timestamp=frame.timestamp)))
            return None
        raise RelayProtocolError("unexpected relay frame after handshake")

    def process_inbound(self, raw: bytes) -> InboundOutcome:
        """Decode and process one inbound envelope frame."""

        if len(raw) > self._max_frame_bytes:
            raise RelayProtocolError("relay frame exceeds maximum frame size")
        frame = decode_frame(raw)
        if not isinstance(frame, EnvelopeFrame):
            raise RelayProtocolError("expected envelope frame")
        return self.process_inbound_frame(frame)

    def process_inbound_frame(self, frame: EnvelopeFrame) -> InboundOutcome:
        """Validate through ingress, bound the queue and advance the cursor."""

        cursor = frame.cursor
        if cursor <= self._last_acked_cursor:
            return InboundOutcome(disposition=InboundDisposition.IGNORED, cursor=cursor)
        try:
            raw_body = base64.b64decode(frame.body_b64.encode("ascii"), validate=True)
        except Exception as exc:
            raise RelayProtocolError("invalid envelope body encoding") from exc
        decision = self._ingress.accept(frame.envelope, raw_body)
        if decision.outcome is DecisionOutcome.ACCEPTED:
            now = self._now()
            self._purge_inbound(now)
            size_bytes = len(raw_body) + len(decision.result.safe_text.encode("utf-8"))
            if (
                size_bytes > self._max_queue_bytes
                or len(self._inbound) >= self._max_queue_items
                or self._inbound_bytes + size_bytes > self._max_queue_bytes
            ):
                return InboundOutcome(
                    disposition=InboundDisposition.BUSY,
                    cursor=cursor,
                    decision=decision,
                )
            item = InboundQueueItem(
                decision=decision,
                raw_body=raw_body,
                cursor=cursor,
                expires_at=frame.envelope.expires_at,
            )
            self._inbound.append(_InboundItem(delivery=item, size_bytes=size_bytes))
            self._inbound_bytes += size_bytes
            self._last_acked_cursor = cursor
            return InboundOutcome(
                disposition=InboundDisposition.ACCEPTED,
                cursor=cursor,
                decision=decision,
            )
        self._last_acked_cursor = cursor
        if decision.outcome is DecisionOutcome.LOCAL_APPROVAL_REQUIRED:
            return InboundOutcome(
                disposition=InboundDisposition.LOCAL_APPROVAL_REQUIRED,
                cursor=cursor,
                decision=decision,
            )
        if decision.outcome is DecisionOutcome.DUPLICATE:
            return InboundOutcome(
                disposition=InboundDisposition.DUPLICATE,
                cursor=cursor,
                decision=decision,
            )
        return InboundOutcome(
            disposition=InboundDisposition.REJECTED,
            cursor=cursor,
            decision=decision,
        )

    async def _send_ack(self, outcome: InboundOutcome) -> None:
        transport = self._transport
        if transport is None or self._state is not RelayState.ONLINE:
            return
        if outcome.disposition is InboundDisposition.IGNORED:
            return
        if outcome.disposition is InboundDisposition.BUSY:
            await transport.send(encode_frame(BusyFrame()))
            return
        await transport.send(encode_frame(AckFrame(cursor=outcome.cursor)))

    def _purge_inbound(self, now: datetime) -> None:
        kept: list[_InboundItem] = []
        for item in self._inbound:
            if item.delivery.expires_at <= now:
                self._inbound_bytes -= item.size_bytes
            else:
                kept.append(item)
        self._inbound = kept

    def dequeue_inbound(self) -> InboundQueueItem | None:
        """Pop the oldest unexpired accepted request; expired items are dropped."""

        now = self._now()
        while self._inbound:
            item = self._inbound.pop(0)
            self._inbound_bytes -= item.size_bytes
            if item.delivery.expires_at > now:
                return item.delivery
        return None

    # ------------------------------------------------------------ outbound path
    def enqueue_result(self, result: RemoteResult) -> RelayQueueOutcome:
        """Queue one sanitized outbound result within the bounded byte cap."""

        sanitized = self._sanitize_result(result)
        payload = encode_frame(ResultFrame(result=sanitized))
        if len(payload) > self._max_frame_bytes or len(payload) > self._max_queue_bytes:
            return RelayQueueOutcome.BUSY
        now = self._now()
        self._purge_outbound(now)
        if (
            len(self._outbound) >= self._max_queue_items
            or self._outbound_bytes + len(payload) > self._max_queue_bytes
        ):
            return RelayQueueOutcome.BUSY
        self._outbound.append(
            _OutboundItem(
                result=sanitized,
                payload=payload,
                expires_at=now + self._queue_ttl,
            )
        )
        self._outbound_bytes += len(payload)
        return RelayQueueOutcome.QUEUED

    @staticmethod
    def _sanitize_result(result: RemoteResult) -> RemoteResult:
        """Redact secret patterns before any outbound result transmission."""

        safe_text = make_safe_result(result.safe_text)
        approval_preview = (
            None if result.approval_preview is None else make_safe_result(result.approval_preview)
        )
        if safe_text == result.safe_text and approval_preview == result.approval_preview:
            return result
        return result.model_copy(
            update={
                "safe_text": safe_text,
                "approval_preview": approval_preview,
            }
        )

    def _purge_outbound(self, now: datetime) -> None:
        kept: list[_OutboundItem] = []
        for item in self._outbound:
            if item.expires_at <= now:
                self._outbound_bytes -= len(item.payload)
            else:
                kept.append(item)
        self._outbound = kept

    async def flush_outbound(self) -> int:
        """Transmit unsent queued results; they stay queued until acknowledged."""

        if self._state is not RelayState.ONLINE or self._transport is None:
            return 0
        transport = self._transport
        self._purge_outbound(self._now())
        sent = 0
        for item in self._outbound:
            if item.sent:
                continue
            try:
                await transport.send(item.payload)
            except Exception:
                await self._mark_offline()
                break
            item.sent = True
            sent += 1
        return sent

    def handle_result_ack(self, correlation_id: str) -> bool:
        """Drop an outbound result only after the relay acknowledges it."""

        for index, item in enumerate(self._outbound):
            if item.result.correlation_id == correlation_id:
                removed = self._outbound.pop(index)
                self._outbound_bytes -= len(removed.payload)
                return True
        return False


__all__ = [
    "DEFAULT_HEARTBEAT_INTERVAL",
    "DEFAULT_KEYRING_SERVICE",
    "DEFAULT_RELAY_QUEUE_BYTES",
    "DEFAULT_RELAY_QUEUE_TTL",
    "MAX_BACKOFF_SECONDS",
    "MAX_FRAME_BYTES",
    "MAX_RELAY_QUEUE_ITEMS",
    "MIN_BACKOFF_SECONDS",
    "MISSED_HEARTBEATS_OFFLINE",
    "AckFrame",
    "AcceptanceFrame",
    "AuthFrame",
    "BusyFrame",
    "ChallengeFrame",
    "CredentialManagerKeyStore",
    "EnvelopeFrame",
    "HeartbeatAckFrame",
    "HeartbeatFrame",
    "InboundDisposition",
    "InboundOutcome",
    "InboundQueueItem",
    "InstanceIdentity",
    "KeyRotationProof",
    "KeyStore",
    "RelayConnection",
    "RelayConnectionError",
    "RelayProtocolError",
    "RelayQueueOutcome",
    "RelaySecurityError",
    "RelayState",
    "RelayTransport",
    "ResultAckFrame",
    "ResultFrame",
    "WebsocketsRelayTransport",
    "WireFrame",
    "decode_frame",
    "encode_frame",
    "handshake_signing_bytes",
    "public_key_fingerprint",
    "rotation_signing_bytes",
    "verify_handshake_response",
    "verify_signature",
]
