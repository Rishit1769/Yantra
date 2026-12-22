"""Red-first tests for inspector projections and filtered export."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest

from yantra.inspector.export import export_events, export_json
from yantra.inspector.projection import (
    project_cost,
    project_dag,
    project_failures,
    project_timeline,
    project_tools,
)

SECRET = "inspector-secret-canary-7f3a"


def _base_events() -> list[dict[str, object]]:
    session_id = str(uuid4())
    run_id = str(uuid4())
    parent_run_id = str(uuid4())
    return [
        {
            "sequence": 1,
            "event_type": "run.created",
            "occurred_at": "2026-01-01T00:00:00+00:00",
            "session_id": session_id,
            "run_id": run_id,
            "agent_id": "agent-1",
            "metadata": {
                "parent_run_id": parent_run_id,
                "task_id": "task-1",
                "parent_task_id": "task-root",
                "api_key": SECRET,
            },
            "payload": {"token": SECRET},
        },
        {
            "sequence": 2,
            "event_type": "run.started",
            "occurred_at": "2026-01-01T00:00:01+00:00",
            "session_id": session_id,
            "run_id": run_id,
            "state": "running",
        },
        {
            "sequence": 3,
            "event_type": "tool.call_requested",
            "occurred_at": "2026-01-01T00:00:02+00:00",
            "session_id": session_id,
            "run_id": run_id,
            "call_id": "call-1",
            "tool_name": "<script>read_file</script>",
            "payload": {"arguments": {"api_key": SECRET}},
        },
        {
            "sequence": 4,
            "event_type": "tool.execution_completed",
            "occurred_at": "2026-01-01T00:00:03+00:00",
            "session_id": session_id,
            "run_id": run_id,
            "execution_id": "exec-1",
            "result": {
                "call_id": "call-1",
                "name": "read_file",
                "result": SECRET,
                "is_error": False,
            },
        },
        {
            "sequence": 5,
            "event_type": "tool.execution_failed",
            "occurred_at": "2026-01-01T00:00:04+00:00",
            "session_id": session_id,
            "run_id": run_id,
            "execution_id": "exec-2",
            "call_id": "call-2",
            "tool_name": "send_email",
            "error_code": "permission_denied",
            "message": f"failed with api_key={SECRET}",
        },
        {
            "sequence": 6,
            "event_type": "model.token.delta",
            "occurred_at": "2026-01-01T00:00:05+00:00",
            "session_id": session_id,
            "run_id": run_id,
            "payload": {"text": SECRET},
        },
        {
            "sequence": 7,
            "event_type": "run.failed",
            "occurred_at": "2026-01-01T00:00:06+00:00",
            "session_id": session_id,
            "run_id": run_id,
            "state": "failed",
            "error_code": "provider_error",
            "termination_reason": "error",
            "message": f"request failed: Authorization: Bearer {SECRET}",
            "raw_result": {"output": SECRET},
        },
    ]


def test_timeline_is_redacted_and_never_includes_raw_payloads() -> None:
    events = _base_events()
    timeline = project_timeline(events)
    rendered = json.dumps(timeline)
    assert SECRET not in rendered
    assert "payload" not in rendered
    assert "raw_result" not in rendered
    assert len(timeline) == len(events)
    first = timeline[0]
    assert first["event_type"] == "run.created"
    assert first["status"] == "outcome unknown"
    assert first["summary"]
    delta = timeline[5]
    assert delta["is_delta"] is True
    assert delta["status"] == "stream delta (not completion)"
    failed = timeline[6]
    assert failed["status"] == "outcome unknown"
    details = failed["details"]
    assert isinstance(details, dict)
    assert details["error_code"] == "provider_error"
    assert details["termination_reason"] == "error"


def test_dag_from_parent_run_and_task_links() -> None:
    events = _base_events()
    root_run_id = str(events[0]["run_id"])
    parent_run_id = str(events[0]["metadata"]["parent_run_id"])  # type: ignore[index]
    dag = project_dag(events, run_id=root_run_id)
    nodes = {node["id"]: node for node in dag["nodes"]}  # type: ignore[union-attr]
    assert nodes[parent_run_id]["kind"] == "run"
    assert nodes[root_run_id]["kind"] == "run"
    assert nodes["task-root"]["kind"] == "task"
    assert nodes["task-1"]["kind"] == "task"
    edges = {(edge["from"], edge["to"], edge["kind"]) for edge in dag["edges"]}  # type: ignore[union-attr]
    assert (parent_run_id, root_run_id, "parent_run") in edges
    assert ("task-root", "task-1", "parent_task") in edges
    assert SECRET not in json.dumps(dag)


def test_tools_project_outcomes_without_result_payloads() -> None:
    tools = project_tools(_base_events())
    assert len(tools) == 2
    first, second = tools
    assert first["call_id"] == "call-1"
    assert first["tool_name"] == "read_file"
    assert first["status"] == "completed"
    assert first["outcome"] == "completed"
    assert second["call_id"] == "call-2"
    assert second["tool_name"] == "send_email"
    assert second["status"] == "failed"
    assert second["outcome"] == "failed"
    assert second["error_code"] == "permission_denied"
    rendered = json.dumps(tools)
    assert SECRET not in rendered
    assert "result" not in rendered


def test_cost_is_null_without_usage_and_sums_present_fields() -> None:
    empty = project_cost(_base_events())
    assert empty["usage_available"] is False
    assert empty["cost_usd"] is None
    assert empty["total_tokens"] is None
    assert empty["input_tokens"] is None
    assert empty["output_tokens"] is None
    assert empty["cost_available"] is False

    usage_events: list[dict[str, object]] = [
        {
            "event_type": "model.response_received",
            "usage": {
                "input_tokens": 10,
                "output_tokens": 5,
                "total_tokens": 15,
                "provider_reported_cost_usd": "0.0025",
            },
        },
        {
            "event_type": "model.response_received",
            "usage": {"input_tokens": 2, "output_tokens": 3, "total_tokens": 5},
        },
    ]
    cost = project_cost(usage_events)
    assert cost["usage_available"] is True
    assert cost["input_tokens"] == 12
    assert cost["output_tokens"] == 8
    assert cost["total_tokens"] == 20
    assert cost["cost_available"] is True
    assert cost["cost_usd"] == pytest.approx(0.0025)


def test_failures_include_redacted_details_only() -> None:
    failures = project_failures(_base_events())
    assert len(failures) == 2
    tool_failure, run_failure = failures
    assert tool_failure["event_type"] == "tool.execution_failed"
    assert tool_failure["error_code"] == "permission_denied"
    assert run_failure["event_type"] == "run.failed"
    assert run_failure["termination_reason"] == "error"
    rendered = json.dumps(failures)
    assert SECRET not in rendered
    for failure in failures:
        assert "raw_result" not in failure
        assert "payload" not in failure
        assert "message" not in failure
        assert "reason" not in failure


def test_export_filters_by_type_and_time_range() -> None:
    events = _base_events()
    filtered = export_events(
        events,
        types=["run.started", "run.failed"],
        since="2026-01-01T00:00:01+00:00",
        until="2026-01-01T00:00:06+00:00",
    )
    assert filtered["count"] == 2
    assert filtered["truncated"] is False
    exported = filtered["events"]
    assert isinstance(exported, list)
    assert [entry["event_type"] for entry in exported] == ["run.started", "run.failed"]

    narrowed = export_events(
        events, since="2026-01-01T00:00:04+00:00", until="2026-01-01T00:00:05+00:00"
    )
    assert narrowed["count"] == 2
    assert SECRET not in json.dumps(filtered)

    with pytest.raises(ValueError):
        export_events(events, since="2026-01-01T00:00:05+00:00", until="2026-01-01T00:00:01+00:00")
    with pytest.raises(ValueError):
        export_events(events, types=["Bad Type!"])
    with pytest.raises(ValueError):
        export_events(events, since="2026-01-01T00:00:00")


def test_export_is_bounded_by_count_and_bytes() -> None:
    events = _base_events()
    capped = export_events(events, max_events=2)
    assert capped["count"] == 2
    assert capped["truncated"] is True
    assert len(capped["events"]) == 2  # type: ignore[arg-type]

    text = export_json(events, max_bytes=900)
    assert len(text.encode("utf-8")) <= 900
    payload = json.loads(text)
    assert payload["truncated"] is True
    assert payload["count"] < len(events)
    assert SECRET not in text

    with pytest.raises(ValueError):
        export_events(events, max_bytes=10)
