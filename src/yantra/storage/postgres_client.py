"""Bounded authenticated Python client for the v1 persistence service wire API.

The optional TypeScript/Prisma service owns PostgreSQL. This module is only a
transport-faithful client for the operations published in
``infra/persistence-service/contracts/openapi.v1.json``: health, capability
negotiation, session create/read, message reference append/list, run create/read,
run transition, event reference append/list and exact checkpoint read.

It is deliberately not a ``Storage`` adapter. Wire messages are reference-only
(``contentRef``/``payloadRef``), so a client of this boundary cannot claim the
in-memory or SQLite storage contract, which carries full message content. The
optional PostgreSQL backend never becomes mandatory: nothing here is imported
by the default runtime, and no PostgreSQL driver is added.

Security posture:

* HTTPS is required; TLS verification is on and ambient proxy configuration is
  ignored when the internal HTTPX client is built.
* Redirects are never followed; every route is fixed and every identifier is a
  validated UUID interpolated into the path.
* The workload token is obtained per request from an injected host supplier
  inside the request's single absolute deadline, validated against the
  service's bounded ASCII bearer syntax before the header is built, and placed
  only in the ``Authorization`` header. It is never in a URL, never stored on
  the client and never surfaced in representations or errors.
* Request and response bodies are bounded, waits are bounded, response shape and
  schema version are validated, and owner/tenant expectations come from the
  trusted :class:`~yantra.core.identity.Principal`. Requests ask for an identity
  encoding and a compressed or oversized response is rejected before it is
  decoded, so the raw byte bound holds.

A timed-out mutation is ambiguous: the service may have committed it. The
client never retries implicitly and raises :class:`PostgresTimeoutError` with
``operation_may_have_committed`` so the caller can reconcile through the
operation's idempotency key instead of duplicating work. A mutation whose reply
arrived but could not be trusted (oversized, compressed, malformed or
schema-inconsistent) raises :class:`PostgresProtocolError` with the same flag.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from collections.abc import Awaitable, Mapping
from datetime import datetime
from typing import Any, Final, Literal, Protocol, Self, cast
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

from yantra.core.errors import RecordNotFoundError, StorageConflictError, StorageError
from yantra.core.identity import Principal
from yantra.core.messages import MessageRole, ProvenanceSource
from yantra.core.states import RunState

# Numeric/string API version and the string version of every data envelope.
WIRE_SCHEMA_VERSION: Final = "1"
API_VERSION: Final = "1"
# The service rejects bodies over 1 MiB of UTF-8; the client enforces that
# before sending rather than relying on the remote 413.
MAX_REQUEST_BYTES: Final = 1_048_576
# Matches the service's bounded list response.
MAX_RESPONSE_BYTES: Final = 1_048_576
MAX_PAGE_LIMIT: Final = 200
DEFAULT_PAGE_LIMIT: Final = 50
DEFAULT_TIMEOUT_SECONDS: Final = 30.0
MAX_TIMEOUT_SECONDS: Final = 300.0
# Mirrors the service's bearer-token bound (``MAX_TOKEN_LENGTH`` in
# ``infra/persistence-service/src/auth.ts``); a longer value is refused locally
# instead of being transmitted and rejected with a remote 401.
MAX_BEARER_TOKEN_LENGTH: Final = 8_192

_EVENT_TYPE_PATTERN: Final = r"^[a-z][a-z0-9_.-]{0,127}$"
_SHA256_HEX_PATTERN: Final = r"^[0-9a-f]{64}$"
_OPAQUE_REFERENCE_PATTERN: Final = r"^[a-z][a-z0-9+.-]{0,31}:[A-Za-z0-9_.:/-]{1,479}$"
_IDEMPOTENCY_KEY_PATTERN: Final = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
# The service accepts one non-empty, whitespace-free single-line token. HTTP
# header values can only carry visible ASCII, so a token with a control,
# whitespace or non-ASCII character can never round-trip and is rejected before
# the header is constructed.
_VISIBLE_ASCII_TOKEN = re.compile(r"[\x21-\x7e]+")

# Only these error codes may be copied from a service response. Anything else
# is discarded so an arbitrary upstream string is never surfaced.
_SAFE_SERVICE_CODES: Final = frozenset(
    {
        "invalid_request",
        "payload_too_large",
        "unsupported_api_version",
        "method_not_allowed",
        "unauthenticated",
        "forbidden",
        "insufficient_scope",
        "identity_mismatch",
        "not_found",
        "conflict",
        "persistence_unavailable",
        "internal_error",
        # HTTPS listener transport codes (documented in persistence-service.md).
        "request_timeout",
        "service_overloaded",
        "bad_request",
    }
)


class TokenSupplier(Protocol):
    """Host-supplied source of the current workload bearer token.

    The supplier is called once per request, inside that request's absolute
    deadline. An asynchronous supplier is awaited within the same deadline, so a
    slow credential lookup cannot extend the configured wait; if it times out
    nothing has been transmitted and the failure is a non-committing
    :class:`PostgresTimeoutError`.

    A synchronous supplier is trusted host code and is called directly on the
    event loop. It must be local and non-blocking (for example a read from
    already-loaded memory); a blocking or unbounded synchronous supplier cannot
    be interrupted by the client deadline.
    """

    def __call__(self) -> str | Awaitable[str]: ...


class PostgresClientError(StorageError):
    """Base class for stable persistence-client failures."""

    code = "postgres_client_error"

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        service_error_code: str | None = None,
    ) -> None:
        self.http_status = http_status
        self.service_error_code = _safe_service_code(service_error_code)
        super().__init__(message)


class PostgresAuthorizationError(PostgresClientError):
    """Authentication was rejected or the caller/record is out of scope."""

    code = "postgres_authorization_error"


class PostgresNotFoundError(RecordNotFoundError, PostgresClientError):
    """The record is absent in the authenticated owner/tenant scope."""

    code = "postgres_not_found"


class PostgresConflictError(StorageConflictError, PostgresClientError):
    """A write conflicted with committed state or an idempotency key."""

    code = "postgres_conflict"


class PostgresRequestError(PostgresClientError):
    """The service rejected the request as structurally invalid or too large."""

    code = "postgres_request_error"


class PostgresUnavailableError(PostgresClientError):
    """The persistence backend is unreachable or unavailable."""

    code = "postgres_unavailable"


class PostgresServerError(PostgresClientError):
    """The service reported an unhandled internal failure."""

    code = "postgres_server_error"


class PostgresTransportError(PostgresClientError):
    """The HTTP transport failed before a usable response was received."""

    code = "postgres_transport_error"

    def __init__(
        self,
        message: str,
        *,
        operation_may_have_committed: bool = False,
        http_status: int | None = None,
        service_error_code: str | None = None,
    ) -> None:
        self.operation_may_have_committed = operation_may_have_committed
        super().__init__(message, http_status=http_status, service_error_code=service_error_code)


class PostgresTimeoutError(PostgresClientError):
    """The bounded wait expired; a mutation may already have committed."""

    code = "postgres_timeout"

    def __init__(
        self,
        message: str,
        *,
        operation_may_have_committed: bool,
        http_status: int | None = None,
        service_error_code: str | None = None,
    ) -> None:
        # A retryable read does not change state; a timed-out mutation does.
        self.operation_may_have_committed = operation_may_have_committed
        self.retryable = not operation_may_have_committed
        super().__init__(message, http_status=http_status, service_error_code=service_error_code)


class PostgresProtocolError(PostgresClientError):
    """The service returned a malformed, redirected or incompatible response.

    ``operation_may_have_committed`` is true when a mutating request was already
    transmitted and the unusable response arrived afterwards: the service may
    have committed the write even though its reply could not be trusted. The
    caller must reconcile through the operation's idempotency key rather than
    assume the mutation failed.
    """

    code = "postgres_protocol_error"

    def __init__(
        self,
        message: str,
        *,
        operation_may_have_committed: bool = False,
        http_status: int | None = None,
        service_error_code: str | None = None,
    ) -> None:
        self.operation_may_have_committed = operation_may_have_committed
        super().__init__(message, http_status=http_status, service_error_code=service_error_code)


def _safe_service_code(value: str | None) -> str | None:
    if value is None or value not in _SAFE_SERVICE_CODES:
        return None
    return value


def _validate_bearer_token(token: object) -> str:
    """Return a usable bearer token or raise the generic redacted failure.

    The rules mirror ``BearerTokenAuthenticator`` in the service: exactly one
    non-empty, whitespace-free token of at most :data:`MAX_BEARER_TOKEN_LENGTH`
    characters, restricted here to visible ASCII because anything else cannot be
    carried in an HTTP header. The message never includes the rejected value.
    """
    if not isinstance(token, str) or not 0 < len(token) <= MAX_BEARER_TOKEN_LENGTH:
        raise PostgresAuthorizationError("persistence workload token is unavailable")
    if _VISIBLE_ASCII_TOKEN.fullmatch(token) is None:
        raise PostgresAuthorizationError("persistence workload token is unavailable")
    return token


def _require_wire_version(value: str) -> str:
    if value != WIRE_SCHEMA_VERSION:
        raise ValueError("unsupported persistence wire schema version")
    return value


def _require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value


class _WireModel(BaseModel):
    """Strict camelCase wire model; unknown fields are rejected."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
        frozen=True,
    )


