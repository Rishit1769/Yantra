"""Redaction-safe, bounded in-process metrics with optional Prometheus text rendering.

Metrics are disabled by default. Label keys come from a fixed allowlist and each
metric declares the labels it accepts at registration time. Label values must be
short bounded identifiers; values resembling emails, UUIDs, URLs or tokens are
rejected. Per-metric cardinality is bounded and overflow buckets to ``other``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_LABEL_KEY = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_LABEL_VALUE = re.compile(r"^[a-z0-9_.-]{1,64}$")
_EMAIL_LIKE = re.compile(r"@")
_URL_LIKE = re.compile(r"(?i)(?:://|^www\.)")
_UUID_LIKE = re.compile(r"(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_TOKEN_LIKE = re.compile(
    r"(?i)(?:^bearer[-_.]|^token[-_.]|^secret[-_.]|^password[-_.]|^api[_-]?key"
    r"|^sk-[a-z0-9]|^ghp_[a-z0-9]|^xox[baprs]-|^[0-9a-f]{20,}$)"
)

ALLOWED_LABEL_KEYS: frozenset[str] = frozenset(
    {
        "terminal_class",
        "workload",
        "provider_category",
        "error_category",
        "kind",
        "source",
        "outcome",
        "status",
        "queue",
        "worker_class",
        "tool_outcome",
        "connector_status",
        "model_category",
        "stage",
    }
)

DEFAULT_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
    120.0,
    300.0,
)


class MetricKind(StrEnum):
    COUNTER = "counter"
    GAUGE = "gauge"
    HISTOGRAM = "histogram"


@dataclass(frozen=True)
class MetricDefinition:
    name: str
    kind: MetricKind
    help: str
    labels: tuple[str, ...] = ()
    cardinality_budget: int = 64
    buckets: tuple[float, ...] = DEFAULT_BUCKETS


@dataclass
class _Series:
    value: float = 0.0
    count: int = 0
    total: float = 0.0
    buckets: list[int] = field(default_factory=list[int])


def _validate_label_value(value: str) -> None:
    if not value:
        raise ValueError("label value must be a non-empty string")
    if (
        _EMAIL_LIKE.search(value)
        or _URL_LIKE.search(value)
        or _UUID_LIKE.fullmatch(value)
        or _TOKEN_LIKE.search(value)
    ):
        raise ValueError("label value rejected: looks like identifying or secret data")
    if not _LABEL_VALUE.fullmatch(value):
        raise ValueError("label value rejected: must match ^[a-z0-9_.-]{1,64}$")


def _validate_number(value: float, *, non_negative: bool = False) -> float:
    if isinstance(value, bool):
        raise ValueError("metric value must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("metric value must be a finite number")
    if non_negative and number < 0:
        raise ValueError("metric value must be non-negative")
    return number


def _new_series(definition: MetricDefinition) -> _Series:
    buckets: list[int] = (
        [0] * len(definition.buckets) if definition.kind is MetricKind.HISTOGRAM else []
    )
    return _Series(buckets=buckets)


def _validate_definition(definition: MetricDefinition) -> None:
    if not _NAME.fullmatch(definition.name):
        raise ValueError(f"invalid metric name: {definition.name!r}")
    if not definition.help.strip():
        raise ValueError(f"metric {definition.name!r} requires non-empty help text")
    if definition.cardinality_budget < 1:
        raise ValueError("cardinality_budget must be at least 1")
    seen: set[str] = set()
    for label in definition.labels:
        if not _LABEL_KEY.fullmatch(label):
            raise ValueError(f"invalid label key: {label!r}")
        if label not in ALLOWED_LABEL_KEYS:
            raise ValueError(f"label key {label!r} is not in the allowlist")
        if label in seen:
            raise ValueError(f"duplicate label key: {label!r}")
        seen.add(label)
    if definition.kind is MetricKind.HISTOGRAM:
        if not definition.buckets:
            raise ValueError(f"histogram {definition.name!r} requires buckets")
        previous = 0.0
        for bound in definition.buckets:
            if not math.isfinite(bound) or bound <= 0.0 or bound <= previous:
                raise ValueError("histogram buckets must be finite and strictly increasing")
            previous = bound


class Metric:
    """Base handle for a registered metric."""

    def __init__(self, registry: MetricsRegistry, definition: MetricDefinition) -> None:
        self._registry = registry
        self.definition = definition

    @property
    def name(self) -> str:
        return self.definition.name

    def _resolve(
        self, labels: Mapping[str, str]
    ) -> tuple[tuple[tuple[str, str], ...], _Series] | None:
        definition = self.definition
        if set(labels) != set(definition.labels):
            raise ValueError(
                f"metric {definition.name!r} requires labels {definition.labels!r}; "
                f"received {tuple(sorted(labels))!r}"
            )
        normalized: list[tuple[str, str]] = []
        for key in definition.labels:
            value = labels[key]
            _validate_label_value(value)
            normalized.append((key, value))
        key_tuple = tuple(normalized)
        if not self._registry.enabled:
            return None
        series_map = self._registry.series_for_metric(definition.name)
        if key_tuple in series_map:
            return key_tuple, series_map[key_tuple]
        limit = max(definition.cardinality_budget - 1, 0)
        if len(series_map) >= limit:
            other_key = tuple((label, "other") for label in definition.labels)
            if other_key not in series_map:
                series_map[other_key] = _new_series(definition)
            return other_key, series_map[other_key]
        series_map[key_tuple] = _new_series(definition)
        return key_tuple, series_map[key_tuple]


class Counter(Metric):
    def inc(self, amount: float = 1.0, **labels: str) -> None:
        delta = _validate_number(amount, non_negative=True)
        resolved = self._resolve(labels)
        if resolved is None:
            return
        _, series = resolved
        series.value += delta


class Gauge(Metric):
    def set(self, value: float, **labels: str) -> None:
        number = _validate_number(value)
        resolved = self._resolve(labels)
        if resolved is None:
            return
        _, series = resolved
        series.value = number

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        delta = _validate_number(amount)
        resolved = self._resolve(labels)
        if resolved is None:
            return
        _, series = resolved
        series.value += delta


class Histogram(Metric):
    def observe(self, value: float, **labels: str) -> None:
        number = _validate_number(value)
        resolved = self._resolve(labels)
        if resolved is None:
            return
        _, series = resolved
        series.count += 1
        series.total += number
        for index, bound in enumerate(self.definition.buckets):
            if number <= bound:
                series.buckets[index] += 1


def _escape_help(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _render_labels(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    rendered = ",".join(f'{key}="{_escape_label(value)}"' for key, value in labels)
    return "{" + rendered + "}"


def _format_float(value: float) -> str:
    return repr(float(value))


class MetricsRegistry:
    """In-memory metrics registry; disabled by default and never exports on its own."""

    def __init__(self, *, enabled: bool = False, cardinality_budget: int = 64) -> None:
        if cardinality_budget < 1:
            raise ValueError("cardinality_budget must be at least 1")
        self.enabled = bool(enabled)
        self._default_budget = cardinality_budget
        self._metrics: dict[str, Metric] = {}
        self._series: dict[str, dict[tuple[tuple[str, str], ...], _Series]] = {}

        self.run_terminal_total = self.register_counter(
            "run_terminal_total",
            "Runs by terminal class and workload.",
            labels=("terminal_class", "workload"),
        )
        self.model_request_seconds = self.register_histogram(
            "model_request_seconds",
            "Model request duration in seconds by provider category.",
            labels=("provider_category",),
        )
        self.model_errors_total = self.register_counter(
            "model_errors_total",
            "Model request errors by provider and error category.",
            labels=("provider_category", "error_category"),
        )
        self.token_usage_total = self.register_counter(
            "token_usage_total",
            "Reported token usage by kind and source.",
            labels=("kind", "source"),
        )
        self.cost_estimate_unknown_total = self.register_counter(
            "cost_estimate_unknown_total",
            "Cost accounting events where cost was unknown.",
        )
        self.tool_outcomes_total = self.register_counter(
            "tool_outcomes_total",
            "Tool outcomes by bounded outcome category.",
            labels=("outcome",),
        )
        self.approval_wait_seconds = self.register_histogram(
            "approval_wait_seconds",
            "Approval wait latency in seconds.",
        )
        self.queue_ready = self.register_gauge(
            "queue_ready",
            "Queued work items ready to run.",
        )
        self.queue_running = self.register_gauge(
            "queue_running",
            "Work items currently running.",
        )
        self.lease_expiry_total = self.register_counter(
            "lease_expiry_total",
            "Work leases that expired.",
        )
        self.connector_events_total = self.register_counter(
            "connector_events_total",
            "Connector events by bounded status.",
            labels=("status",),
        )
        self.persistence_cas_conflicts_total = self.register_counter(
            "persistence_cas_conflicts_total",
            "Persistence compare-and-swap conflicts.",
        )
        self.checkpoint_total = self.register_counter(
            "checkpoint_total",
            "Checkpoints recorded.",
        )

    def series_for_metric(self, name: str) -> dict[tuple[tuple[str, str], ...], _Series]:
        if name not in self._series:
            raise KeyError(name)
        return self._series[name]

    def _add(self, metric: Metric) -> None:
        definition = metric.definition
        _validate_definition(definition)
        if definition.name in self._metrics:
            raise ValueError(f"metric {definition.name!r} is already registered")
        self._metrics[definition.name] = metric
        self._series[definition.name] = {}

    def register_counter(
        self,
        name: str,
        help: str,
        *,
        labels: tuple[str, ...] = (),
        cardinality_budget: int | None = None,
    ) -> Counter:
        definition = MetricDefinition(
            name=name,
            kind=MetricKind.COUNTER,
            help=help,
            labels=labels,
            cardinality_budget=(
                self._default_budget if cardinality_budget is None else cardinality_budget
            ),
        )
        metric = Counter(self, definition)
        self._add(metric)
        return metric

    def register_gauge(
        self,
        name: str,
        help: str,
        *,
        labels: tuple[str, ...] = (),
        cardinality_budget: int | None = None,
    ) -> Gauge:
        definition = MetricDefinition(
            name=name,
            kind=MetricKind.GAUGE,
            help=help,
            labels=labels,
            cardinality_budget=(
                self._default_budget if cardinality_budget is None else cardinality_budget
            ),
        )
        metric = Gauge(self, definition)
        self._add(metric)
        return metric

    def register_histogram(
        self,
        name: str,
        help: str,
        *,
        labels: tuple[str, ...] = (),
        cardinality_budget: int | None = None,
        buckets: tuple[float, ...] = DEFAULT_BUCKETS,
    ) -> Histogram:
        definition = MetricDefinition(
            name=name,
            kind=MetricKind.HISTOGRAM,
            help=help,
            labels=labels,
            cardinality_budget=(
                self._default_budget if cardinality_budget is None else cardinality_budget
            ),
            buckets=buckets,
        )
        metric = Histogram(self, definition)
        self._add(metric)
        return metric

    def cardinality(self, name: str) -> int:
        if name not in self._series:
            raise KeyError(name)
        return len(self._series[name])

    def render_prometheus(self) -> str:
        """Render Prometheus text exposition (0.0.4) or an empty string when disabled."""
        if not self.enabled:
            return ""
        lines: list[str] = []
        for name in sorted(self._metrics):
            metric = self._metrics[name]
            definition = metric.definition
            lines.append(f"# HELP {definition.name} {_escape_help(definition.help)}")
            lines.append(f"# TYPE {definition.name} {definition.kind.value}")
            series_map = self._series[definition.name]
            for label_key in sorted(series_map):
                series = series_map[label_key]
                label_text = _render_labels(label_key)
                if definition.kind is MetricKind.COUNTER:
                    lines.append(f"{definition.name}{label_text} {_format_float(series.value)}")
                elif definition.kind is MetricKind.GAUGE:
                    lines.append(f"{definition.name}{label_text} {_format_float(series.value)}")
                else:
                    for bound, count in zip(definition.buckets, series.buckets, strict=True):
                        bucket_labels = (*label_key, ("le", _format_float(bound)))
                        lines.append(
                            f"{definition.name}_bucket{_render_labels(bucket_labels)} {count}"
                        )
                    inf_labels = (*label_key, ("le", "+Inf"))
                    lines.append(
                        f"{definition.name}_bucket{_render_labels(inf_labels)} {series.count}"
                    )
                    lines.append(f"{definition.name}_sum{label_text} {_format_float(series.total)}")
                    lines.append(f"{definition.name}_count{label_text} {series.count}")
        if not lines:
            return ""
        return "\n".join(lines) + "\n"
