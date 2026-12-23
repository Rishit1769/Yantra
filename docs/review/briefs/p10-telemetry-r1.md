FORCE-Task: T-F16-telemetry
FORCE-Domain: telemetry

# Goal
In /Users/rishitsingh/Coding /Yantra implement redaction-safe metrics, trace correlation and health reporting with optional exporters disabled by default. Spec dream_build.md §24.1 (lines 4062-4109) and AC §24.4.1 bullet 1 ("Trace/log export passes redaction tests; metrics do not expose tokens, message bodies or personally identifying tags"). Existing: src/yantra/observability/logging.py (StructuredLogger, _redact_value), gateway_events.py. Run `git status --short` / `git log -3 --oneline` first. No new dependencies.

# Decisions already made
- src/yantra/observability/metrics.py: `MetricsRegistry(enabled=False by default)` with Counter/Histogram/Gauge; labels restricted to an allowlist per metric declared at registration (e.g. terminal_class, provider_category, tool_outcome, connector_status); label values must match a bounded enum-like pattern `^[a-z0-9_.-]{1,64}$`; reject values that look like emails, UUIDs, URLs, tokens (regex checks) and enforce a per-metric cardinality budget (default 64 series) — over budget values bucket to "other". Built-in metric definitions for §24.1 table (run_terminal_total{terminal_class,workload}, model_request_seconds{provider_category}, model_errors_total{provider_category,error_category}, token_usage_total{kind,source}, cost_estimate_unknown_total, tool_outcomes_total{outcome}, approval_wait_seconds, queue_ready/running gauges, lease_expiry_total, connector_events_total{status}, persistence_cas_conflicts_total, checkpoint_total). Prometheus text exposition rendering function (stdlib) only when enabled; no HTTP server by default.
- src/yantra/observability/tracing.py: `TraceContext{trace_id (32 hex), span_id (16 hex), parent_span_id?}` W3C-compatible ids via secrets; contextvars propagation `start_span(name, attributes)` context manager recording bounded spans into an injected `SpanExporter` Protocol (default NoopExporter); span attributes pass through the same redaction and an attribute allowlist (no message bodies, tool arguments, recipients, tokens, hidden reasoning); `correlation_fields()` returns run/task/invocation/trace ids for StructuredLogger. An optional OpenTelemetry bridge is only a Protocol adapter documented as Planned (no otel import).
- src/yantra/observability/health.py: `HealthReport{status: ok|degraded|unavailable, components: Mapping[str, ComponentHealth{status, reason (safe text), checked_at}]}` built from injected component probes (storage, gateway, connectors, relay, workers); probe exceptions become `unavailable` with generic reason; never includes secrets/paths with usernames? (redact home directory to ~).
- Redaction tests: a log/span/metric containing an API key pattern, bearer token, email address, message body field, or `password`/`token`/`secret` keys never appears in exported output.

# Scope
May create/edit only: src/yantra/observability/metrics.py, tracing.py, health.py, tests/unit/test_v1_telemetry.py, docs/architecture/observability.md (new or update if exists). Do NOT edit src/yantra/observability/__init__.py or logging.py or streams.py (another worker owns them; I will add exports). Off-limits everything else, dream_build.md. Do not stage or commit.

# Red first
Tests: disabled registry records nothing; label not in allowlist rejected; email/uuid/url/token label values rejected; cardinality budget buckets to other; Prometheus text format correct; span ids W3C format and parent propagation via contextvars; span attributes with body/token dropped/redacted; health probe exception => unavailable generic reason; health JSON contains no home path.

# Checks
uv run pytest -q tests/unit/test_v1_telemetry.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