class ServiceHealth(_WireModel):
    """Unauthenticated readiness payload; ``schemaVersion`` is numeric here."""

    status: str = Field(pattern=r"^ok$")
    service: str = Field(pattern=r"^yantra-persistence-service$")
    schema_version: int = Field(ge=0)

    @field_validator("schema_version")
    @classmethod
    def _version_is_one(cls, value: int) -> int:
        if value != 1:
            raise ValueError("unsupported persistence API version")
        return value


class ServiceSession(_WireModel):
    """Owner-scoped session record returned by the service."""

    session_id: UUID
    owner_id: UUID
    tenant_id: UUID
    version: int = Field(ge=0, le=2**63 - 1)
    retention_policy: str = Field(min_length=1, max_length=128)
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def _timestamps_are_aware(cls, value: datetime) -> datetime:
        return _require_aware(value)


class ServiceMessage(_WireModel):
    """Reference-only message record; content lives behind ``content_ref``."""

    message_id: UUID
    session_id: UUID
    run_id: UUID | None = None
    ordinal: int = Field(ge=1, le=2**63 - 1)
    role: MessageRole
    content_ref: str = Field(min_length=1, max_length=512)
    provenance: ProvenanceSource | None = None
    sensitivity: str = Field(min_length=1, max_length=64)
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def _timestamp_is_aware(cls, value: datetime) -> datetime:
        return _require_aware(value)


class ServiceEvent(_WireModel):
    """Reference-only ordered run event returned by the service."""

    event_id: UUID
    run_id: UUID
    session_id: UUID
    sequence: int = Field(ge=1, le=2**63 - 1)
    type: str = Field(pattern=_EVENT_TYPE_PATTERN)
    schema_version: str
    occurred_at: datetime
    actor: str | None = Field(default=None, max_length=256)
    payload_ref: str | None = Field(default=None, max_length=512)

    @field_validator("schema_version")
    @classmethod
    def _version_is_supported(cls, value: str) -> str:
        return _require_wire_version(value)

    @field_validator("occurred_at")
    @classmethod
    def _timestamp_is_aware(cls, value: datetime) -> datetime:
        return _require_aware(value)


