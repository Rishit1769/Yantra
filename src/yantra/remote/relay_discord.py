"""Discord interactions adapter for the optional relay service.

Implements spec 22.2 and 22.4 edges: Ed25519 verification over
``timestamp + raw_body``, 5-minute timestamp freshness, PING/PONG, private DM
application commands, explicitly configured guild scope only, button
interactions as approval requests hints only, and deferred ephemeral acks with
a correlation ID for long-running tasks.
"""

from __future__ import annotations

import hashlib
import importlib
import json
from collections import OrderedDict
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import Any, Protocol, cast

from pydantic import BaseModel, ConfigDict

from yantra.remote.contracts import (
    RemoteChannel,
    RemoteCommand,
    RemoteResult,
    make_safe_result,
)
from yantra.remote.relay_core import (
    MAX_RELAY_BODY_BYTES,
    DiscordRelayConfig,
    RelayDispatch,
    RelayEvent,
    RelayOutcome,
    RelayRouter,
)

MAX_TIMESTAMP_SKEW_SECONDS = 300
INTERACTION_DEDUPE_TTL = timedelta(minutes=15)
MAX_INTERACTION_IDS = 10_000
EPHEMERAL_FLAG = 64
_PING = 1
_APPLICATION_COMMAND = 2
_MESSAGE_COMPONENT = 3
_EPHEMERAL_RESPONSE = 4
_DEFERRED_EPHEMERAL_RESPONSE = 5
_COMMAND_ALIASES: dict[str, RemoteCommand] = {
    "pair": RemoteCommand.START,
    "run": RemoteCommand.START,
    "status": RemoteCommand.STATUS,
    "cancel": RemoteCommand.CANCEL,
}


class InteractionDedupeStore(Protocol):
    """Optional shared interaction deduplication ledger."""

    def seen(self, key: str, now: datetime) -> bool: ...


