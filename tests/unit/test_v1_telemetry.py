import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from yantra.observability.health import (
    ComponentHealth,
    HealthMonitor,
    HealthReport,
    HealthStatus,
    build_health_report,
)
from yantra.observability.logging import get_logger
from yantra.observability.metrics import ALLOWED_LABEL_KEYS, MetricsRegistry
from yantra.observability.tracing import (
    NoopExporter,
    SpanRecord,
    TraceContext,
    bind_correlation,
    correlation_fields,
    current_trace,
    start_span,
)


class _CollectingExporter:
    def __init__(self) -> None:
        self.spans: list[SpanRecord] = []

    def export(self, spans: list[SpanRecord]) -> None:
        self.spans.extend(spans)


def test_disabled_registry_records_nothing() -> None:
    registry = MetricsRegistry()
    assert registry.enabled is False
    registry.run_terminal_total.inc(1, terminal_class="success", workload="chat")
    registry.queue_ready.set(5)
    registry.model_request_seconds.observe(0.2, provider_category="primary")
    assert registry.render_prometheus() == ""
    assert registry.cardinality("run_terminal_total") == 0
    assert registry.cardinality("queue_ready") == 0


def test_enabled_counter_and_prometheus_text_exposition() -> None:
    registry = MetricsRegistry(enabled=True)
    registry.run_terminal_total.inc(2, terminal_class="success", workload="chat")
    registry.tool_outcomes_total.inc(1, outcome="allowed")
    text = registry.render_prometheus()
    assert "# HELP run_terminal_total Runs by terminal class and workload." in text
    assert "# TYPE run_terminal_total counter" in text
    assert 'run_terminal_total{terminal_class="success",workload="chat"} 2.0' in text
    assert 'tool_outcomes_total{outcome="allowed"} 1.0' in text
    assert "# TYPE queue_ready gauge" in text


def test_histogram_and_gauge_rendering() -> None:
    registry = MetricsRegistry(enabled=True)
    registry.model_request_seconds.observe(0.02, provider_category="primary")
    registry.model_request_seconds.observe(2.0, provider_category="primary")
    registry.queue_running.set(3)
    text = registry.render_prometheus()
    assert "# TYPE model_request_seconds histogram" in text
    assert 'model_request_seconds_bucket{provider_category="primary",le="0.01"} 0' in text
    assert 'model_request_seconds_bucket{provider_category="primary",le="0.025"} 1' in text
    assert 'model_request_seconds_bucket{provider_category="primary",le="+Inf"} 2' in text
    assert 'model_request_seconds_sum{provider_category="primary"} 2.02' in text
    assert 'model_request_seconds_count{provider_category="primary"} 2' in text
    assert "queue_running 3.0" in text


def test_label_not_in_allowlist_rejected() -> None:
    registry = MetricsRegistry(enabled=True)
    with pytest.raises(ValueError):
        registry.register_counter("bad_metric", "help", labels=("user_id",))
    with pytest.raises(ValueError):
        registry.register_counter("bad_metric2", "help", labels=("run_token_thing",))
    with pytest.raises(ValueError):
        registry.tool_outcomes_total.inc(1, outcome="ok", extra="x")
    with pytest.raises(ValueError):
        registry.tool_outcomes_total.inc(1)
    assert "tool_outcome" in ALLOWED_LABEL_KEYS


@pytest.mark.parametrize(
    "value",
    [
        "user@example.com",
        "123e4567-e89b-12d3-a456-426614174000",
        "https://example.com/path",
        "sk-abc123456789",
        "token-secretvalue",
        "0123456789abcdef0123456789abcdef",
        "Bearer abcdef",
        "Uppercase",
        "",
    ],
)
def test_identifier_and_token_label_values_rejected(value: str) -> None:
    registry = MetricsRegistry(enabled=True)
    with pytest.raises(ValueError):
        registry.tool_outcomes_total.inc(1, outcome=value)