class ServiceRun(_WireModel):
    """Authorized run snapshot with state version and event cursor."""

    run_id: UUID
    session_id: UUID
    owner_id: UUID
    tenant_id: UUID
    definition_version: str = Field(min_length=1, max_length=256)
    state: RunState
    state_version: int = Field(ge=0, le=2**63 - 1)
    deadline: datetime | None = None
    budget: dict[str, JsonValue] | None = None
    event_cursor: int = Field(ge=0, le=2**63 - 1)
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def _timestamps_are_aware(cls, value: datetime) -> datetime:
        return _require_aware(value)

    @field_validator("deadline")
    @classmethod
    def _deadline_is_aware(cls, value: datetime | None) -> datetime | None:
        return None if value is None else _require_aware(value)


class ServiceTransitionResult(_WireModel):
    """Committed run transition, or the original result for an exact replay."""

    run_id: UUID
    session_id: UUID
    state: RunState
    version: int = Field(ge=1, le=2**63 - 1)
    event_sequence: int = Field(ge=1, le=2**63 - 1)
    checkpoint_id: UUID | None
    idempotency_key: str = Field(pattern=_IDEMPOTENCY_KEY_PATTERN)
    request_digest: str = Field(pattern=_SHA256_HEX_PATTERN)
    replayed: bool
    committed_at: datetime

    @field_validator("committed_at")
    @classmethod
    def _timestamp_is_aware(cls, value: datetime) -> datetime:
        return _require_aware(value)


class ServiceCapabilities(_WireModel):
    """Authenticated advertisement of the guarantees the backend implements.

    This is a description of implemented behaviour, not a readiness probe:
    ``GET /v1/health`` remains the liveness route. ``schema_version`` is the
    backend persistence schema the service reports; this client does not pin it
    here because compatibility (expired or unknown) is a caller decision made by
    :class:`~yantra.storage.transitions.PersistenceCapabilities`.
    """

    durable: bool
    atomic_transitions: bool
    durable_effect_journal: bool
    keyword_search: bool
    vector_search: bool
    distributed_leases: bool
    # Strict: the advertisement is a machine-negotiated contract, so a string
    # "1" is a contract violation rather than something to coerce.
    schema_version: int = Field(strict=True, ge=0, le=2**63 - 1)


class ServiceCheckpoint(_WireModel):
    """One committed safe-boundary checkpoint, already scoped to its run."""

    checkpoint_id: UUID
    run_id: UUID
    state_version: int = Field(ge=0, le=2**63 - 1)
    event_cursor: int = Field(ge=1, le=2**63 - 1)
    digest: str = Field(pattern=_SHA256_HEX_PATTERN)
    state_ref: str | None = Field(default=None, pattern=_OPAQUE_REFERENCE_PATTERN)
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def _timestamp_is_aware(cls, value: datetime) -> datetime:
        return _require_aware(value)


class _SessionEnvelope(_WireModel):
    schema_version: str
    session: ServiceSession

    @field_validator("schema_version")
    @classmethod
    def _version_is_supported(cls, value: str) -> str:
        return _require_wire_version(value)


class _MessageEnvelope(_WireModel):
    schema_version: str
    message: ServiceMessage

    @field_validator("schema_version")
    @classmethod
    def _version_is_supported(cls, value: str) -> str:
        return _require_wire_version(value)


class _MessageListEnvelope(_WireModel):
    schema_version: str
    session_id: UUID
    messages: tuple[ServiceMessage, ...] = Field(max_length=MAX_PAGE_LIMIT)
    count: int = Field(ge=0, le=MAX_PAGE_LIMIT)

    @field_validator("schema_version")
    @classmethod
    def _version_is_supported(cls, value: str) -> str:
        return _require_wire_version(value)

    @model_validator(mode="after")
    def _count_matches(self) -> Self:
        if self.count != len(self.messages):
            raise ValueError("message count does not match the returned page")
        return self


class _RunEnvelope(_WireModel):
    schema_version: str
    run: ServiceRun

    @field_validator("schema_version")
    @classmethod
    def _version_is_supported(cls, value: str) -> str:
        return _require_wire_version(value)


class _EventEnvelope(_WireModel):
    schema_version: str
    event: ServiceEvent

    @field_validator("schema_version")
    @classmethod
    def _version_is_supported(cls, value: str) -> str:
        return _require_wire_version(value)


class _EventListEnvelope(_WireModel):
    schema_version: str
    run_id: UUID
    events: tuple[ServiceEvent, ...] = Field(max_length=MAX_PAGE_LIMIT)
    count: int = Field(ge=0, le=MAX_PAGE_LIMIT)

    @field_validator("schema_version")
    @classmethod
    def _version_is_supported(cls, value: str) -> str:
        return _require_wire_version(value)

    @model_validator(mode="after")
    def _count_matches(self) -> Self:
        if self.count != len(self.events):
            raise ValueError("event count does not match the returned page")
        return self


class _TransitionEnvelope(_WireModel):
    schema_version: str
    transition: ServiceTransitionResult

    @field_validator("schema_version")
    @classmethod
    def _version_is_supported(cls, value: str) -> str:
        return _require_wire_version(value)


class _CapabilitiesEnvelope(_WireModel):
    schema_version: str
    capabilities: ServiceCapabilities

    @field_validator("schema_version")
    @classmethod
    def _version_is_supported(cls, value: str) -> str:
        return _require_wire_version(value)


class _CheckpointEnvelope(_WireModel):
    schema_version: str
    checkpoint: ServiceCheckpoint

    @field_validator("schema_version")
    @classmethod
    def _version_is_supported(cls, value: str) -> str:
        return _require_wire_version(value)


