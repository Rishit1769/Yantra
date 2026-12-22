# Observability: Metrics, Tracing and Health (YANTRA v1)

Status: Implemented for metrics, tracing and health primitives; OpenTelemetry export is Planned.
Spec reference: dream_build.md §24.1 (events and operational telemetry).

## Overview

`src/yantra/observability` provides stdlib-only telemetry primitives that are
redaction-safe and disabled by default. Nothing in this package starts a server,
opens a network connection or imports an optional telemetry dependency.

Existing components:

- `logging.py`: `StructuredLogger` / `get_logger` with named fields, sensitive
  key redaction, bearer/credential text redaction and no unsanitized tracebacks.
- `gateway_events.py`: metadata-only gateway audit events.
- `metrics.py`, `tracing.py`, `health.py`: described below.

## Metrics (`metrics.py`)

`MetricsRegistry(enabled=False)` holds in-memory Counter, Gauge and Histogram
metrics. Built-in definitions cover the §24.1 table:

| Metric | Kind | Labels |
|---|---|---|
| `run_terminal_total` | counter | `terminal_class`, `workload` |
| `model_request_seconds` | histogram | `provider_category` |
| `model_errors_total` | counter | `provider_category`, `error_category` |
| `token_usage_total` | counter | `kind`, `source` |
| `cost_estimate_unknown_total` | counter | none |
| `tool_outcomes_total` | counter | `outcome` |
| `approval_wait_seconds` | histogram | none |
| `queue_ready`, `queue_running` | gauge | none |
| `lease_expiry_total` | counter | none |
| `connector_events_total` | counter | `status` |
| `persistence_cas_conflicts_total` | counter | none |
| `checkpoint_total` | counter | none |

Safety rules:

- Label keys are restricted to a per-metric declaration and a module-level
  `ALLOWED_LABEL_KEYS` allowlist; undeclared or unknown keys raise `ValueError`.
- Label values must match `^[a-z0-9_.-]{1,64}$`. Values resembling emails,
  UUIDs, URLs, bearer/token prefixes or long hex tokens are rejected.
- Each metric has a cardinality budget (default 64 series). Once the budget is
  reached, new label combinations are bucketed into `other`, keeping total
  series at or below the budget.
- When `enabled=False`, recording methods validate inputs but store nothing and
  `render_prometheus()` returns an empty string.
- `render_prometheus()` renders Prometheus text exposition (0.0.4) with no HTTP
  server. Callers decide whether and how to expose it.

## Tracing (`tracing.py`)

- `TraceContext` carries W3C-compatible ids: 32-hex `trace_id`, 16-hex
  `span_id`, optional 16-hex `parent_span_id`, generated with `secrets`.
- `start_span(name, attributes, exporter=...)` is a context manager that
  propagates the active span via `contextvars`, records bounded `SpanRecord`
  values and exports them to an injected `SpanExporter` (default: `NoopExporter`).
  Exceptions mark the span `error` and propagate.
- Span attribute keys pass an allowlist (`ALLOWED_SPAN_ATTRIBUTES`) and a
  forbidden-substring filter (message, body, content, prompt, completion,
  argument, recipient, reasoning, password, secret, token, api_key,
  authorization, credential, email, address). Values pass through the same
  redaction as `logging.py`, plus email/URL stripping and a 256-character cap.
- `bind_correlation(run_id=..., task_id=..., invocation_id=...)` binds
  correlation ids in the current context; `correlation_fields()` returns bound
  ids plus `trace_id`/`span_id`/`parent_span_id` for `StructuredLogger`.
- `OpenTelemetryBridge` is a Protocol-only adapter boundary documented as
  Planned. No OpenTelemetry package is imported or configured; exporters remain
  disabled unless an operator injects one.

## Health (`health.py`)

`HealthMonitor(probes)` runs injected component probes (for example storage,
gateway, connectors, relay, workers) and produces a `HealthReport`:

- Component status is `ok`, `degraded` or `unavailable`; a probe returning a
  status or `(status, reason)` is normalized into `ComponentHealth` with a UTC
  `checked_at`.
- Overall status is `unavailable` if any component is unavailable, else
  `degraded` if any is degraded, else `ok`.
- Probe exceptions become `unavailable` with reason `probe failed: <ExceptionType>`
  so exception messages (which may contain paths or secrets) never surface.
- Reasons are redacted with the structured-logging redaction rules, home
  directory paths are collapsed to `~`, whitespace is collapsed and length is
  capped at 256 characters.
- `to_dict()` / `to_json()` emit JSON-safe, sorted output containing no home
  paths or credentials.

## Known limitations

- Metrics are process-local; aggregation across workers is the operator's
  responsibility via Prometheus scraping (not yet provided by YANTRA).
- Cardinality budget slots are reserved such that at most `budget - 1` distinct
  label combinations plus the `other` bucket are stored.
- OpenTelemetry export, Prometheus HTTP serving and metric persistence are
  Planned, not implemented.
