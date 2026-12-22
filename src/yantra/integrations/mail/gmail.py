"""Gmail connector over the official Google Workspace MCP server contract.

Implements dream_build.md §17.2, §18.1–18.3 and the normalized draft contract of
§18.2. Transport is the verified MCP client/catalog (``integrations.mcp``): only
operator-pinned read and draft operations are configured; delivery, label,
move, trash and other mailbox mutations are never configured and therefore can
never be resolved or invoked, even if a server advertises them.

Status: implemented and unit-tested against a fake ``ExternalToolAdapter``.
Live Google Workspace MCP availability, schema verification, account support
and quota behavior require live verification (see docs/features/gmail.md).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final, cast
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field, field_validator

from yantra.core.errors import YantraError
from yantra.integrations.accounts.bindings import AccountBinding
from yantra.integrations.accounts.policy import ProviderDataPolicy, ScopePolicyError
from yantra.integrations.accounts.quota import ConnectorQuota, QuotaExhaustedError
from yantra.integrations.mcp.adapter import ExternalToolResult, ExternalToolStatus
from yantra.integrations.mcp.catalog import ExternalToolCatalog, ToolSemantics
from yantra.integrations.mcp.client import (
    ElicitationDecision,
    ElicitationRequest,
    TrustedElicitation,
)
from yantra.integrations.mcp.errors import (
    ExternalServiceUnavailableError,
    ExternalTransportError,
    McpAdapterError,
    ToolChangePendingReviewError,
    UnknownExternalToolError,
)
from yantra.runtime.durable_effects import ExecutorReceipt, SealedDispatch
from yantra.storage.effect_contract import (
    EffectEvidence,
    EvidenceKind,
    ReceiptOutcome,
    UncertaintyReason,
)
from yantra.tools.base import SideEffect
from yantra.tools.draft_policy import MailOperationKind

from .drafts import (
    DraftKind,
    DraftState,
    MailDraftInput,
    MailDraftResult,
    local_content_ref,
    normalized_recipients,
    validate_resource_id,
)
from .html_text import html_to_text

MAX_PAGE_SIZE: Final = 25
DEFAULT_PAGE_SIZE: Final = 12
MAX_RESULT_MESSAGES: Final = 100
MAX_ATTACHMENT_TOTAL_BYTES: Final = 25 * 1024 * 1024
MAX_CURSOR_LENGTH: Final = 2048
DEFAULT_TIMEOUT_SECONDS: Final = 30.0
MAX_EVENTS_SCAN: Final = 50
_MAX_EXTRACTED_TEXT_LENGTH: Final = 200_000
_PROVIDER_CONFIRMATION_REASON: Final = "provider_confirmation_required"
_DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_PROVIDER_REFERENCE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$")
_GMAIL_VIEW_HOST: Final = "mail.google.com"

#: Operator-declared semantics for exactly the approved Gmail MCP operations.
#: No send, delivery, label, move, trash or deletion tool is configured.
GMAIL_TOOL_SEMANTICS: Final[Mapping[str, ToolSemantics]] = {
    "search_threads": ToolSemantics(
        side_effect=SideEffect.READ_ONLY,
        mail_operation=MailOperationKind.SEARCH_THREADS,
    ),
    "get_thread": ToolSemantics(
        side_effect=SideEffect.READ_ONLY,
        mail_operation=MailOperationKind.READ_THREAD,
    ),
    "get_message": ToolSemantics(
        side_effect=SideEffect.READ_ONLY,
        mail_operation=MailOperationKind.READ_MESSAGE,
    ),
    "list_drafts": ToolSemantics(
        side_effect=SideEffect.READ_ONLY,
        mail_operation=MailOperationKind.LIST_DRAFTS,
    ),
    "get_draft": ToolSemantics(
        side_effect=SideEffect.READ_ONLY,
        mail_operation=MailOperationKind.GET_DRAFT,
    ),
    "create_draft": ToolSemantics(
        side_effect=SideEffect.REVERSIBLE,
        mail_operation=MailOperationKind.CREATE_DRAFT,
    ),
}

_CREATE_SCHEMA_REQUIRED: Final = frozenset(
    {"to", "cc", "bcc", "subject", "replyToMessageId", "attachments"}
)


class GmailConnectorError(YantraError):
    """Base error for the Gmail MCP connector."""

    code = "gmail_connector_error"


class GmailScopeError(GmailConnectorError):
    """The account binding requests a prohibited Google mail scope."""

    code = "gmail_scope_prohibited"


class GmailPolicyError(GmailConnectorError):
    """A read was denied by the Google Workspace data-processing policy."""

    code = "gmail_data_policy_denied"

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"Google mail read denied by data policy: {reason}")


class GmailUnavailableError(GmailConnectorError):
    """The official Workspace MCP service is unavailable."""

    code = "gmail_unavailable"


class GmailInvocationError(GmailConnectorError):
    """An MCP read invocation did not succeed."""

    code = "gmail_invocation_failed"

    def __init__(self, status: ExternalToolStatus, error_class: str | None) -> None:
        self.status = status
        self.error_class = error_class
        super().__init__(f"Gmail MCP invocation did not succeed: {status.value}")


class GmailPaginationError(GmailConnectorError):
    """An opaque cursor failed validation."""

    code = "gmail_pagination_error"


class GmailMessageSummary(BaseModel):
    """Minimal bounded search result summary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    thread_id: str | None = None
    subject: str = ""
    sender: str | None = None
    date: str | None = None
    snippet: str = ""


