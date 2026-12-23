"""Operator-governed external tool catalog with pinned definitions and lifecycle."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    create_model,
    field_validator,
)

from yantra.core.serialization import canonical_json_digest
from yantra.integrations.mcp.adapter import (
    MAX_DISCOVERY_PAGE,
    AdapterState,
    AdapterStatus,
    AuthorizedExternalCall,
    ExternalToolAdapter,
    ExternalToolDescriptor,
    ExternalToolResult,
    ExternalToolStatus,
)
from yantra.integrations.mcp.errors import (
    DuplicateExternalToolError,
    ExternalInvocationFailedError,
    ExternalProtocolError,
    ExternalServiceUnavailableError,
    ExternalTransportError,
    InvalidToolDescriptorError,
    ProhibitedExternalOperationError,
    ToolChangePendingReviewError,
    UnknownExternalToolError,
)
from yantra.tools.base import ExecutionMode, SideEffect, ToolDefinition
from yantra.tools.draft_policy import PROHIBITED_MAIL_OPERATIONS, MailOperationKind
from yantra.tools.policy import PermissionScope, ToolRiskLevel

__all__ = [
    "DEFAULT_MAX_PAGES",
    "DEFAULT_MAX_RECONNECT_ATTEMPTS",
    "DEFAULT_PAGE_LIMIT",
    "DEFAULT_TOOL_TIMEOUT_SECONDS",
    "MAX_RECONNECT_BACKOFF_SECONDS",
    "ExternalToolCatalog",
    "ToolReviewState",
    "ToolSemantics",
    "TrustedServerConfig",
]

DEFAULT_MAX_PAGES = 10
DEFAULT_PAGE_LIMIT = MAX_DISCOVERY_PAGE
DEFAULT_MAX_RECONNECT_ATTEMPTS = 5
MAX_RECONNECT_BACKOFF_SECONDS = 30.0
DEFAULT_RECONNECT_BASE_SECONDS = 0.5
DEFAULT_TOOL_TIMEOUT_SECONDS = 30.0

_SLUG_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
_TOOL_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$")
_DESCRIPTOR_SCHEMA_VERSION = "mcp.tool_descriptor/1"

_RISK_BY_SIDE_EFFECT: dict[SideEffect, ToolRiskLevel] = {
    SideEffect.READ_ONLY: ToolRiskLevel.LOW,
    SideEffect.REVERSIBLE: ToolRiskLevel.MEDIUM,
    SideEffect.IRREVERSIBLE: ToolRiskLevel.HIGH,
    SideEffect.UNKNOWN: ToolRiskLevel.CRITICAL,
}


class ToolReviewState(StrEnum):
    """Lifecycle state of one namespaced external tool definition."""

    APPROVED = "approved"
    CHANGED_PENDING_REVIEW = "changed_pending_review"
    WITHDRAWN = "withdrawn"


class ToolSemantics(BaseModel):
    """Operator-declared semantics; the only source of a tool's classification."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    side_effect: SideEffect
    required_scopes: frozenset[PermissionScope] = frozenset()
    mail_operation: MailOperationKind | None = None


