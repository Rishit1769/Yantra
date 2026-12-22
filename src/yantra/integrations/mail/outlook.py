"""Microsoft Graph v1.0 Outlook mail connector: bounded read/search and drafts.

Implements dream_build.md §19.1–19.3 and the normalized draft contract of §18.2.
Only bounded mailbox read/search and provider-side *draft* persistence are
exposed. There is no delivery capability: paths that would send, reply, forward,
move, copy or delete are refused by an internal route guard before any HTTP
request, any token lookup or any quota acquisition. HTML from messages is
treated as untrusted and reduced to plain text without fetching remote content.

Status: implemented and unit-tested against mocked HTTP transports. Live tenant
verification (consent, revocation, real quota pressure) remains required.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any, Final, cast
from urllib.parse import quote, urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, SecretStr

from yantra.core.errors import YantraError
from yantra.integrations.accounts.bindings import AccountBinding
from yantra.integrations.accounts.policy import ProviderDataPolicy, ScopePolicyError
from yantra.integrations.accounts.quota import ConnectorQuota, QuotaExhaustedError
from yantra.runtime.durable_effects import ExecutorReceipt, SealedDispatch
from yantra.storage.effect_contract import (
    EffectEvidence,
    EvidenceKind,
    ReceiptOutcome,
    UncertaintyReason,
)

from .drafts import (
    DraftKind,
    DraftState,
    MailDraftInput,
    MailDraftResult,
    local_content_ref,
    normalized_recipients,
    validate_resource_id,
)

GRAPH_BASE_URL: Final = "https://graph.microsoft.com/v1.0"
GRAPH_HOST: Final = "graph.microsoft.com"
MAX_PAGE_SIZE: Final = 50
DEFAULT_PAGE_SIZE: Final = 25
MAX_SEARCH_QUERY_LENGTH: Final = 512
MAX_EXTRACTED_TEXT_LENGTH: Final = 200_000
DEFAULT_RETRY_AFTER_SECONDS: Final = 60.0
MAX_RETRY_AFTER_SECONDS: Final = 86_400.0
MAX_CURSOR_LENGTH: Final = 8192

_MAIL_READWRITE_TOKEN: Final = "mail.readwrite"
_MAIL_READ_TOKENS: Final = frozenset({"mail.read", "mail.readbasic", "mail.readwrite"})
_FORBIDDEN_ROUTE_SEGMENTS: Final = frozenset(
    {"send", "sendmail", "reply", "replyall", "forward", "move", "copy", "delete"}
)
_ALLOWED_METHODS: Final = frozenset({"GET", "POST", "PATCH"})
_VIEW_HOSTS: Final = frozenset({"outlook.office.com", "outlook.office365.com", "outlook.live.com"})
_PROVIDER_REFERENCE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$")
_CHANGE_KEY_PATTERN = re.compile(r"^[A-Za-z0-9._=+/:-]{1,512}$")
_NEXT_LINK_PATH_PATTERN = re.compile(r"^/v1\.0/me/(?:mailFolders/([A-Za-z0-9._=+-]+)/)?messages$")
_SEARCH_SELECT: Final = "id,subject,from,receivedDateTime,isDraft,conversationId,changeKey"
_MESSAGE_SELECT: Final = (
    "id,subject,from,toRecipients,ccRecipients,bccRecipients,body,isDraft,changeKey,"
    "conversationId,receivedDateTime,webLink"
)
_DRAFT_LIST_SELECT: Final = (
    "id,subject,isDraft,createdDateTime,toRecipients,ccRecipients,bccRecipients,body,"
    "conversationId,webLink,changeKey"
)
_MAX_MESSAGE_LIST: Final = 100


class OutlookConnectorError(YantraError):
    """Base error for the Outlook Graph connector."""

    code = "outlook_connector_error"


class OutlookForbiddenOperationError(OutlookConnectorError):
    """A delivery or non-draft mutation route was refused before dispatch."""

    code = "outlook_forbidden_operation"


class OutlookScopeError(OutlookConnectorError):
    """The account binding requests a prohibited scope such as Mail.Send."""

    code = "outlook_scope_prohibited"


class OutlookPaginationError(OutlookConnectorError):
    """A pagination cursor or nextLink failed validation."""

    code = "outlook_pagination_error"


class OutlookResponseError(OutlookConnectorError):
    """The provider returned an unexpected or malformed response."""

    code = "outlook_response_error"


class OutlookUnavailableError(OutlookConnectorError):
    """Graph was unavailable (503 or transport-level connect failure)."""

    code = "outlook_unavailable"


class OutlookRateLimitedError(OutlookConnectorError):
    """Graph returned 429; Retry-After has been recorded on the quota permit."""

    code = "outlook_rate_limited"


class OutlookMessageSummary(BaseModel):
    """Minimal bounded search result summary; no body is returned."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    subject: str
    sender: str | None = None
    received_at: str | None = None
    is_draft: bool = False
    conversation_id: str | None = None