class GmailSearchPage(BaseModel):
    """One bounded page of search results with an opaque account-bound cursor."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    messages: tuple[GmailMessageSummary, ...]
    next_cursor: str | None = None


class GmailMessage(BaseModel):
    """Normalized message; untrusted HTML is already reduced to plain text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    thread_id: str | None = None
    subject: str = ""
    sender: str | None = None
    to: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    bcc: tuple[str, ...] = ()
    date: str | None = None
    snippet: str = ""
    text: str = ""


class GmailThread(BaseModel):
    """Bounded normalized thread."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    subject: str = ""
    messages: tuple[GmailMessage, ...] = ()


class GmailDraftAttachment(BaseModel):
    """Caller-supplied exact attachment artifact identity for create_draft."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ref: str = Field(min_length=1, max_length=512)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    byte_size: int = Field(strict=True, ge=0, le=MAX_ATTACHMENT_TOTAL_BYTES)

    @field_validator("ref")
    @classmethod
    def _check_ref(cls, value: str) -> str:
        if any(character in value for character in ("\r", "\n", "\x00")):
            raise ValueError("attachment ref must not contain control characters")
        return value


class GmailDraftInfo(BaseModel):
    """Bounded metadata for one saved provider draft."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    thread_id: str | None = None
    subject: str = ""
    to: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    bcc: tuple[str, ...] = ()
    view_url: str | None = None
    body_fingerprint: str | None = None
    created_at: str | None = None


class GmailDraftList(BaseModel):
    """Bounded list of saved drafts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    drafts: tuple[GmailDraftInfo, ...] = ()


def _mapping(value: object) -> Mapping[str, Any] | None:
    if isinstance(value, Mapping):
        return cast(Mapping[str, Any], value)
    return None