class TrustedServerConfig(BaseModel):
    """Operator configuration for one explicitly trusted external tool server."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    server_id: str = Field(pattern=_SLUG_PATTERN)
    namespace: str = Field(pattern=_SLUG_PATTERN)
    allowed_tools: Mapping[str, ToolSemantics] = Field(default_factory=dict)

    @field_validator("allowed_tools")
    @classmethod
    def tool_names_are_bounded(
        cls, value: Mapping[str, ToolSemantics]
    ) -> Mapping[str, ToolSemantics]:
        for name in value:
            if not _TOOL_NAME_RE.fullmatch(name):
                raise ValueError("configured tool name is not a valid bounded tool name")
        return dict(value)


@dataclass(slots=True)
class _CatalogEntry:
    """Internal per-tool record holding the active pinned definition and any proposal."""

    name: str
    semantics: ToolSemantics
    descriptor: ExternalToolDescriptor
    digest: str
    state: ToolReviewState
    present: bool
    pending_descriptor: ExternalToolDescriptor | None = None
    pending_digest: str | None = None


def _descriptor_digest(descriptor: ExternalToolDescriptor) -> str:
    document: dict[str, JsonValue] = {
        "name": descriptor.name,
        "description": descriptor.description,
        "input_schema": descriptor.input_schema,
    }
    return canonical_json_digest(document, schema_version=_DESCRIPTOR_SCHEMA_VERSION)


def _require_aware(value: datetime, field: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware")
    return value


def _input_model_for(descriptor: ExternalToolDescriptor) -> type[BaseModel]:
    """Build a bounded local input model from the untrusted JSON schema."""
    schema = descriptor.input_schema
    raw_properties = schema.get("properties")
    properties: dict[str, JsonValue] = raw_properties if isinstance(raw_properties, dict) else {}
    raw_required = schema.get("required")
    required: set[str] = (
        {item for item in raw_required if isinstance(item, str)}
        if isinstance(raw_required, list)
        else set()
    )
    fields: dict[str, Any] = {}
    for key in sorted(properties):
        if not key.isidentifier():
            # Non-identifier JSON property names cannot become model fields;
            # they remain unmapped and extra arguments are refused.
            continue
        if key in required:
            fields[key] = (Any, ...)
        else:
            fields[key] = (Any, None)
    model: type[BaseModel] = create_model(
        "McpExternalToolInput",
        __config__=ConfigDict(extra="forbid"),
        **fields,
    )
    return model


class ExternalToolCatalog:
    """Bounded, operator-configured catalog over a transport-agnostic adapter.

    The catalog paginates discovery with strict bounds, namespaces tool names,
    pins the first approved descriptor digest per tool, holds schema changes as
    ``CHANGED_PENDING_REVIEW`` until explicit review, and normalizes invocation
    outcomes without ever replaying a non-read-only call.
    """

    def __init__(
        self,
        server: TrustedServerConfig,
        adapter: ExternalToolAdapter,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_reconnect_attempts: int = DEFAULT_MAX_RECONNECT_ATTEMPTS,
        reconnect_base_seconds: float = DEFAULT_RECONNECT_BASE_SECONDS,
        reconnect_cap_seconds: float = MAX_RECONNECT_BACKOFF_SECONDS,
    ) -> None:
        if not 1 <= max_reconnect_attempts <= DEFAULT_MAX_RECONNECT_ATTEMPTS:
            raise ValueError("max_reconnect_attempts must be between 1 and 5")
        if reconnect_base_seconds <= 0 or reconnect_cap_seconds <= 0:
            raise ValueError("reconnect backoff bounds must be positive")
        self.server = server
        self.adapter = adapter
        self._sleep = sleep
        self._max_reconnect_attempts = max_reconnect_attempts
        self._reconnect_base_seconds = reconnect_base_seconds
        self._reconnect_cap_seconds = min(reconnect_cap_seconds, MAX_RECONNECT_BACKOFF_SECONDS)
        self._status = AdapterStatus(state=AdapterState.AVAILABLE)
        self._entries: dict[str, _CatalogEntry] = {}
        self._pinned: dict[str, dict[str, ExternalToolDescriptor]] = {}

    # -- observability ---------------------------------------------------

    @property
    def status(self) -> AdapterStatus:
        """Current bounded availability of the configured external service."""
        return self._status

    def review_state(self, name: str) -> ToolReviewState:
        """Return the lifecycle state of a namespaced tool."""
        entry = self._entries.get(name)
        if entry is None:
            raise UnknownExternalToolError("external tool is not present in the catalog")
        if not entry.present and entry.state is ToolReviewState.APPROVED:
            return ToolReviewState.WITHDRAWN
        if not entry.present and entry.state is ToolReviewState.CHANGED_PENDING_REVIEW:
            return ToolReviewState.WITHDRAWN
        return entry.state

    def pending_review(self) -> frozenset[str]:
        """Names of pinned tools whose discovered definition changed."""
        return frozenset(
            name
            for name, entry in self._entries.items()
            if entry.present and entry.state is ToolReviewState.CHANGED_PENDING_REVIEW
        )

    def namespaced_name(self, tool_name: str) -> str:
        """Return the validated namespaced name for one server tool."""
        combined = f"{self.server.namespace}.{tool_name}"
        if not _TOOL_NAME_RE.fullmatch(combined):
            raise InvalidToolDescriptorError(
                "namespaced external tool name exceeds the bounded tool name format"
            )
        return combined

    # -- discovery and lifecycle ----------------------------------------

    async def refresh(
        self, *, max_pages: int = DEFAULT_MAX_PAGES, page_limit: int = DEFAULT_PAGE_LIMIT
    ) -> None:
        """Re-validate server health and bounded-rediscover tool definitions."""
        if not 1 <= max_pages <= DEFAULT_MAX_PAGES:
            raise ValueError("max_pages must be between 1 and 10")
        if not 1 <= page_limit <= DEFAULT_PAGE_LIMIT:
            raise ValueError("page_limit must be between 1 and 100")
        for semantics in self.server.allowed_tools.values():
            if (
                semantics.mail_operation is not None
                and semantics.mail_operation in PROHIBITED_MAIL_OPERATIONS
            ):
                raise ProhibitedExternalOperationError(
                    "configured external tool declares a prohibited operation class"
                )

        health = await self.adapter.health()
        self._status = health
        if health.state is not AdapterState.AVAILABLE:
            raise ExternalServiceUnavailableError("external tool service is unavailable")

        discovered: dict[str, ExternalToolDescriptor] = {}
        seen_raw_names: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None
        completed = False
        for _ in range(max_pages):
            page = await self.adapter.discover(page_limit, cursor)
            if page.next_cursor is not None:
                if page.next_cursor in seen_cursors:
                    raise ExternalProtocolError("external discovery repeated a page cursor")
            for descriptor in page.tools:
                if descriptor.name in seen_raw_names:
                    raise DuplicateExternalToolError("external service advertised duplicate tools")
                seen_raw_names.add(descriptor.name)
                if descriptor.name not in self.server.allowed_tools:
                    continue
                namespaced = self.namespaced_name(descriptor.name)
                discovered[namespaced] = descriptor
            if page.next_cursor is None:
                completed = True
                break
            seen_cursors.add(page.next_cursor)
            cursor = page.next_cursor
        if not completed:
            raise ExternalProtocolError("external discovery exceeded the bounded page limit")

        for namespaced, descriptor in discovered.items():
            raw_name = descriptor.name
            semantics = self.server.allowed_tools[raw_name]
            digest = _descriptor_digest(descriptor)
            entry = self._entries.get(namespaced)
            if entry is None:
                self._entries[namespaced] = _CatalogEntry(
                    name=namespaced,
                    semantics=semantics,
                    descriptor=descriptor,
                    digest=digest,
                    state=ToolReviewState.APPROVED,
                    present=True,
                )
                self._pinned.setdefault(namespaced, {})[digest] = descriptor
                continue
            entry.semantics = semantics
            entry.present = True
            if digest == entry.digest:
                entry.state = ToolReviewState.APPROVED
                entry.pending_descriptor = None
                entry.pending_digest = None
                continue
            entry.pending_descriptor = descriptor
            entry.pending_digest = digest
            entry.state = ToolReviewState.CHANGED_PENDING_REVIEW

        for namespaced, entry in self._entries.items():
            if namespaced not in discovered:
                entry.present = False

        self._status = AdapterStatus(state=AdapterState.AVAILABLE)

    def resolve(self, name: str) -> ExternalToolDescriptor:
        """Resolve the approved descriptor for a new run; refuse pending changes."""
        entry = self._entries.get(name)
        if entry is None or not entry.present:
            raise UnknownExternalToolError("external tool is not currently offered")
        if entry.state is ToolReviewState.CHANGED_PENDING_REVIEW:
            raise ToolChangePendingReviewError(
                "external tool definition changed and awaits explicit review"
            )
        if entry.state is not ToolReviewState.APPROVED:
            raise UnknownExternalToolError("external tool is not approved")
        return entry.descriptor

    def pinned(self, name: str, digest: str) -> ExternalToolDescriptor | None:
        """Return the exact pinned descriptor for a digest, including superseded ones."""
        return self._pinned.get(name, {}).get(digest)

    def pinned_digest(self, name: str) -> str:
        """Return the currently approved pinned digest for a tool."""
        entry = self._entries.get(name)
        if entry is None:
            raise UnknownExternalToolError("external tool is not present in the catalog")
        return entry.digest

    def approve_change(self, name: str) -> ExternalToolDescriptor:
        """Accept a changed descriptor, pin its digest and re-enable resolution."""
        entry = self._entries.get(name)
        if (
            entry is None
            or not entry.present
            or entry.state is not ToolReviewState.CHANGED_PENDING_REVIEW
            or entry.pending_descriptor is None
            or entry.pending_digest is None
        ):
            raise UnknownExternalToolError("external tool has no pending change to review")
        entry.descriptor = entry.pending_descriptor
        entry.digest = entry.pending_digest
        entry.pending_descriptor = None
        entry.pending_digest = None
        entry.state = ToolReviewState.APPROVED
        self._pinned.setdefault(name, {})[entry.digest] = entry.descriptor
        return entry.descriptor

    # -- availability and reconnect -------------------------------------

    def _mark_unavailable(self, reason: str) -> None:
        self._status = AdapterStatus(state=AdapterState.UNAVAILABLE, reason=reason)

    async def reconnect(self) -> bool:
        """Reconnect with bounded exponential backoff and rediscover tools.

        Returns True once health and bounded rediscovery both succeed.
        """
        for attempt in range(self._max_reconnect_attempts):
            self._status = AdapterStatus(state=AdapterState.RECONNECTING, reason="reconnect")
            try:
                health = await self.adapter.health()
            except Exception:
                health = AdapterStatus(state=AdapterState.UNAVAILABLE, reason="health_failed")
            if health.state is AdapterState.AVAILABLE:
                try:
                    await self.refresh()
                except ExternalServiceUnavailableError:
                    pass
                except ExternalTransportError:
                    self._mark_unavailable("transport_error")
                else:
                    return True
            else:
                self._status = AdapterStatus(state=AdapterState.UNAVAILABLE, reason="unavailable")
            if attempt < self._max_reconnect_attempts - 1:
                delay = min(
                    self._reconnect_cap_seconds,
                    self._reconnect_base_seconds * (2**attempt),
                )
                await self._sleep(delay)
        self._mark_unavailable("reconnect_exhausted")
        return False

    # -- registry presentation ------------------------------------------

    def to_tool_definitions(
        self,
        registry_owner: UUID,
        *,
        tenant_id: UUID | None = None,
        timeout_seconds: float = DEFAULT_TOOL_TIMEOUT_SECONDS,
    ) -> tuple[ToolDefinition, ...]:
        """Build approved registry definitions; mail-classified tools are excluded."""
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        effective_tenant = tenant_id if tenant_id is not None else registry_owner
        definitions: list[ToolDefinition] = []
        for name in sorted(self._entries):
            entry = self._entries[name]
            if not entry.present or entry.state is not ToolReviewState.APPROVED:
                continue
            if entry.semantics.mail_operation is not None:
                continue
            definitions.append(
                self._build_definition(
                    entry,
                    registry_owner=registry_owner,
                    tenant_id=effective_tenant,
                    timeout_seconds=timeout_seconds,
                )
            )
        return tuple(definitions)

    def _build_definition(
        self,
        entry: _CatalogEntry,
        *,
        registry_owner: UUID,
        tenant_id: UUID,
        timeout_seconds: float,
    ) -> ToolDefinition:
        catalog = self
        captured_name = entry.name
        captured_digest = entry.digest
        captured_owner = registry_owner
        captured_tenant = tenant_id

        async def _execute(arguments: Any) -> Any:
            if isinstance(arguments, BaseModel):
                payload: dict[str, JsonValue] = arguments.model_dump(mode="json")
            elif isinstance(arguments, Mapping):
                raw = cast(Mapping[object, object], arguments)
                payload = {str(key): cast(JsonValue, value) for key, value in raw.items()}
            else:
                raise InvalidToolDescriptorError("external tool arguments are not an object")
            deadline = datetime.now(UTC) + timedelta(seconds=timeout_seconds)
            result = await catalog.invoke(
                captured_name,
                payload,
                execution_id=f"exec-{uuid4().hex}",
                pinned_digest=captured_digest,
                owner_id=captured_owner,
                tenant_id=captured_tenant,
                deadline=deadline,
            )
            if result.status is not ExternalToolStatus.SUCCEEDED:
                raise ExternalInvocationFailedError(
                    result.status.value,
                    result.error_class,
                    content=result.content,
                )
            return result.content

        return ToolDefinition(
            name=entry.name,
            version=1,
            description=entry.descriptor.description,
            input_model=_input_model_for(entry.descriptor),
            executor=_execute,
            execution_mode=ExecutionMode.ASYNC,
            permission_scopes=entry.semantics.required_scopes,
            owner_id=registry_owner,
            risk_level=_RISK_BY_SIDE_EFFECT[entry.semantics.side_effect],
            side_effect=entry.semantics.side_effect,
            timeout_seconds=timeout_seconds,
        )

    # -- invocation and normalization -----------------------------------

    async def invoke(
        self,
        tool: str,
        arguments: dict[str, JsonValue],
        *,
        execution_id: str,
        pinned_digest: str,
        owner_id: UUID,
        tenant_id: UUID,
        deadline: datetime,
    ) -> ExternalToolResult:
        """Authorize and invoke one pinned external tool, normalizing outcomes.

        A transport failure after send is never retried for a non-read-only
        tool: it is reported as ``ambiguous``. Read-only tools may retry once.
        """
        _require_aware(deadline, "deadline")
        if self._status.state is not AdapterState.AVAILABLE:
            raise ExternalServiceUnavailableError("external tool service is unavailable")
        descriptor = self.pinned(tool, pinned_digest)
        entry = self._entries.get(tool)
        if descriptor is None or entry is None:
            raise UnknownExternalToolError("pinned external tool definition is unavailable")

        call = AuthorizedExternalCall(
            execution_id=execution_id,
            tool=tool,
            pinned_digest=pinned_digest,
            arguments=arguments,
            owner_id=owner_id,
            tenant_id=tenant_id,
        )
        read_only = entry.semantics.side_effect is SideEffect.READ_ONLY
        attempts = 2 if read_only else 1
        for attempt in range(attempts):
            remaining = (deadline - datetime.now(UTC)).total_seconds()
            if remaining <= 0:
                return ExternalToolResult(
                    status=ExternalToolStatus.TIMED_OUT, error_class="deadline"
                )
            try:
                result = await asyncio.wait_for(
                    self.adapter.invoke(call, deadline), timeout=remaining
                )
            except TimeoutError:
                await self._safe_cancel(execution_id)
                return ExternalToolResult(
                    status=ExternalToolStatus.TIMED_OUT, error_class="timeout"
                )
            except asyncio.CancelledError:
                await self._safe_cancel(execution_id)
                current = asyncio.current_task()
                if current is not None and current.cancelling() > 0:
                    # The caller was cancelled: request remote cancellation,
                    # then honour cooperative cancellation instead of
                    # swallowing it.
                    raise
                return ExternalToolResult(
                    status=ExternalToolStatus.CANCELLED, error_class="cancelled"
                )
            except ExternalTransportError:
                self._mark_unavailable("transport_error")
                if read_only and attempt + 1 < attempts:
                    continue
                if read_only:
                    return ExternalToolResult(
                        status=ExternalToolStatus.FAILED, error_class="transport_error"
                    )
                return ExternalToolResult(
                    status=ExternalToolStatus.AMBIGUOUS, error_class="transport_error"
                )
            except Exception:
                self._mark_unavailable("adapter_error")
                if read_only and attempt + 1 < attempts:
                    continue
                if read_only:
                    return ExternalToolResult(
                        status=ExternalToolStatus.FAILED, error_class="adapter_error"
                    )
                return ExternalToolResult(
                    status=ExternalToolStatus.AMBIGUOUS, error_class="adapter_error"
                )
            return result
        return ExternalToolResult(status=ExternalToolStatus.FAILED, error_class="exhausted")

    async def _safe_cancel(self, execution_id: str) -> None:
        try:
            await self.adapter.cancel(execution_id)
        except Exception:
            return
