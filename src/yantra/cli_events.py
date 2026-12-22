"""Allowlisted redaction and status labels shared by the CLI and line-mode TUI.

Rendered output never includes arbitrary event or approval payloads. Only a
small set of scalar identifying fields is projected, so stream deltas are
clearly labelled as non-terminal and unknown outcomes stay visible as
``outcome unknown``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

_MAX_FIELD_LENGTH = 160

_STATUS_LABELS: dict[str, str] = {
    "created": "queued",
    "queued": "queued",
    "ready": "queued",
    "resource_blocked": "queued",
    "waiting_for_retry": "queued",
    "pending": "queued",
    "running": "running",
    "waiting_for_model": "running",
    "waiting_for_tool": "running",
    "waiting_for_children": "running",
    "waiting_approval": "waiting approval",
    "waiting approval": "waiting approval",
    "waiting_for_approval": "waiting approval",
    "awaiting_approval": "waiting approval",
    "approval_required": "waiting approval",
    "pending_approval": "waiting approval",
    "completed": "completed",
    "succeeded": "completed",
    "success": "completed",
    "partial": "partial",
    "partial_success": "partial",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "failed": "outcome unknown",
    "budget_exhausted": "outcome unknown",
    "deadline_exceeded": "outcome unknown",
    "unknown": "outcome unknown",
    "outcome_unknown": "outcome unknown",
    "outcome unknown": "outcome unknown",
}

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

_EVENT_FIELDS = ("tool_name", "outcome", "error_code", "termination_reason")
_APPROVAL_FIELDS = (
    "approval_id",
    "id",
    "status",
    "decision",
    "digest",
    "expected_digest",
    "preview_digest",
    "tool_name",
    "summary",
    "side_effect",
    "expires_at",
    "created_at",
)
_PREVIEW_FIELDS = (
    "summary",
    "description",
    "tool_name",
    "side_effect",
    "scope",
    "digest",
    "preview_digest",
    "expires_at",
)


def _safe_text(value: object, *, max_length: int = _MAX_FIELD_LENGTH) -> str | None:
    """Return bounded printable text for a scalar field, or ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        cleaned = "".join(
            char if char.isprintable() and char not in "\r\n\t" else " " for char in value
        )
        cleaned = " ".join(cleaned.split())
        if not cleaned:
            return None
        return cleaned[:max_length]
    return None


def status_label(value: object) -> str:
    """Return one canonical status label; unknown states become ``outcome unknown``."""
    if isinstance(value, str):
        key = value.strip().lower()
        mapped = _STATUS_LABELS.get(key)
        if mapped is not None:
            return mapped
    return "outcome unknown"


def render_event(event: Mapping[str, object]) -> str:
    """Render one event using only allowlisted, bounded scalar fields."""
    sequence = event.get("sequence")
    sequence_text = str(sequence) if type(sequence) is int else "?"
    kind = _safe_text(event.get("event_type")) or _safe_text(event.get("type")) or "event"
    is_delta = "delta" in kind.lower()
    raw_state = event.get("state")
    if raw_state is None:
        raw_state = event.get("status")
    if raw_state is not None:
        state_text = f"status={status_label(raw_state)}"
    elif is_delta:
        state_text = "status=stream delta (not completion)"
    elif kind in _EVENT_KIND_STATUS:
        state_text = f"status={_EVENT_KIND_STATUS[kind]}"
    else:
        state_text = "status=outcome unknown"
    parts = [f"[{sequence_text}]", f"sequence={sequence_text}", kind, state_text]
    if is_delta and "not completion" not in state_text:
        parts.append("stream delta (not completion)")
    for field in _EVENT_FIELDS:
        text = _safe_text(event.get(field))
        if text is not None:
            parts.append(f"{field}={text}")
    return " ".join(parts)


def render_status(snapshot: Mapping[str, object]) -> str:
    """Render a run status snapshot with a canonical status label."""
    state = snapshot.get("state")
    if state is None:
        state = snapshot.get("status")
    parts = [f"state={status_label(state)}"]
    run_id = _safe_text(snapshot.get("run_id"))
    if run_id is not None:
        parts.append(f"run_id={run_id}")
    if snapshot.get("done") is True:
        parts.append("done=true")
    elif snapshot.get("done") is False:
        parts.append("done=false")
    cursor = snapshot.get("cursor")
    if type(cursor) is int:
        parts.append(f"cursor={cursor}")
    reason = _safe_text(snapshot.get("termination_reason"))
    if reason is not None:
        parts.append(f"termination_reason={reason}")
    return " ".join(parts)


def render_approval(record: Mapping[str, object]) -> str:
    """Render one approval preview with an allowlisted field projection."""
    if isinstance(record.get("approval"), dict):
        nested = cast(dict[str, object], record.get("approval"))
        return render_approval(nested)
    lines: list[str] = []
    for field in _APPROVAL_FIELDS:
        text = _safe_text(record.get(field))
        if text is not None:
            lines.append(f"{field}: {text}")
    preview = record.get("preview")
    if isinstance(preview, dict):
        projected = cast(dict[str, object], preview)
        for field in _PREVIEW_FIELDS:
            text = _safe_text(projected.get(field))
            if text is not None:
                lines.append(f"preview.{field}: {text}")
    return "\n".join(lines) if lines else "(no displayable approval fields)"
