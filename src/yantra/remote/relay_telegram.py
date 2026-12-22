"""Telegram Bot API adapter for the optional relay service.

Implements spec 22.1 and 21.6.1 without FastAPI or network I/O: the caller
injects a ``TelegramSender`` and a pre-fetched raw update body. Webhooks are
authenticated with the constant-time ``X-Telegram-Bot-Api-Secret-Token`` check,
deduplicated by ``update_id``, restricted to private chats with immutable
sender IDs, and never download attachments.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Protocol, cast

from pydantic import BaseModel, ConfigDict

from yantra.remote.contracts import (
    BoundedRemoteId,
    RemoteChannel,
    RemoteCommand,
    RemoteResult,
    make_safe_result,
)
from yantra.remote.relay_core import (
    MAX_RELAY_BODY_BYTES,
    RelayDispatch,
    RelayEvent,
    RelayOutcome,
    RelayRouter,
    TelegramRelayConfig,
)

TELEGRAM_MESSAGE_LIMIT = 4096
UPDATE_DEDUPE_TTL = timedelta(minutes=15)
MAX_UPDATE_IDS = 10_000
_CHALLENGE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
_COMMAND_ALIASES: dict[str, RemoteCommand] = {
    "start": RemoteCommand.START,
    "pair": RemoteCommand.START,
    "run": RemoteCommand.START,
    "status": RemoteCommand.STATUS,
    "cancel": RemoteCommand.CANCEL,
}


class TelegramSender(Protocol):
    """Outbound Telegram sendMessage boundary."""

    def send_message(self, chat_id: str, text: str) -> None: ...


class TelegramResponse(BaseModel):
    """Bounded webhook response; never carries the bot token or webhook secret."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status_code: int
    accepted: bool
    ignored_reason: str | None = None
    update_id: str | None = None
    outcome: RelayOutcome | None = None
    result: RemoteResult | None = None
    sent_chunks: int = 0


def chunk_text(text: str, limit: int = TELEGRAM_MESSAGE_LIMIT) -> tuple[str, ...]:
    """Split text into bounds-respecting chunks without breaking code points."""

    if limit < 1:
        raise ValueError("limit must be positive")
    if not text:
        return ()
    return tuple(text[index : index + limit] for index in range(0, len(text), limit))


def _as_dict(value: object) -> dict[str, object] | None:
    if isinstance(value, dict):
        return cast("dict[str, object]", value)
    return None


def _private_chat_id(message: object) -> str | None:
    message_dict = _as_dict(message)
    if message_dict is None:
        return None
    chat = _as_dict(message_dict.get("chat"))
    if chat is None or chat.get("type") != "private":
        return None
    return _identifier(chat.get("id"))


def _is_private_chat(message: object) -> tuple[str, str] | None:
    message_dict = _as_dict(message)
    if message_dict is None:
        return None
    chat = _as_dict(message_dict.get("chat"))
    sender = _as_dict(message_dict.get("from"))
    if chat is None or sender is None:
        return None
    if chat.get("type") != "private":
        return None
    chat_id = _identifier(chat.get("id"))
    user_id = _identifier(sender.get("id"))
    if chat_id is None or user_id is None:
        return None
    return user_id, chat_id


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