def test_cardinality_budget_buckets_to_other() -> None:
    registry = MetricsRegistry(enabled=True)
    metric = registry.register_counter(
        "bounded_total", "Bounded cardinality test", labels=("outcome",), cardinality_budget=3
    )
    for value in ("one", "two", "three", "four", "five"):
        metric.inc(1, outcome=value)
    assert registry.cardinality("bounded_total") <= 3
    text = registry.render_prometheus()
    assert 'bounded_total{outcome="one"} 1.0' in text
    assert 'bounded_total{outcome="two"} 1.0' in text
    assert 'bounded_total{outcome="other"} 3.0' in text


def test_builtin_metric_definitions_present() -> None:
    registry = MetricsRegistry(enabled=True)
    names = {
        "run_terminal_total",
        "model_request_seconds",
        "model_errors_total",
        "token_usage_total",
        "cost_estimate_unknown_total",
        "tool_outcomes_total",
        "approval_wait_seconds",
        "queue_ready",
        "queue_running",
        "lease_expiry_total",
        "connector_events_total",
        "persistence_cas_conflicts_total",
        "checkpoint_total",
    }
    text = registry.render_prometheus()
    for name in names:
        assert f"# TYPE {name} " in text


def test_trace_ids_are_w3c_format_and_parent_propagates_via_contextvars() -> None:
    exporter = _CollectingExporter()
    assert current_trace() is None
    with start_span("outer", exporter=exporter) as outer:
        assert re.fullmatch(r"[0-9a-f]{32}", outer.trace_id)
        assert re.fullmatch(r"[0-9a-f]{16}", outer.span_id)
        assert outer.parent_span_id is None
        assert current_trace() == outer
        with start_span("inner", exporter=exporter) as inner:
            assert inner.trace_id == outer.trace_id
            assert inner.parent_span_id == outer.span_id
            assert inner.span_id != outer.span_id
            assert current_trace() == inner
        assert current_trace() == outer
    assert current_trace() is None

    assert [span.name for span in exporter.spans] == ["inner", "outer"]
    inner_span, outer_span = exporter.spans
    assert inner_span.parent_span_id == outer_span.span_id
    assert inner_span.trace_id == outer_span.trace_id
    assert inner_span.status == "ok"
    assert re.fullmatch(r"[0-9a-f]{32}", outer_span.trace_id)
    assert re.fullmatch(r"[0-9a-f]{16}", outer_span.span_id)


def test_trace_context_validation_and_child_and_error_status() -> None:
    with pytest.raises(ValueError):
        TraceContext(trace_id="0" * 32, span_id="1" * 16)
    with pytest.raises(ValueError):
        TraceContext(trace_id="A" * 32, span_id="1" * 16)
    with pytest.raises(ValueError):
        TraceContext(trace_id="a" * 32, span_id="1" * 16, parent_span_id="1" * 16)

    exporter = _CollectingExporter()
    with pytest.raises(RuntimeError):
        with start_span("failing", exporter=exporter):
            raise RuntimeError("boom")
    assert exporter.spans[0].status == "error"
    assert current_trace() is None


def test_span_attributes_drop_bodies_and_redact_tokens_and_secrets() -> None:
    exporter = _CollectingExporter()
    with start_span(
        "call",
        {
            "provider_id": "primary",
            "run_id": "run-1",
            "tool_name": "password=hunter2",
            "error_category": "Bearer eyJhbGciOiJIUzI1NiJ9.secret",
            "status": "contact user@example.com",
            "message_body": "full email body should never export",
            "tool_arguments": "--token sl-secret",
            "api_key": "sk-should-not-appear",
            "recipient": "victim@example.com",
            "hidden_reasoning": "chain of thought",
            "unlisted": "not allowed",
        },
        exporter=exporter,
    ):
        pass
    attributes = dict(exporter.spans[0].attributes)
    assert attributes["provider_id"] == "primary"
    assert attributes["run_id"] == "run-1"
    assert attributes["tool_name"] == "password=[REDACTED]"
    assert attributes["error_category"] == "Bearer [REDACTED]"
    assert attributes["status"] == "contact [REDACTED]"
    assert set(attributes) == {"provider_id", "run_id", "tool_name", "error_category", "status"}
    encoded = json.dumps(attributes)
    for leaked in (
        "hunter2",
        "eyJhbGciOiJIUzI1NiJ9",
        "user@example.com",
        "full email body",
        "sl-secret",
        "sk-should-not-appear",
        "victim@example.com",
        "chain of thought",
        "not allowed",
    ):
        assert leaked not in encoded


