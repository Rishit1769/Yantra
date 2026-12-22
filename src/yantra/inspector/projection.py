"""Pure projections of redacted runtime service events for the inspector.

Every returned string passes through the shared ``yantra.cli_events`` allowlist
and bounded-text helpers. Raw event payloads, tool arguments, model output and
free-form result fields are never included. Parent/child identifiers used for
the task DAG are limited to explicit identifier fields on the event or its
metadata mapping.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import cast

from yantra.cli_events import (
    _safe_text,  # pyright: ignore[reportPrivateUsage]
    render_event,
    render_status,
    status_label,
)
from yantra.cli_runtime import ServiceClient

_EVENT_KIND_STATUS: dict[str, str] = {
    "run.queued": "queued",
    "run.started": "running",
    "run.running": "running",
    "run.waiting_approval": "waiting approval",
    "approval.requested": "waiting approval",
    "run.completed": "completed",
    "run.partial": "partial",
    "run.cancelled": "cancelled",
    "run.failed": "outcome unknown",
    "run.outcome_unknown": "outcome unknown",
}

_DETAIL_FIELDS = (
    "agent_id",
    "provider_id",
    "model_id",
    "tool_name",
    "call_id",
    "execution_id",
    "outcome",
    "error_code",
    "termination_reason",
    "activity",
)
_FAILURE_EVENT_TYPES = frozenset(
    {"run.failed", "run.outcome_unknown", "run.partial", "tool.execution_failed"}
)
_DAG_IDENTIFIER_FIELDS = (
    "task_id",
    "parent_task_id",
    "parent_run_id",
    "child_run_id",
    "child_task_id",
)
_MAX_PAGES = 100
_PAGE_LIMIT = 256


def _text(value: object, *, max_length: int = 160) -> str | None:
    """Return bounded allowlisted text shared with CLI/TUI rendering."""
    return _safe_text(value, max_length=max_length)


def _mapping(value: object) -> Mapping[str, object] | None:
    if isinstance(value, Mapping):
        return cast(Mapping[str, object], value)
    return None


def _sequence(event: Mapping[str, object]) -> int | None:
    value = event.get("sequence")
    return value if type(value) is int else None


def _event_type(event: Mapping[str, object]) -> str:
    kind = _text(event.get("event_type"), max_length=128)
    if kind is None:
        kind = _text(event.get("type"), max_length=128)
    return kind if kind is not None else "event"


def _occurred_at(event: Mapping[str, object]) -> str | None:
    return _text(event.get("occurred_at"), max_length=64)


def _event_status(event: Mapping[str, object], kind: str) -> str:
    raw_state = event.get("state")
    if raw_state is None:
        raw_state = event.get("status")
    if raw_state is not None:
        return status_label(raw_state)
    if "delta" in kind.lower():
        return "stream delta (not completion)"
    mapped = _EVENT_KIND_STATUS.get(kind)
    if mapped is not None:
        return mapped
    return "outcome unknown"


def _details(event: Mapping[str, object]) -> dict[str, str]:
    details: dict[str, str] = {}
    for field in _DETAIL_FIELDS:
        text = _text(event.get(field))
        if text is not None:
            details[field] = text
    return details


def project_timeline(events: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """Project an ordered event page list into redacted timeline entries."""
    timeline: list[dict[str, object]] = []
    for event in events:
        kind = _event_type(event)
        timeline.append(
            {
                "sequence": _sequence(event),
                "event_type": kind,
                "occurred_at": _occurred_at(event),
                "status": _event_status(event, kind),
                "is_delta": "delta" in kind.lower(),
                "summary": render_event(event),
                "details": _details(event),
            }
        )
    return timeline


def _identifier(event: Mapping[str, object], field: str) -> str | None:
    direct = _text(event.get(field), max_length=128)
    if direct is not None:
        return direct
    metadata = _mapping(event.get("metadata"))
    if metadata is not None:
        return _text(metadata.get(field), max_length=128)
    return None


def project_dag(
    events: Sequence[Mapping[str, object]],
    *,
    run_id: str | None = None,
    session_id: str | None = None,
) -> dict[str, object]:
    """Build a task/run DAG from explicit parent/child identifiers in events."""
    root = _text(run_id, max_length=128)
    if root is None:
        for event in events:
            candidate = _identifier(event, "run_id")
            if candidate is not None:
                root = candidate
                break
    if root is None:
        root = "run"

    nodes: dict[str, dict[str, object]] = {}
    edges: list[dict[str, object]] = []
    seen_edges: set[tuple[str, str, str]] = set()

    def add_node(identifier: str, kind: str) -> None:
        existing = nodes.get(identifier)
        if existing is None:
            nodes[identifier] = {
                "id": identifier,
                "kind": kind,
                "label": identifier,
                "state": None,
            }
        elif existing.get("kind") != kind and kind == "run":
            existing["kind"] = kind

    def add_edge(source: str, target: str, kind: str) -> None:
        if source == target:
            return
        key = (source, target, kind)
        if key in seen_edges:
            return
        seen_edges.add(key)
        edges.append({"from": source, "to": target, "kind": kind})

    add_node(root, "run")
    for event in events:
        event_run = _identifier(event, "run_id") or root
        add_node(event_run, "run")
        state = _event_status(event, _event_type(event))
        if event.get("state") is not None or event.get("status") is not None:
            nodes[event_run]["state"] = state

        identifiers: dict[str, str] = {}
        for field in _DAG_IDENTIFIER_FIELDS:
            value = _identifier(event, field)
            if value is not None:
                identifiers[field] = value

        task_id = identifiers.get("task_id")
        parent_task = identifiers.get("parent_task_id")
        parent_run = identifiers.get("parent_run_id")
        child_run = identifiers.get("child_run_id")
        child_task = identifiers.get("child_task_id")

        if task_id is not None:
            add_node(task_id, "task")
        if parent_task is not None:
            add_node(parent_task, "task")
        if parent_run is not None:
            add_node(parent_run, "run")
        if child_run is not None:
            add_node(child_run, "run")
        if child_task is not None:
            add_node(child_task, "task")

        if parent_run is not None:
            add_edge(parent_run, event_run, "parent_run")
        if parent_task is not None:
            if task_id is not None:
                add_edge(parent_task, task_id, "parent_task")
            else:
                add_edge(parent_task, event_run, "parent_task")
        elif task_id is not None and parent_run is not None:
            add_edge(parent_run, task_id, "parent_run")
        if child_run is not None:
            add_edge(event_run, child_run, "child_run")
        if child_task is not None:
            source = task_id if task_id is not None else event_run
            add_edge(source, child_task, "child_task")

    return {
        "session_id": _text(session_id, max_length=128),
        "run_id": root,
        "nodes": list(nodes.values()),
        "edges": edges,
    }


def project_tools(events: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """Project tool request/start/completion/failure events into outcomes."""
    records: list[dict[str, object]] = []
    aliases: dict[str, dict[str, object]] = {}

    def find(call_id: str | None, execution_id: str | None) -> dict[str, object] | None:
        if call_id is not None and call_id in aliases:
            return aliases[call_id]
        if execution_id is not None and execution_id in aliases:
            return aliases[execution_id]
        return None

    def bind(record: dict[str, object], call_id: str | None, execution_id: str | None) -> None:
        if call_id is not None:
            aliases[call_id] = record
        if execution_id is not None:
            aliases[execution_id] = record

    for index, event in enumerate(events):
        kind = _event_type(event)
        if not kind.startswith("tool."):
            continue
        call_id = _text(event.get("call_id"), max_length=128)
        execution_id = _text(event.get("execution_id"), max_length=128)
        tool_name = _text(event.get("tool_name"), max_length=128)
        result = _mapping(event.get("result"))
        is_error: bool | None = None
        if result is not None:
            if tool_name is None:
                tool_name = _text(result.get("name"), max_length=128)
            if call_id is None:
                call_id = _text(result.get("call_id"), max_length=128)
            raw_is_error = result.get("is_error")
            if isinstance(raw_is_error, bool):
                is_error = raw_is_error

        record = find(call_id, execution_id)
        if record is None:
            new_record: dict[str, object] = {
                "tool_name": tool_name,
                "call_id": call_id,
                "execution_id": execution_id,
                "status": "unknown",
                "outcome": None,
                "error_code": None,
                "is_error": None,
                "sequence": _sequence(event),
                "event_index": index,
            }
            records.append(new_record)
            bind(new_record, call_id, execution_id)
            record = new_record
        else:
            if tool_name is not None:
                record["tool_name"] = tool_name
            if call_id is not None and record.get("call_id") is None:
                record["call_id"] = call_id
            if execution_id is not None and record.get("execution_id") is None:
                record["execution_id"] = execution_id
            bind(record, call_id, execution_id)
            sequence = _sequence(event)
            if sequence is not None and record.get("sequence") is None:
                record["sequence"] = sequence

        if kind == "tool.call_requested":
            if record.get("status") == "unknown":
                record["status"] = "requested"
        elif kind == "tool.execution_started":
            record["status"] = "started"
        elif kind == "tool.execution_completed":
            record["status"] = "completed"
            record["outcome"] = "failed" if is_error is True else "completed"
            record["is_error"] = is_error
        elif kind == "tool.execution_failed":
            record["status"] = "failed"
            record["outcome"] = "failed"
            record["error_code"] = _text(event.get("error_code"), max_length=128)

    return records


def _parse_decimal(value: object) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float, Decimal, str)):
        return None
    try:
        parsed = Decimal(str(value))
    except InvalidOperation:
        return None
    if not parsed.is_finite() or parsed < 0:
        return None
    return parsed


def _int_value(value: object) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return None


def project_cost(events: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """Total provider-reported usage/cost; absent fields stay null, never invented."""
    usage_seen = False
    input_tokens = 0
    output_tokens = 0
    total_tokens = 0
    tokens_present = False
    input_seen = False
    output_seen = False
    total_seen = False
    cost_total = Decimal(0)
    cost_seen = False

    for event in events:
        usage = _mapping(event.get("usage"))
        if usage is None:
            metadata = _mapping(event.get("metadata"))
            if metadata is not None:
                usage = _mapping(metadata.get("usage"))
        if usage is None:
            continue
        usage_seen = True
        input_value = _int_value(usage.get("input_tokens"))
        output_value = _int_value(usage.get("output_tokens"))
        total_value = _int_value(usage.get("total_tokens"))
        if input_value is not None:
            input_seen = True
            input_tokens += input_value
            tokens_present = True
        if output_value is not None:
            output_seen = True
            output_tokens += output_value
            tokens_present = True
        if total_value is not None:
            total_seen = True
            total_tokens += total_value
            tokens_present = True
        elif input_value is not None and output_value is not None:
            total_seen = True
            total_tokens += input_value + output_value
        for cost_key in ("provider_reported_cost_usd", "cost_usd"):
            cost_value = _parse_decimal(usage.get(cost_key))
            if cost_value is not None:
                cost_seen = True
                cost_total += cost_value
                break

    return {
        "usage_available": usage_seen,
        "input_tokens": input_tokens if input_seen else None,
        "output_tokens": output_tokens if output_seen else None,
        "total_tokens": total_tokens if tokens_present and total_seen else None,
        "cost_usd": float(cost_total) if cost_seen else None,
        "cost_available": cost_seen,
        "currency": "USD" if cost_seen else None,
    }


def project_failures(events: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """Project failure and unknown-outcome evidence with redacted details."""
    failures: list[dict[str, object]] = []
    for event in events:
        kind = _event_type(event)
        error_code = _text(event.get("error_code"), max_length=128)
        termination_reason = _text(event.get("termination_reason"), max_length=128)
        raw_state = event.get("state")
        if raw_state is None:
            raw_state = event.get("status")
        state_label: str | None = status_label(raw_state) if raw_state is not None else None
        if (
            kind not in _FAILURE_EVENT_TYPES
            and error_code is None
            and termination_reason is None
            and state_label != "outcome unknown"
        ):
            continue
        # Free-form messages are deliberately not projected: only structured,
        # bounded reason codes and identifying fields are safe to display.
        failures.append(
            {
                "sequence": _sequence(event),
                "event_type": kind,
                "occurred_at": _occurred_at(event),
                "state": state_label,
                "error_code": error_code,
                "termination_reason": termination_reason,
                "tool_name": _text(event.get("tool_name"), max_length=128),
            }
        )
    return failures


def _event_dicts(page: Mapping[str, object]) -> list[dict[str, object]]:
    raw_events = page.get("events")
    if not isinstance(raw_events, list):
        raise ValueError("event page is malformed")
    entries: list[dict[str, object]] = []
    for raw in cast(list[object], raw_events):
        if not isinstance(raw, dict):
            raise ValueError("event page entry is malformed")
        entries.append(cast(dict[str, object], raw))
    return entries


async def fetch_run_events(
    client: ServiceClient,
    session_id: str,
    run_id: str,
    *,
    page_limit: int = _PAGE_LIMIT,
    max_pages: int = _MAX_PAGES,
) -> list[dict[str, object]]:
    """Page through redacted durable events using the durable cursor."""
    events: list[dict[str, object]] = []
    seen: set[int] = set()
    after = 0
    for _ in range(max_pages):
        page = await client.events_page(run_id, session_id, after_sequence=after, limit=page_limit)
        batch = _event_dicts(page)
        if not batch:
            break
        advanced = False
        for event in batch:
            sequence = _sequence(event)
            if sequence is not None:
                if sequence in seen or sequence <= after:
                    continue
                seen.add(sequence)
                after = sequence
                advanced = True
            events.append(event)
        if page.get("has_more") is not True or not advanced:
            break
    return events


def _status_summary(snapshot: Mapping[str, object]) -> dict[str, object]:
    state = snapshot.get("state")
    if state is None:
        state = snapshot.get("status")
    return {
        "state": status_label(state),
        "summary": render_status(snapshot),
        "done": snapshot.get("done") is True,
        "cursor": snapshot.get("cursor") if type(snapshot.get("cursor")) is int else None,
        "termination_reason": _text(snapshot.get("termination_reason"), max_length=128),
    }


async def project_run(
    client: ServiceClient,
    session_id: str,
    run_id: str,
) -> dict[str, object]:
    """Read one run's status and events, then build every projection."""
    events = await fetch_run_events(client, session_id, run_id)
    snapshot = await client.run_status(run_id, session_id)
    return {
        "session_id": _text(session_id, max_length=128),
        "run_id": _text(run_id, max_length=128),
        "status": _status_summary(snapshot),
        "timeline": project_timeline(events),
        "dag": project_dag(events, run_id=run_id, session_id=session_id),
        "tools": project_tools(events),
        "cost": project_cost(events),
        "failures": project_failures(events),
    }


def event_time(entry: Mapping[str, object]) -> datetime | None:
    """Parse one projected timeline entry's timestamp, if present and valid."""
    raw = entry.get("occurred_at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed
