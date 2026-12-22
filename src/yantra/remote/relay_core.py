"""Relay service core: instance routing, bounded queues and minimal metadata.

Implements the optional relay side of spec 21.6, 21.6.1, 21.7 and 22.3 without
importing FastAPI or provider cryptography so the core can be used without the
optional ``relay`` extra. Bot tokens and signing secrets are ``SecretStr``
values and are never logged, serialized into results or stored in routing
metadata.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from yantra.remote.contracts import (
    MAX_CONTENT_REFS,
    BindingState,
    BoundedRemoteId,
    DeliveryState,
    RelayBinding,
    RemoteChannel,
    RemoteCommand,
    RemoteEnvelope,
    RemoteResult,
    ResultStatus,
    make_safe_result,
)

MAX_ENVELOPE_TTL = timedelta(minutes=15)
DEFAULT_DEDUPE_TTL = timedelta(minutes=15)
MAX_DEDUPE_ENTRIES = 10_000
MAX_QUEUE_ITEMS = 64
MAX_QUEUE_TTL_SECONDS = 86_400.0
MAX_PAIRING_TTL = timedelta(minutes=10)
MAX_CHALLENGE_REFS = 10_000
MAX_RELAY_BODY_BYTES = 64 * 1024
_HINT_COMMANDS = frozenset({RemoteCommand.APPROVAL_REQUEST_HINT, RemoteCommand.DENY_HINT})


class TelegramRelayConfig(BaseModel):
    """Server-side Telegram bot configuration (tokens are secret values)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    bot_token: SecretStr = Field(min_length=1)
    webhook_secret: SecretStr = Field(min_length=1)
    max_file_bytes: int = Field(default=20 * 1024 * 1024, ge=1, le=100 * 1024 * 1024)