class DiscordResponse(BaseModel):
    """Bounded interaction response; never carries application secrets."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status_code: int
    accepted: bool
    reason: str | None = None
    body: dict[str, object]
    outcome: RelayOutcome | None = None
    result: RemoteResult | None = None


def _identifier(value: object) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    if not text or len(text) > 128 or not text[0].isalnum():
        return None
    if not all(character.isalnum() or character in "_.:@-" for character in text):
        return None
    return text


def _as_dict(value: object) -> dict[str, object] | None:
    if isinstance(value, dict):
        return cast("dict[str, object]", value)
    return None


def _header(headers: Mapping[str, str], name: str) -> str | None:
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value
    return None


def _ed25519_modules() -> tuple[Any, Any]:
    """Lazily import Ed25519 primitives (optional ``relay`` extra)."""

    try:
        ed25519: Any = importlib.import_module("cryptography.hazmat.primitives.asymmetric.ed25519")
        exceptions: Any = importlib.import_module("cryptography.exceptions")
    except ImportError as exc:
        raise RuntimeError(
            "install the yantra[relay] extra to use the Discord relay adapter"
        ) from exc
    return ed25519, exceptions


def _ephemeral_body(content: str, *, correlation_id: str | None = None) -> dict[str, object]:
    data: dict[str, object] = {
        "content": make_safe_result(content),
        "flags": EPHEMERAL_FLAG,
    }
    body: dict[str, object] = {"type": _EPHEMERAL_RESPONSE, "data": data}
    if correlation_id is not None:
        body["correlation_id"] = correlation_id
    return body


class DiscordRelay:
    """Authenticated Discord interactions handler backed by a ``RelayRouter``."""

    def __init__(
        self,
        config: DiscordRelayConfig,
        router: RelayRouter,
        clock: Callable[[], datetime],
        *,
        dedupe_store: InteractionDedupeStore | None = None,
    ) -> None:
        self._config = config
        self._router = router
        self._clock = clock
        self._dedupe_store = dedupe_store
        ed25519, exceptions = _ed25519_modules()
        self._invalid_signature: type[Exception] = exceptions.InvalidSignature
        self._public_key: Any = ed25519.Ed25519PublicKey.from_public_bytes(
            bytes.fromhex(config.public_key)
        )
        self._seen: OrderedDict[str, datetime] = OrderedDict()

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("clock must return timezone-aware datetimes")
        return now

    # -------------------------------------------------------------- verification
    def verify_request(
        self, signature_hex: str | None, timestamp: str | None, raw_body: bytes
    ) -> str | None:
        """Return ``None`` when authentic and fresh, otherwise a reason code."""

        if not signature_hex or not timestamp:
            return "missing_signature"
        try:
            signature = bytes.fromhex(signature_hex)
        except ValueError:
            return "invalid_signature"
        if len(signature) != 64:
            return "invalid_signature"
        if not timestamp.isascii() or not timestamp.isdigit():
            return "invalid_timestamp"
        try:
            timestamp_seconds = int(timestamp)
            now_seconds = self._now().timestamp()
        except (ValueError, OverflowError, OSError):
            return "invalid_timestamp"
        if abs(now_seconds - timestamp_seconds) > MAX_TIMESTAMP_SKEW_SECONDS:
            return "stale_timestamp"
        try:
            self._public_key.verify(signature, timestamp.encode("ascii") + raw_body)
        except (self._invalid_signature, ValueError):
            return "invalid_signature"
        return None

    def _seen_before(self, interaction_id: str) -> bool:
        now = self._now()
        if self._dedupe_store is not None:
            return self._dedupe_store.seen(f"discord:{interaction_id}", now)
        expired = [key for key, expiry in self._seen.items() if expiry <= now]
        for key in expired:
            del self._seen[key]
        if interaction_id in self._seen:
            return True
        self._seen[interaction_id] = now + INTERACTION_DEDUPE_TTL
        self._seen.move_to_end(interaction_id)
        while len(self._seen) > MAX_INTERACTION_IDS:
            self._seen.popitem(last=False)
        return False

    # ------------------------------------------------------------------ handler
    def handle_interaction(self, raw_body: bytes, headers: Mapping[str, str]) -> DiscordResponse:
        """Process one raw Discord interaction webhook request."""

        if len(raw_body) > MAX_RELAY_BODY_BYTES:
            return DiscordResponse(
                status_code=413,
                accepted=False,
                reason="body_too_large",
                body={"error": "body_too_large"},
            )
        signature = _header(headers, "X-Signature-Ed25519")
        timestamp = _header(headers, "X-Signature-Timestamp")
        failure = self.verify_request(signature, timestamp, raw_body)
        if failure is not None:
            return DiscordResponse(
                status_code=401,
                accepted=False,
                reason=failure,
                body={"error": failure},
            )
        try:
            parsed: object = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return DiscordResponse(
                status_code=400,
                accepted=False,
                reason="invalid_json",
                body={"error": "invalid_json"},
            )
        payload = _as_dict(parsed)
        if payload is None:
            return DiscordResponse(
                status_code=400,
                accepted=False,
                reason="invalid_interaction",
                body={"error": "invalid_interaction"},
            )
        interaction_type = payload.get("type")
        if interaction_type == _PING:
            return DiscordResponse(
                status_code=200,
                accepted=True,
                reason="pong",
                body={"type": 1},
            )
        if interaction_type == _APPLICATION_COMMAND:
            return self._handle_application_command(payload)
        if interaction_type == _MESSAGE_COMPONENT:
            return self._handle_component(payload)
        return DiscordResponse(
            status_code=400,
            accepted=False,
            reason="unsupported_interaction",
            body={"error": "unsupported_interaction"},
        )

    # --------------------------------------------------------------- context/auth
    def _authorize_context(self, payload: dict[str, object]) -> tuple[str, str] | DiscordResponse:
        """Return ``(user_id, channel_id)`` or an ephemeral refusal response."""

        guild_id = payload.get("guild_id")
        if guild_id is not None:
            normalized_guild = _identifier(guild_id)
            if normalized_guild is None or normalized_guild not in self._config.allowed_guild_ids:
                return DiscordResponse(
                    status_code=200,
                    accepted=False,
                    reason="guild_context_refused",
                    body=_ephemeral_body(
                        "Remote request refused: guild context requires explicit host scope."
                    ),
                )
        user_id = self._interaction_user_id(payload)
        channel_id = _identifier(payload.get("channel_id"))
        if user_id is None or channel_id is None:
            return DiscordResponse(
                status_code=200,
                accepted=False,
                reason="invalid_identity",
                body=_ephemeral_body("Remote request refused: immutable user identity required."),
            )
        return user_id, channel_id

    @staticmethod
    def _interaction_user_id(payload: dict[str, object]) -> str | None:
        user = _as_dict(payload.get("user"))
        if user is not None:
            user_id = _identifier(user.get("id"))
            if user_id is not None:
                return user_id
        member = _as_dict(payload.get("member"))
        if member is not None:
            member_user = _as_dict(member.get("user"))
            if member_user is not None:
                return _identifier(member_user.get("id"))
        return None

    # --------------------------------------------------------------- commands
    def _handle_application_command(self, payload: dict[str, object]) -> DiscordResponse:
        interaction_id = _identifier(payload.get("id"))
        if interaction_id is None:
            return DiscordResponse(
                status_code=400,
                accepted=False,
                reason="invalid_interaction_id",
                body={"error": "invalid_interaction_id"},
            )
        if self._seen_before(interaction_id):
            return DiscordResponse(
                status_code=200,
                accepted=False,
                reason="duplicate_interaction",
                body=_ephemeral_body("Duplicate interaction ignored."),
            )
        context = self._authorize_context(payload)
        if isinstance(context, DiscordResponse):
            return context
        user_id, channel_id = context
        data = _as_dict(payload.get("data"))
        if data is None:
            return DiscordResponse(
                status_code=200,
                accepted=False,
                reason="invalid_command",
                body=_ephemeral_body("Remote request refused: invalid command."),
            )
        name = data.get("name")
        if not isinstance(name, str):
            return DiscordResponse(
                status_code=200,
                accepted=False,
                reason="invalid_command",
                body=_ephemeral_body("Remote request refused: invalid command."),
            )
        command = _COMMAND_ALIASES.get(name.strip().lower())
        if command is None:
            return DiscordResponse(
                status_code=200,
                accepted=False,
                reason="unsupported_command",
                body=_ephemeral_body("Remote request refused: unsupported command."),
            )
        payload_text = name.strip().lower()
        options_obj = data.get("options")
        if isinstance(options_obj, list):
            options = cast("list[object]", options_obj)
            for option in options:
                option_dict = _as_dict(option)
                if option_dict is not None:
                    value = option_dict.get("value")
                    if isinstance(value, str) and value.strip():
                        payload_text = value.strip()[:4096]
                        break
        event = RelayEvent(
            channel=RemoteChannel.DISCORD,
            platform_event_id=interaction_id,
            platform_user_id=user_id,
            chat_id=channel_id,
            command=command,
            payload=payload_text,
        )
        dispatch = self._router.dispatch(event)
        return self._command_response(command, dispatch)

    def _command_response(self, command: RemoteCommand, dispatch: RelayDispatch) -> DiscordResponse:
        correlation_id = dispatch.result.correlation_id
        if command is RemoteCommand.START and dispatch.outcome in {
            RelayOutcome.DELIVERED,
            RelayOutcome.QUEUED,
            RelayOutcome.DUPLICATE,
        }:
            body: dict[str, object] = {
                "type": _DEFERRED_EPHEMERAL_RESPONSE,
                "data": {"flags": EPHEMERAL_FLAG},
                "correlation_id": correlation_id,
            }
            return DiscordResponse(
                status_code=200,
                accepted=True,
                reason=dispatch.reason,
                body=body,
                outcome=dispatch.outcome,
                result=dispatch.result,
            )
        accepted = dispatch.outcome not in {RelayOutcome.REJECTED, RelayOutcome.UNAVAILABLE}
        return DiscordResponse(
            status_code=200,
            accepted=accepted,
            reason=dispatch.reason,
            body=_ephemeral_body(dispatch.result.safe_text, correlation_id=correlation_id),
            outcome=dispatch.outcome,
            result=dispatch.result,
        )

    def _handle_component(self, payload: dict[str, object]) -> DiscordResponse:
        interaction_id = _identifier(payload.get("id"))
        if interaction_id is None:
            return DiscordResponse(
                status_code=400,
                accepted=False,
                reason="invalid_interaction_id",
                body={"error": "invalid_interaction_id"},
            )
        if self._seen_before(interaction_id):
            return DiscordResponse(
                status_code=200,
                accepted=False,
                reason="duplicate_interaction",
                body=_ephemeral_body("Duplicate interaction ignored."),
            )
        context = self._authorize_context(payload)
        if isinstance(context, DiscordResponse):
            return context
        user_id, channel_id = context
        data = _as_dict(payload.get("data"))
        custom_id = data.get("custom_id") if data is not None else None
        action = custom_id[:4096] if isinstance(custom_id, str) else ""
        # Button interactions are untrusted approval-request hints bound to the
        # immutable user, channel, action and short expiry; never an approval.
        event = RelayEvent(
            channel=RemoteChannel.DISCORD,
            platform_event_id=interaction_id,
            platform_user_id=user_id,
            chat_id=channel_id,
            command=RemoteCommand.APPROVAL_REQUEST_HINT,
            payload=action,
        )
        dispatch = self._router.dispatch(event)
        correlation_id = dispatch.result.correlation_id
        return DiscordResponse(
            status_code=200,
            accepted=dispatch.outcome is not RelayOutcome.REJECTED,
            reason=dispatch.reason,
            body=_ephemeral_body(dispatch.result.safe_text, correlation_id=correlation_id),
            outcome=dispatch.outcome,
            result=dispatch.result,
        )


def interaction_dedupe_key(interaction_id: str) -> str:
    """Deterministic digest key for optional shared dedupe stores."""

    return hashlib.sha256(f"discord:{interaction_id}".encode()).hexdigest()


__all__ = [
    "EPHEMERAL_FLAG",
    "INTERACTION_DEDUPE_TTL",
    "MAX_INTERACTION_IDS",
    "MAX_TIMESTAMP_SKEW_SECONDS",
    "DiscordRelay",
    "DiscordResponse",
    "InteractionDedupeStore",
    "interaction_dedupe_key",
]