class TelegramRelay:
    """Authenticated Telegram webhook handler backed by a ``RelayRouter``."""

    def __init__(
        self,
        config: TelegramRelayConfig,
        router: RelayRouter,
        sender: TelegramSender,
        clock: Callable[[], datetime],
    ) -> None:
        self._config = config
        self._router = router
        self._sender = sender
        self._clock = clock
        self._seen: OrderedDict[str, datetime] = OrderedDict()

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("clock must return timezone-aware datetimes")
        return now

    # --------------------------------------------------------------- auth/dedupe
    def verify_secret(self, secret_token: str | None) -> bool:
        """Constant-time check of the Telegram webhook secret header."""

        if not secret_token:
            return False
        expected = self._config.webhook_secret.get_secret_value().encode("utf-8")
        return hmac.compare_digest(secret_token.encode("utf-8"), expected)

    def _seen_recently(self, update_id: str) -> bool:
        now = self._now()
        expired = [key for key, expiry in self._seen.items() if expiry <= now]
        for key in expired:
            del self._seen[key]
        if update_id in self._seen:
            return True
        self._seen[update_id] = now + UPDATE_DEDUPE_TTL
        self._seen.move_to_end(update_id)
        while len(self._seen) > MAX_UPDATE_IDS:
            self._seen.popitem(last=False)
        return False

    # ------------------------------------------------------------------ outbound
    def send_chunks(self, chat_id: str, text: str) -> int:
        """Send bounded, redacted text via sendMessage in <=4096 char chunks."""

        chunks = chunk_text(make_safe_result(text), TELEGRAM_MESSAGE_LIMIT)
        for chunk in chunks:
            self._sender.send_message(chat_id, chunk)
        return len(chunks)

    # ------------------------------------------------------------------- handler
    def handle_update(self, raw_body: bytes, secret_header: str | None) -> TelegramResponse:
        """Process one raw Telegram webhook body."""

        if not self.verify_secret(secret_header):
            return TelegramResponse(
                status_code=401,
                accepted=False,
                ignored_reason="invalid_secret",
            )
        if len(raw_body) > MAX_RELAY_BODY_BYTES:
            return TelegramResponse(
                status_code=413,
                accepted=False,
                ignored_reason="body_too_large",
            )
        try:
            parsed: object = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return TelegramResponse(
                status_code=400,
                accepted=False,
                ignored_reason="invalid_json",
            )
        payload = _as_dict(parsed)
        if payload is None:
            return TelegramResponse(
                status_code=400,
                accepted=False,
                ignored_reason="invalid_update",
            )
        update_id = _identifier(payload.get("update_id"))
        if update_id is None:
            return TelegramResponse(
                status_code=400,
                accepted=False,
                ignored_reason="invalid_update_id",
            )

        callback = _as_dict(payload.get("callback_query"))
        message = _as_dict(payload.get("message"))
        if callback is not None:
            return self._handle_callback(callback, update_id)
        if message is not None:
            return self._handle_message(message, update_id)
        return TelegramResponse(
            status_code=200,
            accepted=False,
            ignored_reason="unsupported_update",
            update_id=update_id,
        )

    def _ignored(self, update_id: str, reason: str, *, status_code: int = 200) -> TelegramResponse:
        if self._seen_recently(update_id):
            return TelegramResponse(
                status_code=200,
                accepted=False,
                ignored_reason="duplicate_update",
                update_id=update_id,
            )
        return TelegramResponse(
            status_code=status_code,
            accepted=False,
            ignored_reason=reason,
            update_id=update_id,
        )

    def _handle_message(self, message: dict[str, object], update_id: str) -> TelegramResponse:
        if self._seen_recently(update_id):
            return TelegramResponse(
                status_code=200,
                accepted=False,
                ignored_reason="duplicate_update",
                update_id=update_id,
            )
        identity = _is_private_chat(message)
        if identity is None:
            return TelegramResponse(
                status_code=200,
                accepted=False,
                ignored_reason="non_private_chat",
                update_id=update_id,
            )
        user_id, chat_id = identity
        content_refs: tuple[BoundedRemoteId, ...] = ()
        payload_text = ""
        command = RemoteCommand.START

        document = _as_dict(message.get("document"))
        voice = _as_dict(message.get("voice"))
        attachment = document if document is not None else voice
        if attachment is not None:
            command = RemoteCommand.FILE_EXCHANGE
            attachment_info = self._attachment_reference(attachment, is_voice=voice is not None)
            if isinstance(attachment_info, str):
                self.send_chunks(chat_id, f"Remote attachment refused: {attachment_info}.")
                return TelegramResponse(
                    status_code=200,
                    accepted=False,
                    ignored_reason=attachment_info,
                    update_id=update_id,
                )
            content_refs = (attachment_info[0],)
            payload_text = attachment_info[1]
        else:
            text = message.get("text")
            if not isinstance(text, str) or not text.strip():
                return TelegramResponse(
                    status_code=200,
                    accepted=False,
                    ignored_reason="empty_message",
                    update_id=update_id,
                )
            stripped = text.strip()
            if stripped.startswith("/"):
                head, _, argument = stripped.partition(" ")
                command_name = head[1:].split("@", 1)[0].lower()
                mapped = _COMMAND_ALIASES.get(command_name)
                if mapped is None:
                    return TelegramResponse(
                        status_code=200,
                        accepted=False,
                        ignored_reason="unsupported_command",
                        update_id=update_id,
                    )
                command = mapped
                reference = argument.strip()
                payload_text = stripped[:4096]
                if command_name == "start" and reference and _CHALLENGE_REF.match(reference):
                    if self._router.has_pairing_challenge(reference):
                        dispatch = self._router.route_pairing_claim(
                            RemoteChannel.TELEGRAM,
                            reference,
                            user_id,
                            chat_id,
                        )
                        return self._finish_webhook(chat_id, update_id, dispatch)
            else:
                payload_text = stripped[:4096]

        event = RelayEvent(
            channel=RemoteChannel.TELEGRAM,
            platform_event_id=update_id,
            platform_user_id=user_id,
            chat_id=chat_id,
            command=command,
            content_refs=content_refs,
            payload=payload_text,
        )
        dispatch = self._router.dispatch(event)
        return self._finish_webhook(chat_id, update_id, dispatch)

    def _handle_callback(self, callback: dict[str, object], update_id: str) -> TelegramResponse:
        if self._seen_recently(update_id):
            return TelegramResponse(
                status_code=200,
                accepted=False,
                ignored_reason="duplicate_update",
                update_id=update_id,
            )
        chat_id = _private_chat_id(callback.get("message"))
        if chat_id is None:
            return TelegramResponse(
                status_code=200,
                accepted=False,
                ignored_reason="non_private_chat",
                update_id=update_id,
            )
        sender = _as_dict(callback.get("from"))
        if sender is None:
            return TelegramResponse(
                status_code=200,
                accepted=False,
                ignored_reason="invalid_identity",
                update_id=update_id,
            )
        user_id = _identifier(sender.get("id"))
        if user_id is None:
            return TelegramResponse(
                status_code=200,
                accepted=False,
                ignored_reason="invalid_identity",
                update_id=update_id,
            )
        data = callback.get("data")
        payload_text = data[:4096] if isinstance(data, str) else ""
        # Callback buttons are untrusted request hints only, never approvals.
        event = RelayEvent(
            channel=RemoteChannel.TELEGRAM,
            platform_event_id=update_id,
            platform_user_id=user_id,
            chat_id=chat_id,
            command=RemoteCommand.APPROVAL_REQUEST_HINT,
            payload=payload_text,
        )
        dispatch = self._router.dispatch(event)
        return self._finish_webhook(chat_id, update_id, dispatch)

    def _attachment_reference(
        self, attachment: dict[str, object], *, is_voice: bool
    ) -> tuple[str, str] | str:
        file_id = attachment.get("file_id")
        if not isinstance(file_id, str) or not file_id:
            return "invalid_attachment"
        file_size = attachment.get("file_size")
        if isinstance(file_size, bool) or not isinstance(file_size, int) or file_size < 0:
            return "invalid_attachment"
        if file_size > self._config.max_file_bytes:
            return "file_too_large"
        mime = attachment.get("mime_type")
        mime_type = (
            mime if isinstance(mime, str) and len(mime) <= 128 else "application/octet-stream"
        )
        digest = hashlib.sha256(file_id.encode("utf-8")).hexdigest()[:32]
        prefix = "voice" if is_voice else "file"
        content_ref = f"{prefix}-{digest}"
        # The file reference is only hashed into body_digest; no download occurs.
        metadata = json.dumps(
            {"file_id": file_id, "size": file_size, "mime": mime_type},
            sort_keys=True,
            separators=(",", ":"),
        )
        return content_ref, metadata[:4096]

    def _finish_webhook(
        self, chat_id: str, update_id: str, dispatch: RelayDispatch
    ) -> TelegramResponse:
        sent = 0
        if dispatch.outcome is not RelayOutcome.DUPLICATE and dispatch.result.safe_text:
            sent = self.send_chunks(chat_id, dispatch.result.safe_text)
        accepted = dispatch.outcome not in {RelayOutcome.REJECTED, RelayOutcome.UNAVAILABLE}
        return TelegramResponse(
            status_code=200,
            accepted=accepted,
            update_id=update_id,
            outcome=dispatch.outcome,
            result=dispatch.result,
            sent_chunks=sent,
        )


__all__ = [
    "MAX_UPDATE_IDS",
    "TELEGRAM_MESSAGE_LIMIT",
    "UPDATE_DEDUPE_TTL",
    "TelegramRelay",
    "TelegramResponse",
    "TelegramSender",
    "chunk_text",
]