class EventReference(_WireModel):
    """Reference fields for one event appended to a run."""

    event_id: UUID
    sequence: int = Field(ge=1, le=2**63 - 1)
    type: str = Field(pattern=_EVENT_TYPE_PATTERN)
    schema_version: str = WIRE_SCHEMA_VERSION
    occurred_at: datetime | None = None
    actor: str | None = Field(default=None, min_length=1, max_length=256)
    payload_ref: str | None = Field(default=None, min_length=1, max_length=512)
    owner_id: UUID | None = None
    tenant_id: UUID | None = None

    @field_validator("schema_version")
    @classmethod
    def _version_is_supported(cls, value: str) -> str:
        return _require_wire_version(value)


class AdmissionEventReference(_WireModel):
    """Optional ``run.created`` admission event for run creation."""

    event_id: UUID | None = None
    sequence: Literal[1] = 1
    type: Literal["run.created"] = "run.created"
    schema_version: str = WIRE_SCHEMA_VERSION
    occurred_at: datetime | None = None
    actor: str | None = Field(default=None, min_length=1, max_length=256)
    payload_ref: str | None = Field(default=None, min_length=1, max_length=512)

    @field_validator("schema_version")
    @classmethod
    def _version_is_supported(cls, value: str) -> str:
        return _require_wire_version(value)


class TransitionCheckpointReference(_WireModel):
    """Opaque safe-boundary checkpoint reference sent with a transition."""

    checkpoint_id: UUID
    run_id: UUID | None = None
    state_version: int | None = Field(default=None, ge=0, le=2**63 - 1)
    event_cursor: int | None = Field(default=None, ge=1, le=2**63 - 1)
    digest: str = Field(pattern=_SHA256_HEX_PATTERN)
    state_ref: str | None = Field(default=None, pattern=_OPAQUE_REFERENCE_PATTERN)


class _CreateSessionRequest(_WireModel):
    session_id: UUID | None = None
    retention_policy: str = Field(min_length=1, max_length=128)
    owner_id: UUID | None = None
    tenant_id: UUID | None = None


class _AppendMessageRequest(_WireModel):
    message_id: UUID
    role: MessageRole
    content_ref: str = Field(min_length=1, max_length=512)
    sensitivity: str = Field(min_length=1, max_length=64)
    provenance: ProvenanceSource | None = None
    run_id: UUID | None = None
    owner_id: UUID | None = None
    tenant_id: UUID | None = None


class _CreateRunRequest(_WireModel):
    run_id: UUID | None = None
    session_id: UUID
    definition_version: str = Field(min_length=1, max_length=256)
    deadline: datetime | None = None
    budget: dict[str, JsonValue] | None = None
    event: AdmissionEventReference | None = None
    owner_id: UUID | None = None
    tenant_id: UUID | None = None


class _RunTransitionRequest(_WireModel):
    schema_version: str = WIRE_SCHEMA_VERSION
    run_id: UUID | None = None
    session_id: UUID | None = None
    current_state: RunState
    next_state: RunState
    expected_version: int = Field(ge=0, le=2**63 - 1)
    next_version: int | None = Field(default=None, ge=1, le=2**63 - 1)
    expected_event_sequence: int = Field(ge=1, le=2**63 - 1)
    event: EventReference
    checkpoint: TransitionCheckpointReference | None = None
    idempotency_key: str = Field(pattern=_IDEMPOTENCY_KEY_PATTERN)
    owner_id: UUID | None = None
    tenant_id: UUID | None = None

    @field_validator("schema_version")
    @classmethod
    def _version_is_supported(cls, value: str) -> str:
        return _require_wire_version(value)

    @model_validator(mode="after")
    def _coherent(self) -> Self:
        if self.next_version is not None and self.next_version != self.expected_version + 1:
            raise ValueError("nextVersion must equal expectedVersion + 1")
        if self.expected_version == 0 and self.current_state != RunState.CREATED:
            raise ValueError("version 0 is only coherent with the created state")
        if self.event.sequence != self.expected_event_sequence:
            raise ValueError("event sequence must equal expectedEventSequence")
        return self


def _validate_response[WireModelT: BaseModel](
    model: type[WireModelT],
    payload: Mapping[str, JsonValue],
    *,
    operation_may_have_committed: bool = False,
) -> WireModelT:
    try:
        return model.model_validate(payload)
    except ValidationError:
        raise PostgresProtocolError(
            "persistence service response did not match the v1 contract",
            operation_may_have_committed=operation_may_have_committed,
        ) from None


def _encode_json(body: Mapping[str, object], limit: int) -> bytes:
    try:
        encoded = json.dumps(
            body,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError):
        raise PostgresRequestError("persistence request body is not JSON-serializable") from None
    if len(encoded) > limit:
        raise PostgresRequestError("persistence request body exceeds the configured limit")
    return encoded


def _parse_object(
    body: bytes, *, operation_may_have_committed: bool = False
) -> dict[str, JsonValue]:
    try:
        decoded: Any = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PostgresProtocolError(
            "persistence service returned invalid JSON",
            operation_may_have_committed=operation_may_have_committed,
        ) from None
    if not isinstance(decoded, dict):
        raise PostgresProtocolError(
            "persistence service returned an unexpected JSON root",
            operation_may_have_committed=operation_may_have_committed,
        )
    return cast("dict[str, JsonValue]", decoded)


def _try_parse_object(body: bytes) -> dict[str, JsonValue] | None:
    try:
        decoded: Any = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(decoded, dict):
        return None
    return cast("dict[str, JsonValue]", decoded)


def _service_error_code(payload: Mapping[str, JsonValue] | None) -> str | None:
    if payload is None:
        return None
    error_raw = payload.get("error")
    if not isinstance(error_raw, dict):
        return None
    error = cast("dict[str, JsonValue]", error_raw)
    code = error.get("code")
    return code if isinstance(code, str) else None