def test_correlation_fields_and_noop_exporter_default() -> None:
    assert NoopExporter().export([]) is None
    with bind_correlation(run_id="run-1", task_id="task-1", invocation_id="inv-1"):
        fields = correlation_fields()
        assert fields == {"run_id": "run-1", "task_id": "task-1", "invocation_id": "inv-1"}
        with start_span("work"):
            fields = correlation_fields()
            assert fields["run_id"] == "run-1"
            assert re.fullmatch(r"[0-9a-f]{32}", fields["trace_id"])
            assert re.fullmatch(r"[0-9a-f]{16}", fields["span_id"])
    assert correlation_fields() == {}


def test_log_span_metric_redaction_boundaries(caplog) -> None:
    logger = get_logger("telemetry-test", level="INFO")
    with caplog.at_level(logging.INFO, logger="yantra.telemetry-test"):
        logger.info(
            "request failed password=log-secret api_key=log-key",
            authorization="Bearer log-bearer",
            token="log-token",
            secret="log-secret-value",
        )
    record = caplog.records[-1]
    rendered = f"{record.getMessage()} {record.__dict__}"
    for leaked in ("log-secret", "log-key", "log-bearer", "log-token", "log-secret-value"):
        if leaked == "log-token":
            # field name "token" holds "[REDACTED]" while the value itself is absent
            assert record.token == "[REDACTED]"
        assert leaked not in rendered

    registry = MetricsRegistry(enabled=True)
    with pytest.raises(ValueError):
        registry.run_terminal_total.inc(1, terminal_class="user@example.com", workload="chat")
    assert registry.cardinality("run_terminal_total") == 0


def test_health_probe_exception_becomes_unavailable_generic_reason() -> None:
    def failing() -> Any:
        raise RuntimeError("password=leak at /Users/someone/private/key")

    report = build_health_report(
        {
            "storage": lambda: (HealthStatus.OK, "ready"),
            "gateway": failing,
        }
    )
    assert report.status is HealthStatus.UNAVAILABLE
    gateway = report.components["gateway"]
    assert gateway.status is HealthStatus.UNAVAILABLE
    assert gateway.reason == "probe failed: RuntimeError"
    encoded = report.to_json()
    assert "leak" not in encoded
    assert "/Users/someone" not in encoded
    assert report.components["storage"].reason == "ready"


def test_health_json_redacts_home_path_and_aggregates_status() -> None:
    home = str(Path.home())
    fixed = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

    def degraded() -> tuple[HealthStatus, str]:
        return HealthStatus.DEGRADED, f"disk low in {home}/data password=abc123"

    def ok() -> HealthStatus:
        return HealthStatus.OK

    report = HealthMonitor(
        {"storage": degraded, "gateway": ok},
        clock=lambda: fixed,
    ).check()
    assert report.status is HealthStatus.DEGRADED
    data = json.loads(report.to_json())
    assert data["status"] == "degraded"
    assert data["components"]["gateway"]["status"] == "ok"
    assert data["components"]["storage"]["checked_at"] == fixed.isoformat()
    reason = data["components"]["storage"]["reason"]
    assert home not in reason
    assert "~" in reason
    assert "abc123" not in reason
    assert home not in report.to_json()


def test_health_report_status_precedence_and_validation() -> None:
    now = datetime.now(UTC)
    components = {
        "a": ComponentHealth(HealthStatus.OK, "ok", now),
        "b": ComponentHealth(HealthStatus.UNAVAILABLE, "down", now),
        "c": ComponentHealth(HealthStatus.DEGRADED, "slow", now),
    }
    report = HealthReport.from_components(components)
    assert report.status is HealthStatus.UNAVAILABLE
    with pytest.raises(ValueError):
        HealthMonitor({"Bad Name": lambda: HealthStatus.OK})
