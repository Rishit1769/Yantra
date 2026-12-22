"""W3C-compatible trace correlation with redacted, bounded span export.

Spans are propagated through ``contextvars`` and exported to an injected
``SpanExporter``; the default exporter is a no-op. Span attributes pass through
an allowlist and the same redaction rules as structured logging, so message
bodies, tool arguments, recipients, tokens and hidden reasoning are never
exported. An OpenTelemetry adapter is documented as Planned only through the
``OpenTelemetryBridge`` protocol; no OpenTelemetry package is imported here.
"""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, cast

from yantra.observability.logging import _redact_value  # pyright: ignore[reportPrivateUsage]

_TRACE_ID = re.compile(r"^[0-9a-f]{32}$")
_SPAN_ID = re.compile(r"^[0-9a-f]{16}$")
_EMAIL_TEXT = re.compile(r"(?i)\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_URL_TEXT = re.compile(r"(?i)\b(?:https?|wss?)://[^\s]+")
_FORBIDDEN_ATTRIBUTE = re.compile(
    r"(?i)(message|body|content|prompt|completion|argument|recipient|reasoning"
    r"|password|secret|token|api[_-]?key|authorization|credential|email|address)"
)

ALLOWED_SPAN_ATTRIBUTES: frozenset[str] = frozenset(
    {
        "run_id",
        "task_id",
        "invocation_id",
        "provider_id",
        "model_id",
        "provider_category",
        "tool_name",
        "tool_outcome",
        "error_category",
        "terminal_class",
        "workload",
        "connector_id",
        "status",
        "outcome",
        "queue",
        "worker_id",
        "attempt",
        "retry_count",
        "operation",
        "stage",
    }
)

_MAX_ATTRIBUTES = 32
_MAX_ATTRIBUTE_LENGTH = 256


@dataclass(frozen=True)
class TraceContext:
    """W3C-compatible trace context identifiers."""

    trace_id: str
    span_id: str
    parent_span_id: str | None = None

    def __post_init__(self) -> None:
        if not _TRACE_ID.fullmatch(self.trace_id) or self.trace_id == "0" * 32:
            raise ValueError("trace_id must be 32 lowercase hex characters and not all zero")
        if not _SPAN_ID.fullmatch(self.span_id) or self.span_id == "0" * 16:
            raise ValueError("span_id must be 16 lowercase hex characters and not all zero")
        if self.parent_span_id is not None:
            if not _SPAN_ID.fullmatch(self.parent_span_id) or self.parent_span_id == "0" * 16:
                raise ValueError(
                    "parent_span_id must be 16 lowercase hex characters and not all zero"
                )
            if self.parent_span_id == self.span_id:
                raise ValueError("parent_span_id must differ from span_id")

    @classmethod
    def new_root(cls) -> TraceContext:
        return cls(trace_id=secrets.token_hex(16), span_id=secrets.token_hex(8))

    def child(self) -> TraceContext:
        return TraceContext(
            trace_id=self.trace_id,
            span_id=secrets.token_hex(8),
            parent_span_id=self.span_id,
        )


@dataclass(frozen=True)
class SpanRecord:
    name: str
    trace_id: str
    span_id: str
    parent_span_id: str | None
    started_at: datetime
    duration_seconds: float
    status: str
    attributes: Mapping[str, str] = field(default_factory=dict[str, str])


class SpanExporter(Protocol):
    """Sink for sanitized, bounded span records."""

    def export(self, spans: Sequence[SpanRecord]) -> None: ...


class NoopExporter:
    """Default exporter: discards spans unless an exporter is explicitly injected."""

    def export(self, spans: Sequence[SpanRecord]) -> None:
        del spans


class OpenTelemetryBridge(Protocol):
    """Planned adapter protocol for forwarding sanitized spans to OpenTelemetry.

    No OpenTelemetry dependency is imported or configured; implementations are
    expected to wrap the external exporter while receiving only already-redacted
    ``SpanRecord`` values.
    """

    def record_span(self, span: SpanRecord) -> None: ...


_DEFAULT_EXPORTER: SpanExporter = NoopExporter()
_current_trace: ContextVar[TraceContext | None] = ContextVar("yantra_current_trace", default=None)
_correlation: ContextVar[Mapping[str, str] | None] = ContextVar(
    "yantra_correlation_ids", default=None
)


def current_trace() -> TraceContext | None:
    return _current_trace.get()


@contextmanager
def bind_correlation(
    *,
    run_id: str | None = None,
    task_id: str | None = None,
    invocation_id: str | None = None,
) -> Generator[None, None, None]:
    """Bind run/task/invocation ids for ``correlation_fields`` in this context."""
    bounds = dict(_correlation.get() or {})
    for key, value in (
        ("run_id", run_id),
        ("task_id", task_id),
        ("invocation_id", invocation_id),
    ):
        if value is not None:
            bounds[key] = value
    token: Token[Mapping[str, str] | None] = _correlation.set(bounds)
    try:
        yield
    finally:
        _correlation.reset(token)


def correlation_fields() -> dict[str, str]:
    """Return correlation ids suitable for StructuredLogger context fields."""
    fields = dict(_correlation.get() or {})
    trace = _current_trace.get()
    if trace is not None:
        fields["trace_id"] = trace.trace_id
        fields["span_id"] = trace.span_id
        if trace.parent_span_id is not None:
            fields["parent_span_id"] = trace.parent_span_id
    return fields


def _sanitize_attributes(attributes: Mapping[str, Any] | None) -> dict[str, str]:
    sanitized: dict[str, str] = {}
    if not attributes:
        return sanitized
    for key, value in attributes.items():
        if len(sanitized) >= _MAX_ATTRIBUTES:
            break
        key_text = str(key)
        if key_text not in ALLOWED_SPAN_ATTRIBUTES:
            continue
        if _FORBIDDEN_ATTRIBUTE.search(key_text):
            continue
        text = cast(str, _redact_value(str(value)))
        text = _EMAIL_TEXT.sub("[REDACTED]", text)
        text = _URL_TEXT.sub("[REDACTED]", text)
        if len(text) > _MAX_ATTRIBUTE_LENGTH:
            text = text[: _MAX_ATTRIBUTE_LENGTH - 3] + "..."
        sanitized[key_text] = text
    return sanitized


@contextmanager
def start_span(
    name: str,
    attributes: Mapping[str, Any] | None = None,
    *,
    exporter: SpanExporter | None = None,
    parent: TraceContext | None = None,
) -> Generator[TraceContext, None, None]:
    """Start a span, propagate its context, and export a sanitized SpanRecord."""
    if not name or not name.strip():
        raise ValueError("span name must be non-empty")
    base = parent if parent is not None else _current_trace.get()
    context = base.child() if base is not None else TraceContext.new_root()
    started_at = datetime.now(UTC)
    started = time.perf_counter()
    token: Token[TraceContext | None] = _current_trace.set(context)
    status = "ok"
    try:
        yield context
    except BaseException:
        status = "error"
        raise
    finally:
        duration = max(0.0, time.perf_counter() - started)
        record = SpanRecord(
            name=name,
            trace_id=context.trace_id,
            span_id=context.span_id,
            parent_span_id=context.parent_span_id,
            started_at=started_at,
            duration_seconds=duration,
            status=status,
            attributes=_sanitize_attributes(attributes),
        )
        _current_trace.reset(token)
        target = exporter if exporter is not None else _DEFAULT_EXPORTER
        target.export([record])