class OutlookSearchPage(BaseModel):
    """One bounded page of search results with an opaque account-bound cursor."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    messages: tuple[OutlookMessageSummary, ...]
    next_cursor: str | None = None


class OutlookMessage(BaseModel):
    """Normalized message with untrusted HTML already reduced to plain text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    subject: str
    sender: str | None = None
    to: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    bcc: tuple[str, ...] = ()
    text: str
    is_draft: bool = False
    change_key: str | None = None
    conversation_id: str | None = None
    received_at: str | None = None
    web_link: str | None = None


def _mapping(value: object) -> Mapping[str, Any] | None:
    """Narrow an arbitrary JSON value to a typed string-keyed mapping."""

    if isinstance(value, Mapping):
        return cast(Mapping[str, Any], value)
    return None


class _TextExtractor(HTMLParser):
    """Conservative stdlib HTML-to-text extractor; never follows links or loads media."""

    _SKIP_TAGS = frozenset({"script", "style", "head", "title", "noscript"})
    _BLOCK_TAGS = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "blockquote"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        lowered = tag.lower()
        if lowered in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and lowered in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth == 0 and lowered in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def html_to_text(html: str) -> str:
    """Reduce untrusted HTML to bounded plain text without fetching anything."""

    extractor = _TextExtractor()
    try:
        extractor.feed(html)
        extractor.close()
    except Exception:
        # A malformed document still yields whatever bounded text was collected.
        pass
    raw = extractor.text()
    lines = [" ".join(line.split()) for line in raw.splitlines()]
    joined = "\n".join(line for line in lines if line)
    return joined[:MAX_EXTRACTED_TEXT_LENGTH]


def _scope_token(scope: str) -> str:
    return scope.strip().lower().rsplit("/", 1)[-1]


def _provider_reference(value: str | None) -> str | None:
    if value is None or not _PROVIDER_REFERENCE_PATTERN.fullmatch(value):
        return None
    return value


