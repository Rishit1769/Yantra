"""Filtered, redacted and size-bounded JSON export of inspector events."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime

from yantra.cli_events import _safe_text  # pyright: ignore[reportPrivateUsage]
from yantra.inspector.projection import event_time, project_timeline

MAX_EXPORT_EVENTS = 200
MAX_EXPORT_BYTES = 64 * 1024
_EVENT_TYPE_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{0,127}$")


def _parse_bound(value: str | datetime | None, label: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = value.strip()
        if not text or len(text) > 64:
            raise ValueError(f"{label} must be a bounded ISO-8601 timestamp")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"{label} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{label} must include a timezone offset")
    return parsed


def normalize_types(types: Sequence[str] | None) -> list[str] | None:
    """Validate and deduplicate event type filters; empty means no filter."""
    if types is None:
        return None
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in types:
        value = raw.strip()
        if not value:
            continue
        if not _EVENT_TYPE_PATTERN.fullmatch(value):
            raise ValueError("event type filter is not a bounded event identifier")
        if value not in seen:
            seen.add(value)
            normalized.append(value)
    return normalized if normalized else None


def _bounded_identifier(value: str | None) -> str | None:
    if value is None:
        return None
    return _safe_text(value, max_length=128)


def export_events(
    events: Sequence[Mapping[str, object]],
    *,
    types: Sequence[str] | None = None,
    since: str | datetime | None = None,
    until: str | datetime | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
    max_events: int = MAX_EXPORT_EVENTS,
    max_bytes: int = MAX_EXPORT_BYTES,
) -> dict[str, object]:
    """Return a filtered, redacted export bounded by event count and UTF-8 bytes."""
    if max_events < 0 or max_bytes < 1:
        raise ValueError("export bounds must be non-negative")
    allowed_types = normalize_types(types)
    since_time = _parse_bound(since, "since")
    until_time = _parse_bound(until, "until")
    if since_time is not None and until_time is not None and since_time > until_time:
        raise ValueError("since must not be after until")

    filtered: list[dict[str, object]] = []
    for entry in project_timeline(events):
        kind = entry.get("event_type")
        if allowed_types is not None and (not isinstance(kind, str) or kind not in allowed_types):
            continue
        if since_time is not None or until_time is not None:
            occurred = event_time(entry)
            if occurred is None:
                continue
            if since_time is not None and occurred < since_time:
                continue
            if until_time is not None and occurred > until_time:
                continue
        filtered.append(entry)

    payload: dict[str, object] = {
        "session_id": _bounded_identifier(session_id),
        "run_id": _bounded_identifier(run_id),
        "filters": {
            "types": allowed_types,
            "since": _bounded_identifier(since if isinstance(since, str) else None),
            "until": _bounded_identifier(until if isinstance(until, str) else None),
        },
        "count": 0,
        "truncated": False,
        "events": [],
    }
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    if len(encoded) > max_bytes:
        raise ValueError("max_bytes is too small for the export envelope")

    included: list[dict[str, object]] = []
    truncated = False
    for entry in filtered:
        if len(included) >= max_events:
            truncated = True
            break
        candidate_events = [*included, entry]
        payload["events"] = candidate_events
        payload["count"] = len(candidate_events)
        candidate = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        if len(candidate) > max_bytes:
            payload["events"] = included
            payload["count"] = len(included)
            truncated = True
            break
        included = candidate_events
    payload["events"] = included
    payload["count"] = len(included)
    payload["truncated"] = truncated or len(included) < len(filtered)
    return payload


def export_json(
    events: Sequence[Mapping[str, object]],
    *,
    types: Sequence[str] | None = None,
    since: str | datetime | None = None,
    until: str | datetime | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
    max_events: int = MAX_EXPORT_EVENTS,
    max_bytes: int = MAX_EXPORT_BYTES,
) -> str:
    """Serialize a bounded export payload to compact ASCII JSON."""
    payload = export_events(
        events,
        types=types,
        since=since,
        until=until,
        session_id=session_id,
        run_id=run_id,
        max_events=max_events,
        max_bytes=max_bytes,
    )
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