def _validated_gmail_view_url(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    if any(character in value for character in ("\r", "\n", "\x00")):
        return None
    parsed = urlsplit(value)
    if parsed.scheme != "https" or parsed.username is not None or parsed.password is not None:
        return None
    if (parsed.hostname or "").lower() != _GMAIL_VIEW_HOST:
        return None
    return value


def _clean_text(value: object, *, limit: int = _MAX_EXTRACTED_TEXT_LENGTH) -> str:
    if not isinstance(value, str):
        return ""
    if "<" in value and ">" in value:
        text = html_to_text(value)
    else:
        text = value
    return text[:limit]


def _bounded_str(value: object, *, max_length: int = 512) -> str | None:
    if isinstance(value, str) and value and len(value) <= max_length:
        if not any(character in value for character in ("\r", "\n", "\x00")):
            return value
    return None


def _recipients_from_raw(raw: object) -> tuple[str, ...]:
    """Extract bounded bare addresses from varied untrusted MCP result shapes."""

    items: list[object]
    if isinstance(raw, list):
        items = cast(list[object], raw)
    elif isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        return ()
    addresses: list[str] = []
    for item in items:
        address: str | None = None
        if isinstance(item, str):
            address = item.strip()
        else:
            mapping = _mapping(item)
            if mapping is not None:
                direct = mapping.get("address") or mapping.get("email")
                if isinstance(direct, str):
                    address = direct.strip()
                else:
                    nested = _mapping(mapping.get("emailAddress"))
                    if nested is not None and isinstance(nested.get("address"), str):
                        address = cast(str, nested["address"]).strip()
        if (
            address is not None
            and 0 < len(address) <= 254
            and "@" in address
            and not any(character in address for character in ("\r", "\n", "\x00"))
        ):
            addresses.append(address)
    return tuple(addresses)


def _sender_from_raw(raw: object) -> str | None:
    if isinstance(raw, str):
        cleaned = _bounded_str(raw.strip(), max_length=254)
        return cleaned
    mapping = _mapping(raw)
    if mapping is not None:
        addresses = _recipients_from_raw([mapping])
        if addresses:
            return addresses[0]
        name = _bounded_str(mapping.get("name"), max_length=254)
        return name
    return None


class GmailMcpConnector:
    """Bounded Gmail read/search and draft connector over official Workspace MCP."""

    def __init__(
        self,
        binding: AccountBinding,
        catalog: ExternalToolCatalog,
        quota: ConnectorQuota,
        data_policy: ProviderDataPolicy,
        *,
        elicitation: TrustedElicitation | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if binding.provider != "google":
            raise GmailConnectorError("Gmail connector requires a google account binding")
        try:
            ProviderDataPolicy().validate_requested_scopes("google", binding.granted_scopes)
        except ScopePolicyError as exc:
            raise GmailScopeError(
                "Gmail binding requests a prohibited send or broad mail scope"
            ) from exc
        if timeout_seconds <= 0 or timeout_seconds > 300:
            raise ValueError("timeout_seconds must be positive and bounded")
        self._binding = binding
        self._catalog = catalog
        self._quota = quota
        self._data_policy = data_policy
        self._elicitation = elicitation
        self._timeout_seconds = timeout_seconds
        self._create_schema_supported = False
        self._create_schema_fields: frozenset[str] = frozenset()
        self._quota_blocked = False
        self._owner_uuid = uuid5(NAMESPACE_URL, f"yantra-owner:{binding.owner_id}")
        tenant_seed = binding.tenant_hint or binding.account_key
        self._tenant_uuid = uuid5(NAMESPACE_URL, f"yantra-tenant:{tenant_seed}")

    @property
    def binding(self) -> AccountBinding:
        return self._binding

    @property
    def quota_blocked(self) -> bool:
        return self._quota_blocked

    @property
    def create_schema_supported(self) -> bool:
        return self._create_schema_supported

    # ------------------------------------------------------------------
    # Discovery verification and policy
    # ------------------------------------------------------------------

    def _tool_name(self, tool: str) -> str:
        return self._catalog.namespaced_name(tool)

    def _inspect_create_schema(self) -> frozenset[str]:
        try:
            descriptor = self._catalog.resolve(self._tool_name("create_draft"))
        except McpAdapterError:
            return frozenset()
        properties = descriptor.input_schema.get("properties")
        if not isinstance(properties, dict):
            return frozenset()
        keys = frozenset(str(key) for key in cast(dict[object, object], properties))
        if not _CREATE_SCHEMA_REQUIRED <= keys:
            return frozenset()
        if "body" in keys or {"plain", "html"} <= keys:
            return keys
        return frozenset()

    async def ensure_ready(self) -> None:
        """Refresh the pinned catalog and record create_draft schema support."""

        try:
            await self._catalog.refresh()
        except (ExternalServiceUnavailableError, ExternalTransportError) as exc:
            self._create_schema_supported = False
            self._create_schema_fields = frozenset()
            raise GmailUnavailableError("official Workspace MCP service is unavailable") from exc
        except McpAdapterError as exc:
            self._create_schema_supported = False
            self._create_schema_fields = frozenset()
            raise GmailUnavailableError("Workspace MCP discovery failed") from exc
        self._create_schema_fields = self._inspect_create_schema()
        self._create_schema_supported = bool(self._create_schema_fields)

    def _check_policy(self, purpose: str, destination: str, disclosure_consent: bool) -> None:
        decision = self._data_policy.check(
            "google",
            "mail",
            purpose,
            destination,
            disclosure_consent=disclosure_consent,
        )
        if not decision.allowed:
            raise GmailPolicyError(decision.reason)

    # ------------------------------------------------------------------
    # Cursor handling
    # ------------------------------------------------------------------

    def _encode_cursor(self, cursor: str) -> str:
        payload = json.dumps(
            {"account": self._binding.account_id, "cursor": cursor},
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")

    def _decode_cursor(self, cursor: str) -> str:
        if not cursor or len(cursor) > MAX_CURSOR_LENGTH:
            raise GmailPaginationError("cursor is malformed")
        padding = "=" * (-len(cursor) % 4)
        try:
            decoded = base64.urlsafe_b64decode(cursor + padding)
            raw: object = json.loads(decoded.decode("utf-8"))
        except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise GmailPaginationError("cursor is malformed") from exc
        payload = _mapping(raw)
        if payload is None:
            raise GmailPaginationError("cursor is malformed")
        if payload.get("account") != self._binding.account_id:
            raise GmailPaginationError("cursor belongs to a different account binding")
        inner = _bounded_str(payload.get("cursor"), max_length=1024)
        if inner is None:
            raise GmailPaginationError("cursor is malformed")
        return inner

    # ------------------------------------------------------------------
    # Quota-limited catalog invocation
    # ------------------------------------------------------------------

    async def _invoke(
        self,
        tool: str,
        arguments: dict[str, Any],
        *,
        operation: str | None = None,
    ) -> ExternalToolResult:
        namespaced = self._tool_name(tool)
        try:
            pinned_digest = self._catalog.pinned_digest(namespaced)
        except UnknownExternalToolError as exc:
            raise GmailInvocationError(ExternalToolStatus.FAILED, "unknown_tool") from exc
        try:
            permit = await self._quota.acquire(self._binding.account_key, operation or tool)
        except QuotaExhaustedError:
            self._quota_blocked = True
            raise
        self._quota_blocked = False
        try:
            deadline = datetime.now(UTC) + timedelta(seconds=self._timeout_seconds)
            return await self._catalog.invoke(
                namespaced,
                arguments,
                execution_id=f"exec-{uuid4().hex}",
                pinned_digest=pinned_digest,
                owner_id=self._owner_uuid,
                tenant_id=self._tenant_uuid,
                deadline=deadline,
            )
        finally:
            permit.release()

    # ------------------------------------------------------------------
    # Result parsing
    # ------------------------------------------------------------------

    @staticmethod
    def _content_mapping(result: ExternalToolResult) -> Mapping[str, Any] | None:
        content: object = result.content
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except json.JSONDecodeError:
                return None
        return _mapping(content)

    def _parse_message_mapping(self, raw: Mapping[str, Any]) -> GmailMessage | None:
        raw_id = raw.get("id") or raw.get("messageId")
        if not isinstance(raw_id, str):
            return None
        try:
            message_id = validate_resource_id(raw_id, label="message id")
        except ValueError:
            return None
        thread_id = _bounded_str(raw.get("threadId") or raw.get("thread_id"))
        subject = _clean_text(raw.get("subject"), limit=998)
        sender = _sender_from_raw(raw.get("from"))
        date = _bounded_str(raw.get("date") or raw.get("receivedDateTime"), max_length=128)
        snippet = _clean_text(raw.get("snippet"), limit=2048)
        text_value = raw.get("text") or raw.get("plain") or raw.get("plainText")
        if isinstance(text_value, str):
            text = text_value[:_MAX_EXTRACTED_TEXT_LENGTH]
        else:
            html_value = raw.get("html")
            body = _mapping(raw.get("body"))
            if isinstance(html_value, str):
                text = html_to_text(html_value)
            elif body is not None and isinstance(body.get("content"), str):
                content = cast(str, body["content"])
                content_type = body.get("contentType")
                if isinstance(content_type, str) and content_type.lower() == "html":
                    text = html_to_text(content)
                else:
                    text = content[:_MAX_EXTRACTED_TEXT_LENGTH]
            else:
                text = ""
        return GmailMessage(
            id=message_id,
            thread_id=thread_id,
            subject=subject,
            sender=sender,
            to=_recipients_from_raw(raw.get("to")),
            cc=_recipients_from_raw(raw.get("cc")),
            bcc=_recipients_from_raw(raw.get("bcc")),
            date=date,
            snippet=snippet,
            text=text,
        )

    def _parse_search_summary(self, raw: Mapping[str, Any]) -> GmailMessageSummary | None:
        raw_id = raw.get("id") or raw.get("threadId") or raw.get("messageId")
        if not isinstance(raw_id, str):
            return None
        try:
            summary_id = validate_resource_id(raw_id, label="thread id")
        except ValueError:
            return None
        return GmailMessageSummary(
            id=summary_id,
            thread_id=_bounded_str(raw.get("threadId") or raw.get("thread_id")),
            subject=_clean_text(raw.get("subject"), limit=998),
            sender=_sender_from_raw(raw.get("from")),
            date=_bounded_str(raw.get("date") or raw.get("receivedDateTime"), max_length=128),
            snippet=_clean_text(raw.get("snippet"), limit=2048),
        )

    def _parse_draft_info(self, raw: Mapping[str, Any]) -> GmailDraftInfo | None:
        payload = raw
        nested = _mapping(raw.get("draft"))
        if nested is not None:
            payload = nested
        raw_id = payload.get("draftId") or payload.get("id")
        if not isinstance(raw_id, str):
            return None
        try:
            draft_id = validate_resource_id(raw_id, label="draft id")
        except ValueError:
            return None
        body_fingerprint = self._draft_body_fingerprint(payload)
        return GmailDraftInfo(
            id=draft_id,
            thread_id=_bounded_str(payload.get("threadId") or payload.get("thread_id")),
            subject=_clean_text(payload.get("subject"), limit=998),
            to=_recipients_from_raw(payload.get("to")),
            cc=_recipients_from_raw(payload.get("cc")),
            bcc=_recipients_from_raw(payload.get("bcc")),
            view_url=_validated_gmail_view_url(payload.get("viewUrl")),
            body_fingerprint=body_fingerprint,
            created_at=_bounded_str(
                payload.get("createdDateTime") or payload.get("createdAt") or payload.get("date"),
                max_length=128,
            ),
        )

    @staticmethod
    def _body_fingerprint(content_type: str, content: str) -> str:
        normalized = content_type.strip().lower() or "text"
        return hashlib.sha256(f"{normalized}:{content}".encode()).hexdigest()

    def _input_body(self, draft: MailDraftInput) -> tuple[str, str]:
        if draft.html is not None:
            return ("html", draft.html)
        return ("text", draft.text or "")

    def _draft_body_fingerprint(self, payload: Mapping[str, Any]) -> str | None:
        body = payload.get("body")
        if isinstance(body, str):
            return self._body_fingerprint("text", body)
        body_map = _mapping(body)
        if body_map is not None and isinstance(body_map.get("content"), str):
            content_type = body_map.get("contentType")
            return self._body_fingerprint(
                content_type if isinstance(content_type, str) else "text",
                cast(str, body_map["content"]),
            )
        if isinstance(payload.get("html"), str):
            return self._body_fingerprint("html", cast(str, payload["html"]))
        plain = payload.get("plain")
        if isinstance(plain, str):
            return self._body_fingerprint("text", plain)
        return None

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    async def search(
        self,
        query: str,
        *,
        page_size: int = DEFAULT_PAGE_SIZE,
        cursor: str | None = None,
        destination: str = "local",
        purpose: str = "transient_task_context",
        disclosure_consent: bool = False,
    ) -> GmailSearchPage:
        """Bounded thread search; HTML is stripped and cursors are account-bound."""

        self._check_policy(purpose, destination, disclosure_consent)
        if isinstance(page_size, bool) or not 1 <= page_size <= MAX_PAGE_SIZE:
            raise ValueError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")
        if len(query) > 512 or any(character in query for character in ("\r", "\n", "\x00")):
            raise ValueError("query must be bounded and free of control characters")
        page_token = self._decode_cursor(cursor) if cursor is not None else None
        await self.ensure_ready()
        arguments: dict[str, Any] = {"query": query, "pageSize": page_size}
        if page_token is not None:
            arguments["pageToken"] = page_token
        result = await self._invoke("search_threads", arguments)
        if result.status is not ExternalToolStatus.SUCCEEDED:
            raise GmailInvocationError(result.status, result.error_class)
        payload = self._content_mapping(result)
        if payload is None:
            return GmailSearchPage(messages=())
        raw_items = payload.get("threads")
        if raw_items is None:
            raw_items = payload.get("messages")
        items: list[object] = cast(list[object], raw_items) if isinstance(raw_items, list) else []
        summaries: list[GmailMessageSummary] = []
        for item in items[:MAX_PAGE_SIZE]:
            mapping = _mapping(item)
            if mapping is None:
                continue
            summary = self._parse_search_summary(mapping)
            if summary is not None:
                summaries.append(summary)
        token = payload.get("nextCursor")
        if token is None:
            token = payload.get("nextPageToken")
        next_cursor: str | None = None
        if token is not None:
            inner = _bounded_str(token, max_length=1024)
            if inner is None:
                raise GmailPaginationError("provider pagination token is malformed")
            next_cursor = self._encode_cursor(inner)
        return GmailSearchPage(messages=tuple(summaries[:page_size]), next_cursor=next_cursor)

    async def get_thread(
        self,
        thread_id: str,
        *,
        destination: str = "local",
        purpose: str = "transient_task_context",
        disclosure_consent: bool = False,
    ) -> GmailThread:
        self._check_policy(purpose, destination, disclosure_consent)
        thread = validate_resource_id(thread_id, label="thread id")
        await self.ensure_ready()
        result = await self._invoke("get_thread", {"threadId": thread})
        if result.status is not ExternalToolStatus.SUCCEEDED:
            raise GmailInvocationError(result.status, result.error_class)
        payload = self._content_mapping(result)
        if payload is None:
            return GmailThread(id=thread)
        mapping = _mapping(payload.get("thread")) or payload
        raw_id = mapping.get("id") or mapping.get("threadId") or thread
        resolved_id = thread
        if isinstance(raw_id, str):
            try:
                resolved_id = validate_resource_id(raw_id, label="thread id")
            except ValueError:
                resolved_id = thread
        raw_messages = mapping.get("messages")
        messages: list[GmailMessage] = []
        if isinstance(raw_messages, list):
            for item in cast(list[object], raw_messages)[:MAX_RESULT_MESSAGES]:
                item_mapping = _mapping(item)
                if item_mapping is None:
                    continue
                parsed = self._parse_message_mapping(item_mapping)
                if parsed is not None:
                    messages.append(parsed)
        return GmailThread(
            id=resolved_id,
            subject=_clean_text(mapping.get("subject"), limit=998),
            messages=tuple(messages),
        )

    async def get_message(
        self,
        message_id: str,
        *,
        destination: str = "local",
        purpose: str = "transient_task_context",
        disclosure_consent: bool = False,
    ) -> GmailMessage:
        self._check_policy(purpose, destination, disclosure_consent)
        message = validate_resource_id(message_id, label="message id")
        await self.ensure_ready()
        result = await self._invoke("get_message", {"messageId": message})
        if result.status is not ExternalToolStatus.SUCCEEDED:
            raise GmailInvocationError(result.status, result.error_class)
        payload = self._content_mapping(result)
        if payload is None:
            return GmailMessage(id=message)
        mapping = _mapping(payload.get("message")) or payload
        parsed = self._parse_message_mapping(mapping)
        return parsed if parsed is not None else GmailMessage(id=message)

    async def _list_drafts(self, limit: int = 50) -> tuple[GmailDraftInfo, ...]:
        result = await self._invoke("list_drafts", {"maxResults": limit})
        if result.status is not ExternalToolStatus.SUCCEEDED:
            raise GmailInvocationError(result.status, result.error_class)
        payload = self._content_mapping(result)
        if payload is None:
            return ()
        raw_items = payload.get("drafts")
        if raw_items is None:
            raw_items = payload.get("items")
        items: list[object] = cast(list[object], raw_items) if isinstance(raw_items, list) else []
        drafts: list[GmailDraftInfo] = []
        for item in items[:limit]:
            mapping = _mapping(item)
            if mapping is None:
                continue
            info = self._parse_draft_info(mapping)
            if info is not None:
                drafts.append(info)
        return tuple(drafts)

    async def _get_draft(self, draft_id: str) -> GmailDraftInfo | None:
        result = await self._invoke("get_draft", {"draftId": draft_id})
        if result.status is not ExternalToolStatus.SUCCEEDED:
            raise GmailInvocationError(result.status, result.error_class)
        payload = self._content_mapping(result)
        if payload is None:
            return None
        return self._parse_draft_info(payload)

    async def list_drafts(
        self,
        *,
        limit: int = 50,
        destination: str = "local",
        purpose: str = "transient_task_context",
        disclosure_consent: bool = False,
    ) -> GmailDraftList:
        self._check_policy(purpose, destination, disclosure_consent)
        if not 1 <= limit <= MAX_EVENTS_SCAN:
            raise ValueError(f"limit must be between 1 and {MAX_EVENTS_SCAN}")
        await self.ensure_ready()
        return GmailDraftList(drafts=await self._list_drafts(limit))

    async def get_draft(
        self,
        draft_id: str,
        *,
        destination: str = "local",
        purpose: str = "transient_task_context",
        disclosure_consent: bool = False,
    ) -> GmailDraftInfo:
        self._check_policy(purpose, destination, disclosure_consent)
        validated = validate_resource_id(draft_id, label="draft id")
        await self.ensure_ready()
        info = await self._get_draft(validated)
        if info is None:
            raise GmailConnectorError("draft was not returned by get_draft")
        return info

    # ------------------------------------------------------------------
    # Draft creation and elicitation
    # ------------------------------------------------------------------

    def _create_arguments(
        self,
        draft: MailDraftInput,
        attachment_payload: list[dict[str, Any]],
    ) -> dict[str, Any]:
        fields = self._create_schema_fields
        arguments: dict[str, Any] = {
            "to": list(draft.to),
            "cc": list(draft.cc),
            "bcc": list(draft.bcc),
            "subject": draft.subject,
        }
        if "body" in fields:
            arguments["body"] = draft.html if draft.html is not None else (draft.text or "")
        if "plain" in fields and draft.text is not None:
            arguments["plain"] = draft.text
        if "html" in fields and draft.html is not None:
            arguments["html"] = draft.html
        if draft.kind is DraftKind.REPLY and draft.source_message_id is not None:
            arguments["replyToMessageId"] = draft.source_message_id
        arguments["attachments"] = attachment_payload
        return {key: value for key, value in arguments.items() if key in fields}

    def _invalid_attachment_result(
        self, draft: MailDraftInput, attachments: Sequence[GmailDraftAttachment]
    ) -> list[dict[str, Any]] | None:
        """Return provider attachment payload, or None when unsupported/invalid."""

        if not draft.attachment_refs and not attachments:
            return []
        if not draft.attachment_refs:
            return None
        if len(attachments) != len(draft.attachment_refs):
            return None
        by_ref = {attachment.ref: attachment for attachment in attachments}
        if set(by_ref) != set(draft.attachment_refs):
            return None
        total_bytes = 0
        payload: list[dict[str, Any]] = []
        for ref in draft.attachment_refs:
            attachment = by_ref[ref]
            if not _DIGEST_PATTERN.fullmatch(attachment.content_sha256):
                return None
            total_bytes += attachment.byte_size
            payload.append(
                {
                    "ref": attachment.ref,
                    "contentSha256": attachment.content_sha256,
                    "byteSize": attachment.byte_size,
                }
            )
        if total_bytes > MAX_ATTACHMENT_TOTAL_BYTES:
            return None
        return payload

    @staticmethod
    def _requires_confirmation(result: ExternalToolResult) -> bool:
        if (
            result.status is ExternalToolStatus.FAILED
            and result.error_class == _PROVIDER_CONFIRMATION_REASON
        ):
            return True
        content = result.content
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except json.JSONDecodeError:
                return False
        mapping = _mapping(content)
        if mapping is None:
            return False
        return (
            mapping.get("requiresConfirmation") is True
            or mapping.get("elicitationRequired") is True
            or mapping.get("status") == _PROVIDER_CONFIRMATION_REASON
        )

    @staticmethod
    def _confirmation_denied() -> MailDraftResult:
        return MailDraftResult(
            state=DraftState.DENIED,
            receipt=_PROVIDER_CONFIRMATION_REASON,
        )

    async def _consult_elicitation(self, draft: MailDraftInput) -> bool:
        if self._elicitation is None:
            return False
        request_id = f"gmail-draft-{uuid4().hex}"
        params: dict[str, Any] = {
            "account_id": self._binding.account_id,
            "operation": "create_draft",
            "kind": draft.kind.value,
            "recipients": list(draft.to),
        }
        request = ElicitationRequest(
            session_id=self._binding.account_id[:64],
            request_id=request_id[:128],
            continuation_token=request_id[:128],
            params=params,
        )
        decision: ElicitationDecision = await self._elicitation.request_input(request)
        if decision.accepted is not True:
            return False
        content = _mapping(decision.content)
        if content is None:
            return False
        return (
            content.get("account_id") == self._binding.account_id
            and content.get("operation") == "create_draft"
        )

    def _saved_result(self, draft: MailDraftInput, info: GmailDraftInfo) -> MailDraftResult:
        return MailDraftResult(
            state=DraftState.SAVED,
            provider_draft_id=info.id,
            thread_id=info.thread_id,
            view_url=info.view_url,
            content_ref=local_content_ref(draft),
            receipt=f"gmail-draft:{info.id}",
        )

    async def create_draft(
        self,
        draft: MailDraftInput,
        *,
        attachments: Sequence[GmailDraftAttachment] = (),
    ) -> MailDraftResult:
        """Create a provider-side Gmail draft (NEW or REPLY only). Never sends."""

        content_ref = local_content_ref(draft)
        if draft.account_id != self._binding.account_id:
            return MailDraftResult(state=DraftState.DENIED, content_ref=content_ref)
        if draft.kind is DraftKind.FORWARD:
            return MailDraftResult(state=DraftState.LOCAL_ONLY, content_ref=content_ref)
        if draft.kind is DraftKind.REPLY and not draft.source_message_id:
            return MailDraftResult(state=DraftState.DENIED, content_ref=content_ref)
        attachment_payload = self._invalid_attachment_result(draft, attachments)
        if attachment_payload is None:
            return MailDraftResult(state=DraftState.UNSUPPORTED, content_ref=content_ref)
        try:
            await self.ensure_ready()
        except GmailUnavailableError:
            return MailDraftResult(state=DraftState.LOCAL_ONLY, content_ref=content_ref)
        if not self._create_schema_supported:
            return MailDraftResult(state=DraftState.UNSUPPORTED, content_ref=content_ref)
        arguments = self._create_arguments(draft, attachment_payload)

        try:
            result = await self._invoke("create_draft", arguments, operation="create_draft")
        except QuotaExhaustedError:
            raise
        except GmailInvocationError:
            return MailDraftResult(state=DraftState.UNSUPPORTED, content_ref=content_ref)
        except ExternalServiceUnavailableError:
            return MailDraftResult(state=DraftState.LOCAL_ONLY, content_ref=content_ref)
        except ToolChangePendingReviewError:
            return MailDraftResult(state=DraftState.UNSUPPORTED, content_ref=content_ref)
        except UnknownExternalToolError:
            return MailDraftResult(state=DraftState.UNSUPPORTED, content_ref=content_ref)
        except McpAdapterError:
            return MailDraftResult(state=DraftState.UNKNOWN, content_ref=content_ref)

        if self._requires_confirmation(result):
            if not await self._consult_elicitation(draft):
                return self._confirmation_denied().model_copy(update={"content_ref": content_ref})
            try:
                result = await self._invoke("create_draft", arguments, operation="create_draft")
            except QuotaExhaustedError:
                raise
            except (McpAdapterError, GmailInvocationError):
                return MailDraftResult(state=DraftState.UNKNOWN, content_ref=content_ref)
            if self._requires_confirmation(result):
                return self._confirmation_denied().model_copy(update={"content_ref": content_ref})

        return self._interpret_create_result(draft, result)

    def _interpret_create_result(
        self, draft: MailDraftInput, result: ExternalToolResult
    ) -> MailDraftResult:
        content_ref = local_content_ref(draft)
        if result.status in {
            ExternalToolStatus.AMBIGUOUS,
            ExternalToolStatus.TIMED_OUT,
            ExternalToolStatus.CANCELLED,
        }:
            return MailDraftResult(state=DraftState.UNKNOWN, content_ref=content_ref)
        if result.status is not ExternalToolStatus.SUCCEEDED:
            return MailDraftResult(state=DraftState.FAILED, content_ref=content_ref)
        payload = self._content_mapping(result)
        if payload is None:
            return MailDraftResult(state=DraftState.UNKNOWN, content_ref=content_ref)
        info = self._parse_draft_info(payload)
        if info is None:
            return MailDraftResult(state=DraftState.UNKNOWN, content_ref=content_ref)
        return self._saved_result(draft, info)

    # ------------------------------------------------------------------
    # Reconciliation (never auto-creates a duplicate)
    # ------------------------------------------------------------------

    async def reconcile(
        self,
        draft: MailDraftInput,
        created_after: datetime,
        *,
        destination: str = "local",
        purpose: str = "transient_task_context",
        disclosure_consent: bool = False,
    ) -> MailDraftResult:
        """Find one exact matching recent draft; subject alone is never proof."""

        content_ref = local_content_ref(draft)
        if draft.account_id != self._binding.account_id:
            return MailDraftResult(state=DraftState.DENIED, content_ref=content_ref)
        self._check_policy(purpose, destination, disclosure_consent)
        if created_after.tzinfo is None:
            raise ValueError("created_after must be timezone-aware")
        threshold = created_after.astimezone(UTC)
        try:
            await self.ensure_ready()
            listed = await self._list_drafts(MAX_EVENTS_SCAN)
        except (GmailUnavailableError, GmailInvocationError, McpAdapterError):
            return MailDraftResult(state=DraftState.UNKNOWN, content_ref=content_ref)

        expected_body = self._body_fingerprint(*self._input_body(draft))
        expected_to = normalized_recipients(draft.to)
        expected_cc = normalized_recipients(draft.cc)
        expected_bcc = normalized_recipients(draft.bcc)
        matches: list[GmailDraftInfo] = []
        for summary in listed[:MAX_EVENTS_SCAN]:
            try:
                info = summary
                if info.body_fingerprint is None or info.created_at is None:
                    fetched = await self._get_draft(summary.id)
                    if fetched is None:
                        continue
                    info = fetched
            except (GmailInvocationError, McpAdapterError):
                return MailDraftResult(state=DraftState.UNKNOWN, content_ref=content_ref)
            if info.subject != draft.subject:
                continue
            if normalized_recipients(info.to) != expected_to:
                continue
            if normalized_recipients(info.cc) != expected_cc:
                continue
            if normalized_recipients(info.bcc) != expected_bcc:
                continue
            if info.body_fingerprint != expected_body:
                continue
            if info.created_at is None:
                continue
            try:
                created_at = datetime.fromisoformat(info.created_at.replace("Z", "+00:00"))
            except ValueError:
                continue
            if created_at.tzinfo is None or created_at.astimezone(UTC) < threshold:
                continue
            matches.append(info)
        if len(matches) != 1:
            return MailDraftResult(state=DraftState.UNKNOWN, content_ref=content_ref)
        return MailDraftResult(
            state=DraftState.SAVED,
            provider_draft_id=matches[0].id,
            thread_id=matches[0].thread_id,
            view_url=matches[0].view_url,
            content_ref=content_ref,
            receipt=f"gmail-draft:{matches[0].id}",
        )


class GmailDraftExecutor:
    """Trusted ``SealedEffectExecutor`` that performs one sealed Gmail draft create."""

    def __init__(
        self,
        connector: GmailMcpConnector,
        inputs: Mapping[UUID, MailDraftInput],
        *,
        utcnow: Callable[[], datetime] | None = None,
    ) -> None:
        self._connector = connector
        self._inputs = dict(inputs)
        self._utcnow = utcnow or (lambda: datetime.now(UTC))

    async def execute(self, dispatch: SealedDispatch, *, deadline: float) -> ExecutorReceipt:
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("draft dispatch started after its deadline")
        draft = self._inputs.get(dispatch.effect_id)
        if draft is None:
            raise GmailConnectorError("no approved draft input for this effect")
        result = await self._connector.create_draft(draft)
        draft_id = result.provider_draft_id
        evidence_digest = hashlib.sha256(
            f"gmail-draft:{dispatch.effect_id}:{result.state.value}:{draft_id or ''}".encode()
        ).hexdigest()
        observed_at = self._utcnow()
        provider_ref = (
            draft_id
            if draft_id is not None and _PROVIDER_REFERENCE_PATTERN.fullmatch(draft_id)
            else None
        )
        if result.state in {DraftState.SAVED, DraftState.UPDATED} and draft_id is not None:
            return ExecutorReceipt(
                outcome=ReceiptOutcome.ACCEPTED,
                evidence=EffectEvidence(
                    kind=EvidenceKind.PROVIDER_ACKNOWLEDGED,
                    evidence_digest=evidence_digest,
                    observed_at=observed_at,
                    provider_reference=provider_ref,
                ),
            )
        if result.state in {DraftState.UNKNOWN, DraftState.LOCAL_ONLY}:
            return ExecutorReceipt(
                outcome=ReceiptOutcome.UNKNOWN,
                evidence=EffectEvidence(
                    kind=EvidenceKind.DISPATCH_UNCERTAIN,
                    evidence_digest=evidence_digest,
                    observed_at=observed_at,
                    provider_reference=None,
                ),
                uncertainty_reason=UncertaintyReason.OUTBOUND_ACCEPTANCE_UNKNOWN,
            )
        return ExecutorReceipt(
            outcome=ReceiptOutcome.FAILED,
            evidence=EffectEvidence(
                kind=EvidenceKind.PROVIDER_REJECTED,
                evidence_digest=evidence_digest,
                observed_at=observed_at,
                provider_reference=provider_ref,
            ),
        )


__all__ = [
    "DEFAULT_PAGE_SIZE",
    "GMAIL_TOOL_SEMANTICS",
    "MAX_ATTACHMENT_TOTAL_BYTES",
    "MAX_PAGE_SIZE",
    "GmailConnectorError",
    "GmailDraftAttachment",
    "GmailDraftExecutor",
    "GmailDraftInfo",
    "GmailDraftList",
    "GmailInvocationError",
    "GmailMcpConnector",
    "GmailMessage",
    "GmailMessageSummary",
    "GmailPaginationError",
    "GmailPolicyError",
    "GmailScopeError",
    "GmailSearchPage",
    "GmailThread",
    "GmailUnavailableError",
]