def _validated_view_url(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    if any(character in value for character in ("\r", "\n", "\x00")):
        return None
    parsed = urlsplit(value)
    if parsed.scheme != "https" or parsed.username is not None or parsed.password is not None:
        return None
    host = (parsed.hostname or "").lower()
    if host not in _VIEW_HOSTS:
        return None
    return value


def _parse_retry_after(header_value: str | None) -> float:
    if header_value is None:
        return DEFAULT_RETRY_AFTER_SECONDS
    try:
        seconds = float(header_value.strip())
    except ValueError:
        return DEFAULT_RETRY_AFTER_SECONDS
    if seconds != seconds or seconds < 0:  # NaN or negative
        return DEFAULT_RETRY_AFTER_SECONDS
    return min(seconds, MAX_RETRY_AFTER_SECONDS)


def _extract_addresses(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    entries = cast(list[object], raw)
    addresses: list[str] = []
    for entry in entries:
        entry_mapping = _mapping(entry)
        if entry_mapping is None:
            continue
        email = _mapping(entry_mapping.get("emailAddress"))
        if email is None:
            continue
        address = email.get("address")
        if (
            isinstance(address, str)
            and address
            and len(address) <= 254
            and not any(character in address for character in ("\r", "\n", "\x00"))
        ):
            addresses.append(address)
    return tuple(addresses)


def _extract_sender(raw: object) -> str | None:
    sender_mapping = _mapping(raw)
    if sender_mapping is None:
        return None
    addresses = _extract_addresses([sender_mapping])
    return addresses[0] if addresses else None


def _body_payload(draft: MailDraftInput) -> dict[str, str]:
    if draft.html is not None:
        return {"contentType": "HTML", "content": draft.html}
    return {"contentType": "Text", "content": draft.text or ""}


def _body_fingerprint(content_type: str, content: str) -> str:
    normalized_type = content_type.strip().lower() or "text"
    return hashlib.sha256(f"{normalized_type}:{content}".encode()).hexdigest()


def _recipients_payload(addresses: tuple[str, ...]) -> list[dict[str, dict[str, str]]]:
    return [{"emailAddress": {"address": address}} for address in addresses]


def _draft_message_payload(draft: MailDraftInput) -> dict[str, Any]:
    return {
        "subject": draft.subject,
        "body": _body_payload(draft),
        "toRecipients": _recipients_payload(draft.to),
        "ccRecipients": _recipients_payload(draft.cc),
        "bccRecipients": _recipients_payload(draft.bcc),
    }


class OutlookMailConnector:
    """Bounded Microsoft Graph Outlook read/search and draft connector."""

    def __init__(
        self,
        binding: AccountBinding,
        token_provider: Callable[[str], Awaitable[SecretStr]],
        http: httpx.AsyncClient,
        quota: ConnectorQuota,
    ) -> None:
        if binding.provider != "microsoft":
            raise OutlookConnectorError("Outlook connector requires a microsoft account binding")
        try:
            ProviderDataPolicy().validate_requested_scopes("microsoft", binding.granted_scopes)
        except ScopePolicyError as exc:
            raise OutlookScopeError(
                "Outlook binding requests a prohibited scope such as Mail.Send"
            ) from exc
        self._binding = binding
        self._token_provider = token_provider
        self._http = http
        self._quota = quota

    @property
    def binding(self) -> AccountBinding:
        return self._binding

    def _has_scope(self, accepted_tokens: frozenset[str]) -> bool:
        return any(_scope_token(scope) in accepted_tokens for scope in self._binding.granted_scopes)

    # ------------------------------------------------------------------
    # Route guard and HTTP request seam
    # ------------------------------------------------------------------

    def _validate_target(self, method: str, url: str) -> None:
        """Refuse delivery/mutation routes and foreign origins before anything runs."""

        upper = method.upper()
        if upper not in _ALLOWED_METHODS:
            raise OutlookForbiddenOperationError(
                f"HTTP method {upper} is not allowed by the Outlook draft connector"
            )
        parsed = urlsplit(url)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != GRAPH_HOST:
            raise OutlookForbiddenOperationError("request target is not Microsoft Graph v1.0")
        if parsed.username is not None or parsed.password is not None or parsed.port is not None:
            raise OutlookForbiddenOperationError("request target carries forbidden authority")
        path = parsed.path
        if not path.startswith("/v1.0/me/"):
            raise OutlookForbiddenOperationError("request path is outside the /me mailbox scope")
        segments = [segment.lower() for segment in path.split("/") if segment]
        for segment in segments:
            if segment in _FORBIDDEN_ROUTE_SEGMENTS:
                raise OutlookForbiddenOperationError(
                    "delivery and unrelated mailbox mutation routes are permanently refused"
                )

    def _build_url(self, path_or_url: str) -> str:
        if path_or_url.startswith("https://"):
            return path_or_url
        if not path_or_url.startswith("/") or path_or_url.startswith("//"):
            raise OutlookConnectorError("request path must be an absolute Graph path")
        return f"{GRAPH_BASE_URL}{path_or_url}"

    async def _request(
        self,
        method: str,
        path_or_url: str,
        *,
        operation: str = "request",
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """Guard, authorize, quota-limit and dispatch one Graph request."""

        url = self._build_url(path_or_url)
        self._validate_target(method, url)
        access_token: SecretStr = await self._token_provider(self._binding.account_id)
        permit = await self._quota.acquire(self._binding.account_key, operation)
        try:
            request_headers: dict[str, str] = {
                "Authorization": f"Bearer {access_token.get_secret_value()}",
                "Accept": "application/json",
            }
            if json_body is not None:
                request_headers["Content-Type"] = "application/json"
            if headers:
                for name, value in headers.items():
                    request_headers[name] = value
            response = await self._http.request(
                method.upper(),
                url,
                params=params,
                json=json_body,
                headers=request_headers,
            )
            if response.status_code == 429:
                permit.record_retry_after(_parse_retry_after(response.headers.get("Retry-After")))
                raise OutlookRateLimitedError("Microsoft Graph rate limited the request")
            return response
        finally:
            permit.release()

    # ------------------------------------------------------------------
    # Cursor and pagination validation
    # ------------------------------------------------------------------

    def _validate_next_link(self, next_link: str) -> str:
        if (
            not next_link
            or len(next_link) > 4096
            or any(character in next_link for character in ("\r", "\n", "\x00"))
        ):
            raise OutlookPaginationError("pagination link is malformed")
        parsed = urlsplit(next_link)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != GRAPH_HOST:
            raise OutlookPaginationError("pagination link has a foreign origin")
        if parsed.username is not None or parsed.password is not None or parsed.port is not None:
            raise OutlookPaginationError("pagination link carries forbidden authority")
        if _NEXT_LINK_PATH_PATTERN.fullmatch(parsed.path) is None:
            raise OutlookPaginationError("pagination link is outside the permitted messages path")
        self._validate_target("GET", next_link)
        return next_link

    def _encode_cursor(self, next_link: str) -> str:
        payload = json.dumps(
            {"account": self._binding.account_id, "url": next_link},
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")

    def _decode_cursor(self, cursor: str) -> str:
        if not cursor or len(cursor) > MAX_CURSOR_LENGTH:
            raise OutlookPaginationError("cursor is malformed")
        padding = "=" * (-len(cursor) % 4)
        try:
            decoded = base64.urlsafe_b64decode(cursor + padding)
            raw_payload: object = json.loads(decoded.decode("utf-8"))
        except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise OutlookPaginationError("cursor is malformed") from exc
        payload = _mapping(raw_payload)
        if payload is None:
            raise OutlookPaginationError("cursor is malformed")
        account = payload.get("account")
        url = payload.get("url")
        if not isinstance(account, str) or account != self._binding.account_id:
            raise OutlookPaginationError("cursor belongs to a different account binding")
        if not isinstance(url, str):
            raise OutlookPaginationError("cursor is malformed")
        return self._validate_next_link(url)

    @staticmethod
    def _json_object(response: httpx.Response) -> dict[str, Any]:
        try:
            raw_payload: object = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise OutlookResponseError("Microsoft Graph returned invalid JSON") from exc
        payload = _mapping(raw_payload)
        if payload is None:
            raise OutlookResponseError("Microsoft Graph returned an unexpected response shape")
        return dict(payload)

    # ------------------------------------------------------------------
    # Read and search
    # ------------------------------------------------------------------

    async def search(
        self,
        query: str,
        *,
        folder: str | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
        cursor: str | None = None,
    ) -> OutlookSearchPage:
        """Bounded mailbox search; returns minimal fields and an account-bound cursor."""

        if isinstance(page_size, bool) or not 1 <= page_size <= MAX_PAGE_SIZE:
            raise ValueError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")
        if len(query) > MAX_SEARCH_QUERY_LENGTH or any(
            character in query for character in ("\r", "\n", "\x00")
        ):
            raise ValueError("query must be bounded and free of control characters")
        if folder is not None:
            validate_resource_id(folder, label="folder id")
        if not self._has_scope(_MAIL_READ_TOKENS):
            raise OutlookScopeError("search requires a mail read scope")

        params: dict[str, str] | None = None
        if cursor is not None:
            url = self._decode_cursor(cursor)
        else:
            if folder is not None:
                quoted_folder = quote(folder, safe="")
                url = f"{GRAPH_BASE_URL}/me/mailFolders/{quoted_folder}/messages"
            else:
                url = f"{GRAPH_BASE_URL}/me/messages"
            params = {"$top": str(page_size), "$select": _SEARCH_SELECT}
            if query:
                escaped = query.replace("\\", "\\\\").replace('"', '\\"')
                params["$search"] = f'"{escaped}"'

        response = await self._request(
            "GET",
            url,
            operation="search_messages",
            params=params,
        )
        if response.status_code == 503:
            raise OutlookUnavailableError("Microsoft Graph is unavailable")
        if response.status_code != 200:
            raise OutlookResponseError(
                f"Microsoft Graph search failed with status {response.status_code}"
            )
        payload = self._json_object(response)
        raw_messages = payload.get("value")
        if not isinstance(raw_messages, list):
            raise OutlookResponseError("Microsoft Graph search response lacks a value list")
        summaries: list[OutlookMessageSummary] = []
        for item in cast(list[object], raw_messages)[:_MAX_MESSAGE_LIST]:
            item_mapping = _mapping(item)
            if item_mapping is None:
                continue
            raw_id = item_mapping.get("id")
            if not isinstance(raw_id, str):
                continue
            try:
                message_id = validate_resource_id(raw_id, label="message id")
            except ValueError:
                continue
            subject = item_mapping.get("subject")
            draft_flag = item_mapping.get("isDraft")
            conversation_id = item_mapping.get("conversationId")
            received_at = item_mapping.get("receivedDateTime")
            summaries.append(
                OutlookMessageSummary(
                    id=message_id,
                    subject=subject if isinstance(subject, str) else "",
                    sender=_extract_sender(item_mapping.get("from")),
                    received_at=received_at if isinstance(received_at, str) else None,
                    is_draft=draft_flag is True,
                    conversation_id=conversation_id if isinstance(conversation_id, str) else None,
                )
            )
        next_link = payload.get("@odata.nextLink")
        next_cursor: str | None = None
        if next_link is not None:
            if not isinstance(next_link, str):
                raise OutlookPaginationError("pagination link is malformed")
            next_cursor = self._encode_cursor(self._validate_next_link(next_link))
        return OutlookSearchPage(messages=tuple(summaries), next_cursor=next_cursor)

    async def get_message(self, message_id: str) -> OutlookMessage:
        """Fetch one message, returning plain text only (HTML is untrusted)."""

        validated_id = validate_resource_id(message_id, label="message id")
        if not self._has_scope(_MAIL_READ_TOKENS):
            raise OutlookScopeError("get_message requires a mail read scope")
        url = f"{GRAPH_BASE_URL}/me/messages/{quote(validated_id, safe='')}"
        response = await self._request(
            "GET",
            url,
            operation="get_message",
            params={"$select": _MESSAGE_SELECT},
        )
        if response.status_code == 503:
            raise OutlookUnavailableError("Microsoft Graph is unavailable")
        if response.status_code != 200:
            raise OutlookResponseError(
                f"Microsoft Graph get message failed with status {response.status_code}"
            )
        payload = self._json_object(response)
        return self._parse_message(payload, fallback_id=validated_id)

    def _parse_message(self, payload: Mapping[str, Any], *, fallback_id: str) -> OutlookMessage:
        raw_id = payload.get("id")
        message_id = fallback_id
        if isinstance(raw_id, str):
            try:
                message_id = validate_resource_id(raw_id, label="message id")
            except ValueError:
                message_id = fallback_id
        body = _mapping(payload.get("body"))
        text = ""
        if body is not None:
            raw_content = body.get("content")
            raw_type = body.get("contentType")
            if isinstance(raw_content, str):
                content_type = raw_type if isinstance(raw_type, str) else "text"
                if content_type.strip().lower() == "html":
                    text = html_to_text(raw_content)
                else:
                    text = raw_content[:MAX_EXTRACTED_TEXT_LENGTH]
        subject = payload.get("subject")
        change_key = payload.get("changeKey")
        conversation_id = payload.get("conversationId")
        received_at = payload.get("receivedDateTime")
        return OutlookMessage(
            id=message_id,
            subject=subject if isinstance(subject, str) else "",
            sender=_extract_sender(payload.get("from")),
            to=_extract_addresses(payload.get("toRecipients")),
            cc=_extract_addresses(payload.get("ccRecipients")),
            bcc=_extract_addresses(payload.get("bccRecipients")),
            text=text,
            is_draft=payload.get("isDraft") is True,
            change_key=change_key if isinstance(change_key, str) else None,
            conversation_id=conversation_id if isinstance(conversation_id, str) else None,
            received_at=received_at if isinstance(received_at, str) else None,
            web_link=_validated_view_url(payload.get("webLink")),
        )

    # ------------------------------------------------------------------
    # Draft persistence
    # ------------------------------------------------------------------

    def _denied(self, draft: MailDraftInput) -> MailDraftResult:
        return MailDraftResult(state=DraftState.DENIED, content_ref=local_content_ref(draft))

    def _draft_scope_block(self, draft: MailDraftInput) -> MailDraftResult | None:
        if draft.account_id != self._binding.account_id:
            return self._denied(draft)
        if draft.attachment_refs:
            return MailDraftResult(
                state=DraftState.UNSUPPORTED, content_ref=local_content_ref(draft)
            )
        if not self._has_scope(frozenset({_MAIL_READWRITE_TOKEN})):
            return self._denied(draft)
        return None

    def _unknown_from_response(self, draft: MailDraftInput) -> MailDraftResult:
        return MailDraftResult(state=DraftState.UNKNOWN, content_ref=local_content_ref(draft))

    def _local_only(self, draft: MailDraftInput) -> MailDraftResult:
        return MailDraftResult(state=DraftState.LOCAL_ONLY, content_ref=local_content_ref(draft))

    def _saved_result(
        self,
        draft: MailDraftInput,
        payload: Mapping[str, Any],
        *,
        state: DraftState,
    ) -> MailDraftResult:
        raw_id = payload.get("id")
        if not isinstance(raw_id, str):
            return self._unknown_from_response(draft)
        try:
            draft_id = validate_resource_id(raw_id, label="draft id")
        except ValueError:
            return self._unknown_from_response(draft)
        draft_flag = payload.get("isDraft")
        if draft_flag is not True:
            if draft_flag is False:
                return MailDraftResult(
                    state=DraftState.FAILED, content_ref=local_content_ref(draft)
                )
            return MailDraftResult(
                state=DraftState.UNKNOWN,
                provider_draft_id=draft_id,
                content_ref=local_content_ref(draft),
            )
        thread_id = payload.get("conversationId")
        return MailDraftResult(
            state=state,
            provider_draft_id=draft_id,
            thread_id=thread_id if isinstance(thread_id, str) and len(thread_id) <= 512 else None,
            view_url=_validated_view_url(payload.get("webLink")),
            content_ref=local_content_ref(draft),
            receipt=f"graph-draft:{draft_id}",
        )

    async def create_draft(self, draft: MailDraftInput) -> MailDraftResult:
        """Create a provider-side draft (NEW/REPLY/FORWARD). Never sends."""

        blocked = self._draft_scope_block(draft)
        if blocked is not None:
            return blocked
        try:
            if draft.kind is DraftKind.NEW:
                response = await self._request(
                    "POST",
                    f"{GRAPH_BASE_URL}/me/messages",
                    operation="create_draft",
                    json_body=_draft_message_payload(draft),
                )
                return self._handle_create_response(draft, response)
            source_id = draft.source_message_id
            if source_id is None:
                return self._denied(draft)
            validated_source = validate_resource_id(source_id, label="source_message_id")
            action = "createReply" if draft.kind is DraftKind.REPLY else "createForward"
            response = await self._request(
                "POST",
                f"{GRAPH_BASE_URL}/me/messages/{quote(validated_source, safe='')}/{action}",
                operation="create_draft",
                json_body={},
            )
            created = self._handle_create_response(draft, response)
            if created.state not in {DraftState.SAVED, DraftState.UPDATED}:
                return created
            provider_draft_id = created.provider_draft_id
            if provider_draft_id is None:
                return self._unknown_from_response(draft)
            try:
                return await self._patch_draft(
                    draft,
                    provider_draft_id=provider_draft_id,
                    if_match=None,
                    state_on_success=DraftState.SAVED,
                    thread_id=created.thread_id,
                    view_url=created.view_url,
                )
            except (OutlookRateLimitedError, QuotaExhaustedError):
                # The provider draft exists but its content update did not
                # complete; report UNKNOWN with its id for user review.
                return MailDraftResult(
                    state=DraftState.UNKNOWN,
                    provider_draft_id=provider_draft_id,
                    content_ref=local_content_ref(draft),
                )
            except (httpx.TimeoutException, httpx.TransportError):
                return MailDraftResult(
                    state=DraftState.UNKNOWN,
                    provider_draft_id=provider_draft_id,
                    content_ref=local_content_ref(draft),
                )
        except OutlookRateLimitedError:
            return MailDraftResult(state=DraftState.FAILED, content_ref=local_content_ref(draft))
        except QuotaExhaustedError:
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            return self._local_only(draft)
        except (httpx.TimeoutException, httpx.TransportError):
            return self._unknown_from_response(draft)
        except OutlookResponseError:
            return self._unknown_from_response(draft)

    def _handle_create_response(
        self, draft: MailDraftInput, response: httpx.Response
    ) -> MailDraftResult:
        if response.status_code == 503:
            return self._local_only(draft)
        if response.status_code in {200, 201}:
            try:
                payload = self._json_object(response)
            except OutlookResponseError:
                return self._unknown_from_response(draft)
            return self._saved_result(draft, payload, state=DraftState.SAVED)
        if 400 <= response.status_code < 500:
            return MailDraftResult(state=DraftState.FAILED, content_ref=local_content_ref(draft))
        return self._unknown_from_response(draft)

    async def _patch_draft(
        self,
        draft: MailDraftInput,
        *,
        provider_draft_id: str,
        if_match: str | None,
        state_on_success: DraftState,
        thread_id: str | None = None,
        view_url: str | None = None,
    ) -> MailDraftResult:
        headers: dict[str, str] | None = None
        if if_match is not None:
            headers = {"If-Match": if_match}
        response = await self._request(
            "PATCH",
            f"{GRAPH_BASE_URL}/me/messages/{quote(provider_draft_id, safe='')}",
            operation="update_draft" if state_on_success is DraftState.UPDATED else "create_draft",
            json_body=_draft_message_payload(draft),
            headers=headers,
        )
        if response.status_code == 412:
            return MailDraftResult(
                state=DraftState.CONFLICT,
                provider_draft_id=provider_draft_id,
                content_ref=local_content_ref(draft),
            )
        if response.status_code == 503:
            return MailDraftResult(
                state=DraftState.UNKNOWN,
                provider_draft_id=provider_draft_id,
                content_ref=local_content_ref(draft),
            )
        if response.status_code == 200:
            try:
                payload = self._json_object(response)
            except OutlookResponseError:
                return MailDraftResult(
                    state=DraftState.UNKNOWN,
                    provider_draft_id=provider_draft_id,
                    content_ref=local_content_ref(draft),
                )
            result = self._saved_result(draft, payload, state=state_on_success)
            if result.state in {DraftState.SAVED, DraftState.UPDATED}:
                return result.model_copy(
                    update={
                        "thread_id": (
                            result.thread_id if result.thread_id is not None else thread_id
                        ),
                        "view_url": result.view_url if result.view_url is not None else view_url,
                    }
                )
            if result.state is DraftState.FAILED:
                return result.model_copy(update={"provider_draft_id": provider_draft_id})
            return result
        if 400 <= response.status_code < 500:
            return MailDraftResult(
                state=DraftState.FAILED,
                provider_draft_id=provider_draft_id,
                content_ref=local_content_ref(draft),
            )
        return MailDraftResult(
            state=DraftState.UNKNOWN,
            provider_draft_id=provider_draft_id,
            content_ref=local_content_ref(draft),
        )

    async def update_draft(self, draft: MailDraftInput) -> MailDraftResult:
        """Edit an existing draft after confirming draft status and version."""

        blocked = self._draft_scope_block(draft)
        if blocked is not None:
            return blocked
        if draft.draft_id is None:
            return self._denied(draft)
        draft_id = validate_resource_id(draft.draft_id, label="draft_id")
        url = f"{GRAPH_BASE_URL}/me/messages/{quote(draft_id, safe='')}"
        try:
            current_response = await self._request(
                "GET",
                url,
                operation="update_draft",
                params={"$select": "id,isDraft,changeKey"},
            )
        except OutlookRateLimitedError:
            return MailDraftResult(
                state=DraftState.FAILED,
                provider_draft_id=draft_id,
                content_ref=local_content_ref(draft),
            )
        except OutlookUnavailableError:
            return self._local_only(draft)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            return self._local_only(draft)
        except (httpx.TimeoutException, httpx.TransportError):
            return self._unknown_from_response(draft)

        if current_response.status_code == 503:
            return self._local_only(draft)
        if current_response.status_code != 200:
            return MailDraftResult(
                state=DraftState.FAILED,
                provider_draft_id=draft_id,
                content_ref=local_content_ref(draft),
            )
        try:
            current = self._json_object(current_response)
        except OutlookResponseError:
            return MailDraftResult(
                state=DraftState.FAILED,
                provider_draft_id=draft_id,
                content_ref=local_content_ref(draft),
            )
        if current.get("isDraft") is not True:
            return MailDraftResult(
                state=DraftState.FAILED,
                provider_draft_id=draft_id,
                content_ref=local_content_ref(draft),
            )
        raw_change_key = current.get("changeKey")
        current_version = (
            raw_change_key
            if isinstance(raw_change_key, str) and _CHANGE_KEY_PATTERN.fullmatch(raw_change_key)
            else None
        )
        if draft.expected_version is not None and (
            current_version is None or current_version != draft.expected_version
        ):
            return MailDraftResult(
                state=DraftState.CONFLICT,
                provider_draft_id=draft_id,
                content_ref=local_content_ref(draft),
            )
        try:
            return await self._patch_draft(
                draft,
                provider_draft_id=draft_id,
                if_match=current_version,
                state_on_success=DraftState.UPDATED,
            )
        except OutlookRateLimitedError:
            return MailDraftResult(
                state=DraftState.FAILED,
                provider_draft_id=draft_id,
                content_ref=local_content_ref(draft),
            )
        except (httpx.TimeoutException, httpx.TransportError):
            return MailDraftResult(
                state=DraftState.UNKNOWN,
                provider_draft_id=draft_id,
                content_ref=local_content_ref(draft),
            )

    # ------------------------------------------------------------------
    # Reconciliation (never auto-creates a duplicate)
    # ------------------------------------------------------------------

    async def reconcile(self, draft: MailDraftInput, created_after: datetime) -> MailDraftResult:
        """Find one exact matching recent draft; never treat subject alone as proof."""

        if draft.account_id != self._binding.account_id:
            return self._denied(draft)
        if not self._has_scope(_MAIL_READ_TOKENS):
            return self._denied(draft)
        if created_after.tzinfo is None:
            raise ValueError("created_after must be timezone-aware")
        threshold = created_after.astimezone(UTC)
        params = {
            "$top": "50",
            "$select": _DRAFT_LIST_SELECT,
            "$filter": f"createdDateTime ge {threshold.strftime('%Y-%m-%dT%H:%M:%SZ')}",
        }
        try:
            response = await self._request(
                "GET",
                f"{GRAPH_BASE_URL}/me/mailFolders/drafts/messages",
                operation="reconcile_drafts",
                params=params,
            )
        except (OutlookRateLimitedError, OutlookUnavailableError):
            return self._unknown_from_response(draft)
        except (httpx.TimeoutException, httpx.TransportError):
            return self._unknown_from_response(draft)
        if response.status_code != 200:
            return self._unknown_from_response(draft)
        try:
            payload = self._json_object(response)
        except OutlookResponseError:
            return self._unknown_from_response(draft)
        raw_messages = payload.get("value")
        if not isinstance(raw_messages, list):
            return self._unknown_from_response(draft)

        expected_body = _body_payload(draft)
        expected_fingerprint = _body_fingerprint(
            expected_body["contentType"], expected_body["content"]
        )
        expected_to = normalized_recipients(draft.to)
        expected_cc = normalized_recipients(draft.cc)
        expected_bcc = normalized_recipients(draft.bcc)

        matches: list[Mapping[str, Any]] = []
        for item in cast(list[object], raw_messages):
            item_mapping = _mapping(item)
            if item_mapping is None or item_mapping.get("isDraft") is not True:
                continue
            if item_mapping.get("subject") != draft.subject:
                continue
            if normalized_recipients(_extract_addresses(item_mapping.get("toRecipients"))) != (
                expected_to
            ):
                continue
            if normalized_recipients(_extract_addresses(item_mapping.get("ccRecipients"))) != (
                expected_cc
            ):
                continue
            if normalized_recipients(_extract_addresses(item_mapping.get("bccRecipients"))) != (
                expected_bcc
            ):
                continue
            created_raw = item_mapping.get("createdDateTime")
            if not isinstance(created_raw, str):
                continue
            try:
                created_at = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
            except ValueError:
                continue
            if created_at.tzinfo is None or created_at.astimezone(UTC) < threshold:
                continue
            body = _mapping(item_mapping.get("body"))
            if body is None:
                continue
            raw_content = body.get("content")
            raw_type = body.get("contentType")
            if not isinstance(raw_content, str):
                continue
            content_type = raw_type if isinstance(raw_type, str) else "text"
            if _body_fingerprint(content_type, raw_content) != expected_fingerprint:
                continue
            matches.append(item_mapping)

        if len(matches) != 1:
            return MailDraftResult(state=DraftState.UNKNOWN, content_ref=local_content_ref(draft))
        match = matches[0]
        raw_id = match.get("id")
        if not isinstance(raw_id, str):
            return self._unknown_from_response(draft)
        try:
            draft_id = validate_resource_id(raw_id, label="draft id")
        except ValueError:
            return self._unknown_from_response(draft)
        thread_id = match.get("conversationId")
        return MailDraftResult(
            state=DraftState.SAVED,
            provider_draft_id=draft_id,
            thread_id=thread_id if isinstance(thread_id, str) and len(thread_id) <= 512 else None,
            view_url=_validated_view_url(match.get("webLink")),
            content_ref=local_content_ref(draft),
            receipt=f"graph-draft:{draft_id}",
        )


class OutlookDraftExecutor:
    """Trusted ``SealedEffectExecutor`` that performs one sealed draft create.

    The host supplies the exact pre-approved ``MailDraftInput`` keyed by the
    committed effect id; the executor never invents or widens an effect.
    """

    def __init__(
        self,
        connector: OutlookMailConnector,
        inputs: Mapping[UUID, MailDraftInput],
        *,
        utcnow: Callable[[], datetime] | None = None,
    ) -> None:
        self._connector = connector
        self._inputs = dict(inputs)
        self._utcnow = utcnow or (lambda: datetime.now(UTC))

    async def execute(self, dispatch: SealedDispatch, *, deadline: float) -> ExecutorReceipt:
        """Create exactly the approved draft and report bounded receipt evidence."""

        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("draft dispatch started after its deadline")
        draft = self._inputs.get(dispatch.effect_id)
        if draft is None:
            raise OutlookConnectorError("no approved draft input for this effect")
        result = await self._connector.create_draft(draft)
        draft_id = result.provider_draft_id
        evidence_digest = hashlib.sha256(
            f"outlook-draft:{dispatch.effect_id}:{result.state.value}:{draft_id or ''}".encode()
        ).hexdigest()
        observed_at = self._utcnow()
        if result.state in {DraftState.SAVED, DraftState.UPDATED} and draft_id is not None:
            return ExecutorReceipt(
                outcome=ReceiptOutcome.ACCEPTED,
                evidence=EffectEvidence(
                    kind=EvidenceKind.PROVIDER_ACKNOWLEDGED,
                    evidence_digest=evidence_digest,
                    observed_at=observed_at,
                    provider_reference=_provider_reference(draft_id),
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
                provider_reference=_provider_reference(draft_id),
            ),
        )


__all__ = [
    "DEFAULT_PAGE_SIZE",
    "GRAPH_BASE_URL",
    "MAX_PAGE_SIZE",
    "OutlookConnectorError",
    "OutlookDraftExecutor",
    "OutlookForbiddenOperationError",
    "OutlookMailConnector",
    "OutlookMessage",
    "OutlookMessageSummary",
    "OutlookPaginationError",
    "OutlookRateLimitedError",
    "OutlookResponseError",
    "OutlookScopeError",
    "OutlookSearchPage",
    "OutlookUnavailableError",
    "html_to_text",
]