def _validate_base_url(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("persistence service base URL must be a non-empty string")
    try:
        parsed = urlsplit(value)
        _ = parsed.port  # Validate the port before passing the origin to HTTPX.
    except ValueError:
        raise ValueError("persistence service origin is malformed") from None
    if parsed.scheme != "https":
        raise ValueError("persistence service base URL must use HTTPS")
    if not parsed.hostname:
        raise ValueError("persistence service base URL must include a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("persistence service base URL must not embed credentials")
    if "?" in value or "#" in value:
        raise ValueError("persistence service base URL must not include a query or fragment")
    if parsed.path not in ("", "/"):
        raise ValueError("persistence service base URL must be an origin without a path")
    return value.rstrip("/")


def _path_id(value: object) -> str:
    if not isinstance(value, UUID):
        raise PostgresRequestError("persistence route identifier must be a UUID")
    return str(value)


def _validate_page_cursor(value: int) -> int:
    if isinstance(value, bool) or value < 0:
        raise ValueError("page cursor must be a non-negative integer")
    return value


def _validate_page_limit(value: int) -> int:
    if isinstance(value, bool) or not 1 <= value <= MAX_PAGE_LIMIT:
        raise ValueError(f"page limit must be between 1 and {MAX_PAGE_LIMIT}")
    return value


class PostgresServiceClient:
    """Bounded async client for the authenticated v1 persistence service.

    The client is bound to one trusted :class:`Principal`. Owner and tenant are
    sent only as cross-check assertions and every returned session/run is
    verified against the same principal. It does not implement ``Storage`` and
    returns reference-only wire records.
    """

    def __init__(
        self,
        base_url: str,
        *,
        principal: Principal,
        token_supplier: TokenSupplier,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_request_bytes: int = MAX_REQUEST_BYTES,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self._base_url = _validate_base_url(base_url)
        if not callable(token_supplier):
            raise ValueError("token_supplier must be callable")
        if not 0.0 < timeout_seconds <= MAX_TIMEOUT_SECONDS:
            raise ValueError(
                f"timeout_seconds must be greater than 0 and at most {MAX_TIMEOUT_SECONDS}"
            )
        if max_request_bytes < 1 or max_request_bytes > MAX_REQUEST_BYTES:
            raise ValueError(f"max_request_bytes must be between 1 and {MAX_REQUEST_BYTES}")
        if max_response_bytes < 1 or max_response_bytes > MAX_RESPONSE_BYTES:
            raise ValueError(f"max_response_bytes must be between 1 and {MAX_RESPONSE_BYTES}")
        self._principal = principal
        self._token_supplier = token_supplier
        self._timeout_seconds = timeout_seconds
        self._max_request_bytes = max_request_bytes
        self._max_response_bytes = max_response_bytes
        # The transport policy is fixed here: verification on, no redirects and
        # no ambient proxy/credential configuration from the environment.
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            verify=True,
            timeout=httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, 10.0)),
            headers={
                "Accept": "application/json",
                "X-Yantra-Api-Version": API_VERSION,
            },
        )

    @property
    def base_url(self) -> str:
        """Return the validated service origin this client talks to."""
        return self._base_url

    @property
    def principal(self) -> Principal:
        """Return the trusted principal this client is scoped to."""
        return self._principal

    @property
    def follows_redirects(self) -> bool:
        """Return whether the fixed transport follows redirects (always false)."""
        return self._client.follow_redirects

    @property
    def trusts_environment(self) -> bool:
        """Return whether ambient proxy configuration is used (always false)."""
        return self._client.trust_env

    def __repr__(self) -> str:
        # Never include a token or Authorization header here.
        return f"PostgresServiceClient(base_url={self._base_url!r})"

    async def aclose(self) -> None:
        """Close the owned HTTPX client."""
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    # -- health ---------------------------------------------------------

    async def health(self) -> ServiceHealth:
        """Read the unauthenticated readiness payload without sending a token."""
        payload = await self._request("GET", "/v1/health", authenticated=False)
        return _validate_response(ServiceHealth, payload)

    # -- capabilities ---------------------------------------------------

    async def get_capabilities(self) -> ServiceCapabilities:
        """Read the authenticated advertisement of implemented guarantees.

        This is a distinct route from readiness: ``/v1/health`` stays
        unauthenticated and only says the service is up, while this route
        requires ``events:read`` and describes the durable surface a runtime may
        negotiate before admission (dream_build.md 12.1). Nothing here caches
        the answer; a deployment change is observed on the next call.
        """
        payload = await self._request("GET", "/v1/capabilities")
        return _validate_response(_CapabilitiesEnvelope, payload).capabilities

    # -- checkpoints ----------------------------------------------------

    async def get_checkpoint(self, run_id: UUID, checkpoint_id: UUID) -> ServiceCheckpoint:
        """Read one committed safe boundary scoped to this run and checkpoint.

        The service applies owner/tenant scoping and returns the same 404 for a
        checkpoint that is absent, foreign or attached to another run, so the
        client cannot probe for boundaries it may not see. The returned
        identifiers are still re-checked against the request: a reply describing
        any other boundary is a protocol error and never mapped as this one.
        """
        payload = await self._request(
            "GET",
            f"/v1/runs/{_path_id(run_id)}/checkpoints/{_path_id(checkpoint_id)}",
        )
        checkpoint = _validate_response(_CheckpointEnvelope, payload).checkpoint
        if checkpoint.run_id != run_id or checkpoint.checkpoint_id != checkpoint_id:
            raise PostgresProtocolError("persistence service returned a different checkpoint")
        return checkpoint

    # -- sessions -------------------------------------------------------

    async def create_session(
        self,
        *,
        retention_policy: str,
        session_id: UUID | None = None,
    ) -> ServiceSession:
        """Create an owner-scoped session and return the committed record."""
        request = _CreateSessionRequest(
            session_id=session_id,
            retention_policy=retention_policy,
            owner_id=self._principal.owner_id,
            tenant_id=self._principal.tenant_id,
        )
        payload = await self._request(
            "POST",
            "/v1/sessions",
            body=self._body(request),
            mutation=True,
        )
        session = _validate_response(
            _SessionEnvelope, payload, operation_may_have_committed=True
        ).session
        self._require_scope(session.owner_id, session.tenant_id)
        return session

    async def get_session(self, session_id: UUID) -> ServiceSession:
        """Read an authorized session or raise :class:`PostgresNotFoundError`."""
        payload = await self._request("GET", f"/v1/sessions/{_path_id(session_id)}")
        session = _validate_response(_SessionEnvelope, payload).session
        if session.session_id != session_id:
            raise PostgresProtocolError("persistence service returned a different session")
        self._require_scope(session.owner_id, session.tenant_id)
        return session

    # -- messages (reference-only) --------------------------------------

    async def append_message(
        self,
        session_id: UUID,
        *,
        message_id: UUID,
        role: MessageRole,
        content_ref: str,
        sensitivity: str,
        provenance: ProvenanceSource | None = None,
        run_id: UUID | None = None,
    ) -> ServiceMessage:
        """Append one reference-only message and return its allocated ordinal."""
        request = _AppendMessageRequest(
            message_id=message_id,
            role=role,
            content_ref=content_ref,
            sensitivity=sensitivity,
            provenance=provenance,
            run_id=run_id,
            owner_id=self._principal.owner_id,
            tenant_id=self._principal.tenant_id,
        )
        payload = await self._request(
            "POST",
            f"/v1/sessions/{_path_id(session_id)}/messages",
            body=self._body(request),
            mutation=True,
        )
        message = _validate_response(
            _MessageEnvelope, payload, operation_may_have_committed=True
        ).message
        if message.session_id != session_id:
            raise PostgresProtocolError(
                "persistence service returned a different session",
                operation_may_have_committed=True,
            )
        if run_id is not None and message.run_id != run_id:
            raise PostgresProtocolError(
                "persistence service returned a different run",
                operation_may_have_committed=True,
            )
        return message

    async def list_messages(
        self,
        session_id: UUID,
        *,
        after_ordinal: int = 0,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> tuple[ServiceMessage, ...]:
        """List a bounded message page in append order."""
        cursor = _validate_page_cursor(after_ordinal)
        page = _validate_page_limit(limit)
        payload = await self._request(
            "GET",
            f"/v1/sessions/{_path_id(session_id)}/messages",
            params={"afterOrdinal": str(cursor), "limit": str(page)},
        )
        envelope = _validate_response(_MessageListEnvelope, payload)
        if envelope.session_id != session_id:
            raise PostgresProtocolError("persistence service returned a different session")
        return envelope.messages

    # -- runs -----------------------------------------------------------

    async def create_run(
        self,
        *,
        session_id: UUID,
        definition_version: str,
        run_id: UUID | None = None,
        deadline: datetime | None = None,
        budget: dict[str, JsonValue] | None = None,
        admission: AdmissionEventReference | None = None,
    ) -> ServiceRun:
        """Create a run in ``created`` state with its admission event."""
        request = _CreateRunRequest(
            run_id=run_id,
            session_id=session_id,
            definition_version=definition_version,
            deadline=deadline,
            budget=budget,
            event=admission,
            owner_id=self._principal.owner_id,
            tenant_id=self._principal.tenant_id,
        )
        payload = await self._request(
            "POST",
            "/v1/runs",
            body=self._body(request),
            mutation=True,
        )
        run = _validate_response(_RunEnvelope, payload, operation_may_have_committed=True).run
        if run.session_id != session_id:
            raise PostgresProtocolError(
                "persistence service returned a different session",
                operation_may_have_committed=True,
            )
        if run_id is not None and run.run_id != run_id:
            raise PostgresProtocolError(
                "persistence service returned a different run",
                operation_may_have_committed=True,
            )
        self._require_scope(run.owner_id, run.tenant_id)
        return run

    async def get_run(self, run_id: UUID) -> ServiceRun:
        """Read an authorized run snapshot or raise :class:`PostgresNotFoundError`."""
        payload = await self._request("GET", f"/v1/runs/{_path_id(run_id)}")
        run = _validate_response(_RunEnvelope, payload).run
        if run.run_id != run_id:
            raise PostgresProtocolError("persistence service returned a different run")
        self._require_scope(run.owner_id, run.tenant_id)
        return run

    # -- transitions ----------------------------------------------------

    async def transition_run(
        self,
        run_id: UUID,
        *,
        current_state: RunState,
        next_state: RunState,
        expected_version: int,
        expected_event_sequence: int,
        event_id: UUID,
        event_type: str,
        idempotency_key: str,
        occurred_at: datetime | None = None,
        actor: str | None = None,
        payload_ref: str | None = None,
        next_version: int | None = None,
        session_id: UUID | None = None,
        checkpoint: TransitionCheckpointReference | None = None,
    ) -> ServiceTransitionResult:
        """Commit one CAS transition with its event, optional checkpoint and receipt.

        The service owns the receipt and canonical digest. The client validates
        the committed shape and that it describes the requested transition. A
        repeated canonical request returns ``replayed=True`` with the original
        result; reusing the key with a different payload is a
        :class:`PostgresConflictError`.
        """
        expected_next_version = expected_version + 1 if next_version is None else next_version
        event = EventReference(
            event_id=event_id,
            sequence=expected_event_sequence,
            type=event_type,
            occurred_at=occurred_at,
            actor=actor,
            payload_ref=payload_ref,
        )
        request = _RunTransitionRequest(
            run_id=run_id,
            session_id=session_id,
            current_state=current_state,
            next_state=next_state,
            expected_version=expected_version,
            next_version=next_version,
            expected_event_sequence=expected_event_sequence,
            event=event,
            checkpoint=checkpoint,
            idempotency_key=idempotency_key,
            owner_id=self._principal.owner_id,
            tenant_id=self._principal.tenant_id,
        )
        payload = await self._request(
            "POST",
            f"/v1/runs/{_path_id(run_id)}/transitions",
            body=self._body(request),
            mutation=True,
        )
        result = _validate_response(
            _TransitionEnvelope, payload, operation_may_have_committed=True
        ).transition
        if result.run_id != run_id:
            raise PostgresProtocolError(
                "persistence service returned a different run",
                operation_may_have_committed=True,
            )
        if session_id is not None and result.session_id != session_id:
            raise PostgresProtocolError(
                "persistence service returned a different session",
                operation_may_have_committed=True,
            )
        if result.idempotency_key != idempotency_key:
            raise PostgresProtocolError(
                "persistence service returned a different idempotency key",
                operation_may_have_committed=True,
            )
        if result.state != next_state:
            raise PostgresProtocolError(
                "persistence service returned a different state",
                operation_may_have_committed=True,
            )
        if result.version != expected_next_version:
            raise PostgresProtocolError(
                "persistence service returned a different version",
                operation_may_have_committed=True,
            )
        if result.event_sequence != expected_event_sequence:
            raise PostgresProtocolError(
                "persistence service returned a different event sequence",
                operation_may_have_committed=True,
            )
        if checkpoint is not None and result.checkpoint_id != checkpoint.checkpoint_id:
            raise PostgresProtocolError(
                "persistence service returned a different checkpoint",
                operation_may_have_committed=True,
            )
        return result

    # -- events (reference-only) ----------------------------------------

    async def append_event(
        self,
        run_id: UUID,
        *,
        event_id: UUID,
        sequence: int,
        event_type: str,
        occurred_at: datetime | None = None,
        actor: str | None = None,
        payload_ref: str | None = None,
    ) -> ServiceEvent:
        """Append the exact next per-run event reference."""
        request = EventReference(
            event_id=event_id,
            sequence=sequence,
            type=event_type,
            occurred_at=occurred_at,
            actor=actor,
            payload_ref=payload_ref,
            owner_id=self._principal.owner_id,
            tenant_id=self._principal.tenant_id,
        )
        payload = await self._request(
            "POST",
            f"/v1/runs/{_path_id(run_id)}/events",
            body=self._body(request),
            mutation=True,
        )
        event = _validate_response(_EventEnvelope, payload, operation_may_have_committed=True).event
        if event.run_id != run_id:
            raise PostgresProtocolError(
                "persistence service returned a different run",
                operation_may_have_committed=True,
            )
        return event

    async def list_events(
        self,
        run_id: UUID,
        *,
        after_sequence: int = 0,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> tuple[ServiceEvent, ...]:
        """List a bounded event page in sequence order."""
        cursor = _validate_page_cursor(after_sequence)
        page = _validate_page_limit(limit)
        payload = await self._request(
            "GET",
            f"/v1/runs/{_path_id(run_id)}/events",
            params={"afterSequence": str(cursor), "limit": str(page)},
        )
        envelope = _validate_response(_EventListEnvelope, payload)
        if envelope.run_id != run_id:
            raise PostgresProtocolError("persistence service returned a different run")
        return envelope.events

    # -- internals ------------------------------------------------------

    def _require_scope(self, owner_id: UUID, tenant_id: UUID) -> None:
        if (owner_id, tenant_id) != (self._principal.owner_id, self._principal.tenant_id):
            raise PostgresAuthorizationError(
                "persistence service returned a record outside the authenticated scope"
            )

    @staticmethod
    def _body(request: BaseModel) -> dict[str, JsonValue]:
        return cast(
            "dict[str, JsonValue]",
            request.model_dump(by_alias=True, mode="json", exclude_none=True),
        )

    async def _resolve_token(self) -> str:
        try:
            token = self._token_supplier()
            if inspect.isawaitable(token):
                token = await token
        except TimeoutError:
            # A supplier with its own deadline expired before anything was sent;
            # no request can have been transmitted, so nothing may have committed.
            raise PostgresTimeoutError(
                "persistence workload token acquisition timed out",
                operation_may_have_committed=False,
            ) from None
        except Exception:
            raise PostgresAuthorizationError("persistence workload token is unavailable") from None
        return _validate_bearer_token(token)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, object] | None = None,
        params: Mapping[str, str] | None = None,
        mutation: bool = False,
        authenticated: bool = True,
    ) -> dict[str, JsonValue]:
        headers: dict[str, str] = {
            "X-Yantra-Api-Version": API_VERSION,
            # Ask for an identity (unencoded) body: the client bounds the raw
            # bytes it reads and refuses a compressed response rather than let
            # HTTPX expand a small compressed payload past that bound.
            "Accept-Encoding": "identity",
        }
        content: bytes | None = None
        if body is not None:
            content = _encode_json(body, self._max_request_bytes)
            headers["Content-Type"] = "application/json"

        # One absolute deadline covers token acquisition, connect, send and the
        # bounded response read. ``request_dispatched`` records whether the
        # request was handed to the transport, so a deadline that expires while
        # only local work was pending is never reported as a possible commit.
        request_dispatched = False
        status: int
        body_bytes: bytes
        try:
            async with asyncio.timeout(self._timeout_seconds):
                if authenticated:
                    token = await self._resolve_token()
                    # The token is used once here and never stored on the client.
                    headers["Authorization"] = f"Bearer {token}"
                request_dispatched = True
                async with self._client.stream(
                    method,
                    path,
                    headers=headers,
                    params=params,
                    content=content,
                    timeout=httpx.Timeout(
                        self._timeout_seconds, connect=min(self._timeout_seconds, 10.0)
                    ),
                ) as response:
                    status = response.status_code
                    try:
                        body_bytes = await self._read_bounded(response, mutation=mutation)
                    except PostgresProtocolError:
                        # A non-2xx status stays authoritative even when its error
                        # body cannot be trusted; the mapping is preserved without
                        # an optional service code. A 2xx body is the result, so an
                        # unusable one must surface.
                        if 200 <= status < 300:
                            raise
                        body_bytes = b""
        except TimeoutError:
            raise PostgresTimeoutError(
                "persistence service request exceeded its deadline",
                operation_may_have_committed=mutation if request_dispatched else False,
            ) from None
        except (httpx.ConnectTimeout, httpx.PoolTimeout):
            raise PostgresTransportError(
                "persistence service connection timed out",
                operation_may_have_committed=False,
            ) from None
        except httpx.TimeoutException:
            raise PostgresTimeoutError(
                "persistence service request timed out",
                operation_may_have_committed=mutation,
            ) from None
        except httpx.ConnectError:
            raise PostgresTransportError(
                "persistence service connection failed",
                operation_may_have_committed=False,
            ) from None
        except httpx.HTTPError:
            raise PostgresTransportError(
                "persistence service transport failed",
                operation_may_have_committed=mutation,
            ) from None

        if not 200 <= status < 300:
            self._raise_for_status(status, _try_parse_object(body_bytes), mutation=mutation)
        return _parse_object(body_bytes, operation_may_have_committed=mutation)

    async def _read_bounded(self, response: httpx.Response, *, mutation: bool) -> bytes:
        content_encoding = response.headers.get("content-encoding", "").strip().lower()
        if content_encoding not in ("", "identity"):
            # Reject before decoding: HTTPX would otherwise decompress the whole
            # stream in memory and only then let the byte bound apply.
            raise PostgresProtocolError(
                "persistence service returned a compressed response",
                operation_may_have_committed=mutation,
            )
        content_length = response.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > self._max_response_bytes:
                    raise PostgresProtocolError(
                        "persistence service response exceeds the configured limit",
                        operation_may_have_committed=mutation,
                    )
            except ValueError:
                raise PostgresProtocolError(
                    "persistence service returned a malformed content length",
                    operation_may_have_committed=mutation,
                ) from None
        chunks: list[bytes] = []
        size = 0
        if response.is_stream_consumed:
            # A pre-buffered transport (the trusted fixture seam) already holds
            # the body; the same raw bound still applies to those bytes.
            buffered = response.content
            if len(buffered) > self._max_response_bytes:
                raise PostgresProtocolError(
                    "persistence service response exceeds the configured limit",
                    operation_may_have_committed=mutation,
                )
            return buffered
        # ``aiter_raw`` yields the bytes as received; ``aiter_bytes`` would apply
        # content decoding first and defeat the raw byte bound.
        async for chunk in response.aiter_raw():
            size += len(chunk)
            if size > self._max_response_bytes:
                raise PostgresProtocolError(
                    "persistence service response exceeds the configured limit",
                    operation_may_have_committed=mutation,
                )
            chunks.append(chunk)
        return b"".join(chunks)

    def _raise_for_status(
        self,
        status: int,
        payload: Mapping[str, JsonValue] | None,
        *,
        mutation: bool,
    ) -> None:
        service_code = _service_error_code(payload)
        if 300 <= status < 400:
            raise PostgresProtocolError(
                "persistence service returned an unexpected redirect",
                http_status=status,
                service_error_code=service_code,
            )
        if status == 404:
            raise PostgresNotFoundError(
                "persistence record was not found",
                http_status=status,
                service_error_code=service_code,
            )
        if status == 409:
            raise PostgresConflictError(
                "persistence write conflicted with committed state",
                http_status=status,
                service_error_code=service_code,
            )
        if status in (401, 403):
            raise PostgresAuthorizationError(
                "persistence service rejected the workload identity or scope",
                http_status=status,
                service_error_code=service_code,
            )
        if status in (408, 504):
            # The listener can abandon a response while the store call keeps
            # running, so a mutation may still commit after this status.
            raise PostgresTimeoutError(
                "persistence service reported a deadline",
                operation_may_have_committed=mutation,
                http_status=status,
                service_error_code=service_code,
            )
        if status in (400, 405, 413, 422):
            raise PostgresRequestError(
                "persistence service rejected the request",
                http_status=status,
                service_error_code=service_code,
            )
        if status == 503:
            raise PostgresUnavailableError(
                "persistence service is unavailable",
                http_status=status,
                service_error_code=service_code,
            )
        if 500 <= status < 600:
            raise PostgresServerError(
                "persistence service reported an internal failure",
                http_status=status,
                service_error_code=service_code,
            )
        raise PostgresProtocolError(
            "persistence service returned an unexpected status",
            http_status=status,
            service_error_code=service_code,
        )


__all__ = [
    "AdmissionEventReference",
    "API_VERSION",
    "DEFAULT_PAGE_LIMIT",
    "DEFAULT_TIMEOUT_SECONDS",
    "EventReference",
    "MAX_BEARER_TOKEN_LENGTH",
    "MAX_PAGE_LIMIT",
    "MAX_REQUEST_BYTES",
    "MAX_RESPONSE_BYTES",
    "MAX_TIMEOUT_SECONDS",
    "PostgresAuthorizationError",
    "PostgresClientError",
    "PostgresConflictError",
    "PostgresNotFoundError",
    "PostgresProtocolError",
    "PostgresRequestError",
    "PostgresServerError",
    "PostgresServiceClient",
    "PostgresTimeoutError",
    "PostgresTransportError",
    "PostgresUnavailableError",
    "ServiceCapabilities",
    "ServiceCheckpoint",
    "ServiceEvent",
    "ServiceHealth",
    "ServiceMessage",
    "ServiceRun",
    "ServiceSession",
    "ServiceTransitionResult",
    "TokenSupplier",
    "TransitionCheckpointReference",
    "WIRE_SCHEMA_VERSION",
]