class DiscordRelayConfig(BaseModel):
    """Server-side Discord application configuration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    application_id: BoundedRemoteId
    public_key: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    bot_token: SecretStr = Field(min_length=1)
    allowed_guild_ids: frozenset[BoundedRemoteId] = frozenset()


def _validate_public_base_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("public_base_url must be an https URL with a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("public_base_url must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("public_base_url must not contain query or fragment")
    return value


class RelayServiceConfig(BaseModel):
    """Relay deployment configuration; requires an https public base URL."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_base_url: str = Field(min_length=8, max_length=512)
    telegram: TelegramRelayConfig | None = None
    discord: DiscordRelayConfig | None = None

    @field_validator("public_base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        return _validate_public_base_url(value)


class RelayOwnerSettings(BaseModel):
    """Per-owner relay routing settings.

    Offline queueing is disabled by default; a positive ``queue_ttl_seconds``
    enables the bounded per-instance queue for that owner's bindings.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    queue_ttl_seconds: float = Field(default=0.0, ge=0.0, le=MAX_QUEUE_TTL_SECONDS)


class RelayOutcome(StrEnum):
    """Result of routing one normalized provider event."""

    DELIVERED = "delivered"
    QUEUED = "queued"
    DUPLICATE = "duplicate"
    REJECTED = "rejected"
    UNAVAILABLE = "unavailable"
    LOCAL_APPROVAL_REQUIRED = "local_approval_required"


class RelayDispatch(BaseModel):
    """Outcome of one relay operation with a bounded, safe result."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    outcome: RelayOutcome
    reason: str = Field(min_length=1, max_length=64)
    result: RemoteResult


class RelayEvent(BaseModel):
    """Normalized provider event handed to the relay router by an adapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    channel: RemoteChannel
    platform_event_id: BoundedRemoteId
    platform_user_id: BoundedRemoteId
    chat_id: BoundedRemoteId
    command: RemoteCommand
    content_refs: tuple[BoundedRemoteId, ...] = Field(default=(), max_length=MAX_CONTENT_REFS)
    payload: str = Field(default="", max_length=4096)
    session_ref: BoundedRemoteId | None = None


@dataclass(frozen=True, slots=True)
class PairingClaimNotice:
    """Pairing claim routed to the instance that owns the challenge reference.

    ``code`` is excluded from ``repr`` so it never appears in logs.
    """

    channel: RemoteChannel
    challenge_ref: str
    platform_user_id: str
    chat_id: str
    code: str | None = field(default=None, repr=False)
    received_at: datetime | None = None


class InstanceConnections(Protocol):
    """Live host-instance registry and outbound delivery boundary."""

    def is_online(self, instance_id: str) -> bool: ...

    def deliver(self, instance_id: str, envelope: RemoteEnvelope) -> RemoteResult: ...

    def deliver_pairing_claim(
        self, instance_id: str, notice: PairingClaimNotice
    ) -> RemoteResult: ...


@dataclass(frozen=True, slots=True)
class _QueuedEnvelope:
    envelope: RemoteEnvelope
    expires_at: datetime


def _require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("clock must return timezone-aware datetimes")
    return value


def _result(
    correlation_id: str,
    status: ResultStatus,
    text: str,
    delivery_state: DeliveryState,
) -> RemoteResult:
    return RemoteResult(
        correlation_id=correlation_id,
        status=status,
        safe_text=make_safe_result(text),
        delivery_state=delivery_state,
    )


class RelayRouter:
    """Routes normalized provider events to explicitly selected host instances.

    The router stores only minimal routing metadata: active/revoked bindings,
    one selected instance per owner, pairing challenge-owner references,
    bounded event deduplication records and optional bounded queues. It never
    stores provider credentials or task history.
    """

    def __init__(
        self,
        connections: InstanceConnections,
        clock: Callable[[], datetime],
        *,
        owner_settings: Mapping[str, RelayOwnerSettings] | None = None,
        dedupe_ttl: timedelta = DEFAULT_DEDUPE_TTL,
        max_dedupe_entries: int = MAX_DEDUPE_ENTRIES,
        max_queue_items: int = MAX_QUEUE_ITEMS,
        rng: Callable[[int], bytes] | None = None,
    ) -> None:
        if dedupe_ttl <= timedelta(0):
            raise ValueError("dedupe_ttl must be positive")
        if max_dedupe_entries < 1 or max_dedupe_entries > MAX_DEDUPE_ENTRIES:
            raise ValueError("max_dedupe_entries must be between 1 and 10000")
        if max_queue_items < 1 or max_queue_items > MAX_QUEUE_ITEMS:
            raise ValueError("max_queue_items must be between 1 and 64")
        self._connections = connections
        self._clock = clock
        self._owner_settings: dict[str, RelayOwnerSettings] = {
            owner: settings for owner, settings in (owner_settings or {}).items()
        }
        self._dedupe_ttl = dedupe_ttl
        self._max_dedupe = max_dedupe_entries
        self._max_queue_items = max_queue_items
        self._rng = rng or secrets.token_bytes
        self._bindings: dict[str, RelayBinding] = {}
        self._identity_index: dict[tuple[RemoteChannel, str, str], str] = {}
        self._selected: dict[str, str] = {}
        self._dedupe: OrderedDict[str, tuple[datetime, RemoteResult]] = OrderedDict()
        self._sequences: OrderedDict[str, int] = OrderedDict()
        self._queues: dict[str, deque[_QueuedEnvelope]] = {}
        self._pairing_challenges: OrderedDict[str, tuple[str, datetime]] = OrderedDict()

    # ----------------------------------------------------------------- helpers
    def _now(self) -> datetime:
        return _require_aware(self._clock())

    def _new_id(self, prefix: str) -> str:
        return f"{prefix}-{self._rng(16).hex()}"

    def _purge_dedupe(self, now: datetime) -> None:
        expired = [key for key, (expiry, _) in self._dedupe.items() if expiry <= now]
        for key in expired:
            del self._dedupe[key]

    def _queue_ttl_for(self, owner_ref: str) -> float:
        settings = self._owner_settings.get(owner_ref)
        return settings.queue_ttl_seconds if settings is not None else 0.0

    # ------------------------------------------------------------- metadata ops
    def register_binding(self, binding: RelayBinding) -> None:
        """Store an active host-confirmed binding for identity routing."""

        self._bindings[binding.binding_id] = binding
        if binding.state is BindingState.ACTIVE:
            identity = (binding.channel, binding.user_id, binding.allowed_chat_id)
            self._identity_index[identity] = binding.binding_id
            self._selected.setdefault(binding.owner_ref, binding.instance_id)

    def revoke_binding(self, binding_id: str) -> RelayBinding:
        """Revoke a binding; revoked bindings can no longer route."""

        binding = self._bindings.get(binding_id)
        if binding is None:
            raise ValueError("unknown binding_id")
        if binding.state is BindingState.REVOKED:
            return binding
        revoked = binding.model_copy(
            update={"state": BindingState.REVOKED, "revoked_at": self._now()}
        )
        self._bindings[binding_id] = revoked
        identity = (binding.channel, binding.user_id, binding.allowed_chat_id)
        if self._identity_index.get(identity) == binding_id:
            del self._identity_index[identity]
        if not any(
            item.owner_ref == binding.owner_ref and item.state is BindingState.ACTIVE
            for item in self._bindings.values()
        ):
            self._selected.pop(binding.owner_ref, None)
        return revoked

    def get_binding(self, binding_id: str) -> RelayBinding | None:
        return self._bindings.get(binding_id)

    @property
    def bindings(self) -> tuple[RelayBinding, ...]:
        return tuple(self._bindings.values())

    def select_instance(self, owner_ref: str, instance_id: str) -> None:
        """Explicitly select the owner's connected target instance."""

        if not owner_ref or len(owner_ref) > 128 or not instance_id or len(instance_id) > 128:
            raise ValueError("owner_ref and instance_id must be bounded identifiers")
        bound = any(
            binding.owner_ref == owner_ref
            and binding.instance_id == instance_id
            and binding.state is BindingState.ACTIVE
            for binding in self._bindings.values()
        )
        if not bound:
            raise ValueError("instance is not bound to the owner")
        self._selected[owner_ref] = instance_id

    def selected_instance(self, owner_ref: str) -> str | None:
        return self._selected.get(owner_ref)

    def metadata_summary(self) -> dict[str, object]:
        """Bounded metadata overview for health reports (no secrets)."""

        return {
            "bindings": len(self._bindings),
            "active_bindings": sum(
                1 for binding in self._bindings.values() if binding.state is BindingState.ACTIVE
            ),
            "selected_owners": len(self._selected),
            "dedupe_entries": len(self._dedupe),
            "queued_instances": len(self._queues),
            "pairing_challenges": len(self._pairing_challenges),
        }

    # ----------------------------------------------------------- pairing claims
    def register_pairing_challenge(
        self,
        challenge_ref: str,
        instance_id: str,
        *,
        ttl: timedelta = MAX_PAIRING_TTL,
    ) -> None:
        """Record which instance owns an expiring pairing challenge reference."""

        if not challenge_ref or len(challenge_ref) > 128:
            raise ValueError("challenge_ref must be a bounded identifier")
        if not instance_id or len(instance_id) > 128:
            raise ValueError("instance_id must be a bounded identifier")
        if ttl <= timedelta(0) or ttl > MAX_PAIRING_TTL:
            raise ValueError("pairing ttl must be positive and at most 10 minutes")
        now = self._now()
        self._purge_pairing(now)
        self._pairing_challenges[challenge_ref] = (instance_id, now + ttl)
        while len(self._pairing_challenges) > MAX_CHALLENGE_REFS:
            self._pairing_challenges.popitem(last=False)

    def _purge_pairing(self, now: datetime) -> None:
        expired = [key for key, (_, expiry) in self._pairing_challenges.items() if expiry <= now]
        for key in expired:
            del self._pairing_challenges[key]

    def has_pairing_challenge(self, challenge_ref: str) -> bool:
        self._purge_pairing(self._now())
        return challenge_ref in self._pairing_challenges

    def route_pairing_claim(
        self,
        channel: RemoteChannel,
        challenge_ref: str,
        platform_user_id: str,
        chat_id: str,
        *,
        code: str | None = None,
    ) -> RelayDispatch:
        """Route a pairing claim only to the instance owning the challenge."""

        now = self._now()
        self._purge_pairing(now)
        correlation_id = self._new_id("corr")
        owner = self._pairing_challenges.get(challenge_ref)
        if owner is None:
            return RelayDispatch(
                outcome=RelayOutcome.REJECTED,
                reason="unknown_challenge",
                result=_result(
                    correlation_id,
                    ResultStatus.REJECTED,
                    "Remote pairing refused: unknown or expired challenge.",
                    DeliveryState.FAILED,
                ),
            )
        instance_id, expires_at = owner
        if expires_at <= now:
            del self._pairing_challenges[challenge_ref]
            return RelayDispatch(
                outcome=RelayOutcome.REJECTED,
                reason="challenge_expired",
                result=_result(
                    correlation_id,
                    ResultStatus.REJECTED,
                    "Remote pairing refused: challenge expired.",
                    DeliveryState.FAILED,
                ),
            )
        if not self._connections.is_online(instance_id):
            return RelayDispatch(
                outcome=RelayOutcome.UNAVAILABLE,
                reason="instance_offline",
                result=_result(
                    correlation_id,
                    ResultStatus.UNAVAILABLE,
                    "Selected host instance is offline for pairing claim.",
                    DeliveryState.FAILED,
                ),
            )
        notice = PairingClaimNotice(
            channel=channel,
            challenge_ref=challenge_ref,
            platform_user_id=platform_user_id,
            chat_id=chat_id,
            code=code,
            received_at=now,
        )
        result = self._connections.deliver_pairing_claim(instance_id, notice)
        del self._pairing_challenges[challenge_ref]
        return RelayDispatch(
            outcome=RelayOutcome.DELIVERED,
            reason="pairing_claim_delivered",
            result=result,
        )

    # ------------------------------------------------------------------ queues
    def _purge_queue(self, instance_id: str, now: datetime) -> None:
        queue = self._queues.get(instance_id)
        if queue is None:
            return
        while queue and queue[0].expires_at <= now:
            queue.popleft()
        if not queue:
            self._queues.pop(instance_id, None)

    def queue_size(self, instance_id: str) -> int:
        self._purge_queue(instance_id, self._now())
        queue = self._queues.get(instance_id)
        return 0 if queue is None else len(queue)

    def flush_queue(self, instance_id: str) -> int:
        """Deliver non-expired queued envelopes to a reconnected instance.

        Expired entries are discarded and never delivered.
        """

        now = self._now()
        self._purge_queue(instance_id, now)
        if not self._connections.is_online(instance_id):
            return 0
        queue = self._queues.pop(instance_id, None)
        if queue is None:
            return 0
        delivered = 0
        for item in queue:
            if item.expires_at <= now or item.envelope.expires_at <= now:
                continue
            self._connections.deliver(instance_id, item.envelope)
            delivered += 1
        return delivered

    # ----------------------------------------------------------------- dispatch
    def _envelope(
        self,
        event: RelayEvent,
        binding: RelayBinding,
        target_instance: str,
        now: datetime,
    ) -> tuple[RemoteEnvelope, bytes]:
        sequence = self._sequences.get(binding.binding_id, 0) + 1
        self._sequences[binding.binding_id] = sequence
        self._sequences.move_to_end(binding.binding_id)
        while len(self._sequences) > MAX_DEDUPE_ENTRIES:
            self._sequences.popitem(last=False)
        body = json.dumps(
            {
                "channel": event.channel.value,
                "platform_event_id": event.platform_event_id,
                "platform_user_id": event.platform_user_id,
                "chat_id": event.chat_id,
                "command": event.command.value,
                "payload": event.payload,
                "content_refs": list(event.content_refs),
                "session_ref": event.session_ref,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        envelope = RemoteEnvelope(
            envelope_id=self._new_id("env"),
            channel=event.channel,
            platform_event_id=event.platform_event_id,
            platform_user_id=event.platform_user_id,
            chat_id=event.chat_id,
            binding_id=binding.binding_id,
            instance_id=target_instance,
            session_ref=event.session_ref,
            command=event.command,
            content_refs=event.content_refs,
            issued_at=now,
            expires_at=now + MAX_ENVELOPE_TTL,
            correlation_id=self._new_id("corr"),
            nonce=self._new_id("nonce"),
            sequence=sequence,
            body_digest=hashlib.sha256(body).hexdigest(),
        )
        return envelope, body

    def dispatch(self, event: RelayEvent) -> RelayDispatch:
        """Route one normalized provider event and return a bounded result."""

        now = self._now()
        self._purge_dedupe(now)
        dedupe_key = f"{event.channel.value}:{event.platform_event_id}"
        prior = self._dedupe.get(dedupe_key)
        if prior is not None:
            return RelayDispatch(
                outcome=RelayOutcome.DUPLICATE,
                reason="duplicate_event",
                result=prior[1],
            )
        dispatch = self._dispatch_new(event, now)
        self._dedupe[dedupe_key] = (now + self._dedupe_ttl, dispatch.result)
        self._dedupe.move_to_end(dedupe_key)
        while len(self._dedupe) > self._max_dedupe:
            self._dedupe.popitem(last=False)
        return dispatch

    def _dispatch_new(self, event: RelayEvent, now: datetime) -> RelayDispatch:
        correlation_id = self._new_id("corr")
        identity = (event.channel, event.platform_user_id, event.chat_id)
        binding_id = self._identity_index.get(identity)
        if binding_id is None:
            return RelayDispatch(
                outcome=RelayOutcome.REJECTED,
                reason="no_active_binding",
                result=_result(
                    correlation_id,
                    ResultStatus.REJECTED,
                    "Remote request rejected: no active binding for this identity.",
                    DeliveryState.FAILED,
                ),
            )
        binding = self._bindings[binding_id]
        if binding.state is not BindingState.ACTIVE:
            return RelayDispatch(
                outcome=RelayOutcome.REJECTED,
                reason="binding_revoked",
                result=_result(
                    correlation_id,
                    ResultStatus.REJECTED,
                    "Remote request rejected: binding revoked.",
                    DeliveryState.FAILED,
                ),
            )
        if event.command in _HINT_COMMANDS:
            return RelayDispatch(
                outcome=RelayOutcome.LOCAL_APPROVAL_REQUIRED,
                reason="local_approval_required",
                result=_result(
                    correlation_id,
                    ResultStatus.LOCAL_APPROVAL_REQUIRED,
                    "Local host approval required; remote hints cannot authorize actions.",
                    DeliveryState.PROVIDER_ACCEPTED,
                ),
            )

        target_instance = self._selected.get(binding.owner_ref)
        if target_instance is None:
            return RelayDispatch(
                outcome=RelayOutcome.UNAVAILABLE,
                reason="no_selected_instance",
                result=_result(
                    correlation_id,
                    ResultStatus.UNAVAILABLE,
                    "No selected host instance is available for this binding.",
                    DeliveryState.FAILED,
                ),
            )

        if not self._connections.is_online(target_instance):
            return self._handle_offline(event, binding, target_instance, correlation_id, now)

        envelope, _ = self._envelope(event, binding, target_instance, now)
        result = self._connections.deliver(target_instance, envelope)
        return RelayDispatch(
            outcome=RelayOutcome.DELIVERED,
            reason="delivered",
            result=result,
        )

    def _handle_offline(
        self,
        event: RelayEvent,
        binding: RelayBinding,
        target_instance: str,
        correlation_id: str,
        now: datetime,
    ) -> RelayDispatch:
        ttl_seconds = self._queue_ttl_for(binding.owner_ref)
        if ttl_seconds <= 0:
            return RelayDispatch(
                outcome=RelayOutcome.UNAVAILABLE,
                reason="instance_offline",
                result=_result(
                    correlation_id,
                    ResultStatus.UNAVAILABLE,
                    "Selected host instance is offline.",
                    DeliveryState.FAILED,
                ),
            )
        self._purge_queue(target_instance, now)
        queue = self._queues.setdefault(target_instance, deque())
        if len(queue) >= self._max_queue_items:
            return RelayDispatch(
                outcome=RelayOutcome.UNAVAILABLE,
                reason="queue_full",
                result=_result(
                    correlation_id,
                    ResultStatus.UNAVAILABLE,
                    "Selected host instance is offline and the queue is full.",
                    DeliveryState.FAILED,
                ),
            )
        envelope, _ = self._envelope(event, binding, target_instance, now)
        expiry = min(envelope.expires_at, now + timedelta(seconds=ttl_seconds))
        queue.append(_QueuedEnvelope(envelope=envelope, expires_at=expiry))
        return RelayDispatch(
            outcome=RelayOutcome.QUEUED,
            reason="instance_offline_queued",
            result=_result(
                envelope.correlation_id,
                ResultStatus.UNAVAILABLE,
                "Selected host instance is offline; request queued until it reconnects.",
                DeliveryState.PENDING,
            ),
        )


__all__ = [
    "DEFAULT_DEDUPE_TTL",
    "MAX_CHALLENGE_REFS",
    "MAX_DEDUPE_ENTRIES",
    "MAX_ENVELOPE_TTL",
    "MAX_PAIRING_TTL",
    "MAX_QUEUE_ITEMS",
    "MAX_QUEUE_TTL_SECONDS",
    "MAX_RELAY_BODY_BYTES",
    "DiscordRelayConfig",
    "InstanceConnections",
    "PairingClaimNotice",
    "RelayDispatch",
    "RelayEvent",
    "RelayOutcome",
    "RelayOwnerSettings",
    "RelayRouter",
    "RelayServiceConfig",
    "TelegramRelayConfig",
]
