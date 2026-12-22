"""Red-first tests for the unified calendar contract (dream_build.md §20.1–20.5)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import pytest
from pydantic import ValidationError

from yantra.integrations.calendar.contract import (
    AvailabilityQuery,
    AvailabilitySnapshot,
    BusyInterval,
    CalendarBinding,
    CalendarContractError,
    CalendarEvent,
    CalendarTimeAmbiguityError,
    EventMutation,
    build_event_preview,
    resolve_event_times,
    resolve_local_datetime,
    validate_address,
    validate_recurrence,
)

BINDING = CalendarBinding(
    account_id="acct-1",
    calendar_id="cal-1",
    display_name="Work",
    timezone="America/New_York",
    access_role="owner",
)


def make_event(**overrides: object) -> CalendarEvent:
    payload: dict[str, object] = {
        "account_id": "acct-1",
        "calendar_id": "cal-1",
        "title": "Planning",
        "start": datetime(2026, 5, 1, 9, 0),
        "end": datetime(2026, 5, 1, 10, 0),
        "timezone": "America/New_York",
        "all_day": False,
        "attendees": ["a@example.com"],
        "notification_policy": "none",
    }
    payload.update(overrides)
    return CalendarEvent.model_validate(payload)


# ---------------------------------------------------------------------------
# Timezone / DST semantics
# ---------------------------------------------------------------------------


def test_new_york_spring_forward_gap_requires_explicit_resolution() -> None:
    with pytest.raises(CalendarTimeAmbiguityError):
        make_event(
            start=datetime(2026, 3, 8, 2, 30),
            end=datetime(2026, 3, 8, 4, 0),
        )


def test_spring_forward_gap_shift_forward_resolves_post_transition() -> None:
    event = make_event(
        start=datetime(2026, 3, 8, 2, 30),
        end=datetime(2026, 3, 8, 4, 0),
        gap_resolution="shift_forward",
    )
    resolved = resolve_event_times(event)
    assert resolved.start_local.startswith("2026-03-08T03:30:00-04:00")
    assert resolved.start_utc == datetime(2026, 3, 8, 7, 30, tzinfo=UTC)


def test_spring_forward_gap_shift_backward_resolves_pre_transition() -> None:
    event = make_event(
        start=datetime(2026, 3, 8, 2, 30),
        end=datetime(2026, 3, 8, 4, 0),
        gap_resolution="shift_backward",
    )
    resolved = resolve_event_times(event)
    assert resolved.start_local.startswith("2026-03-08T01:30:00-05:00")
    assert resolved.start_utc == datetime(2026, 3, 8, 6, 30, tzinfo=UTC)


def test_fall_back_ambiguous_local_time_requires_explicit_fold() -> None:
    with pytest.raises(CalendarTimeAmbiguityError):
        make_event(
            start=datetime(2026, 11, 1, 1, 30),
            end=datetime(2026, 11, 1, 3, 0),
        )


def test_fall_back_fold_zero_and_one_resolve_distinct_instants() -> None:
    first = make_event(
        start=datetime(2026, 11, 1, 1, 30),
        end=datetime(2026, 11, 1, 3, 0),
        fold=0,
    )
    second = make_event(
        start=datetime(2026, 11, 1, 1, 30),
        end=datetime(2026, 11, 1, 3, 0),
        fold=1,
    )
    assert resolve_event_times(first).start_utc == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert resolve_event_times(second).start_utc == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)


def test_resolve_local_datetime_rejects_invalid_timezone() -> None:
    with pytest.raises(CalendarContractError):
        resolve_local_datetime(datetime(2026, 5, 1, 9, 0), "Mars/Olympus")


def test_event_rejects_unknown_iana_timezone() -> None:
    with pytest.raises(ValidationError):
        make_event(timezone="Not/AZone")


# ---------------------------------------------------------------------------
# All-day and boundary validation
# ---------------------------------------------------------------------------


def test_all_day_event_uses_date_boundaries_not_midnight_utc() -> None:
    event = make_event(
        start=date(2026, 5, 1),
        end=date(2026, 5, 3),
        all_day=True,
    )
    resolved = resolve_event_times(event)
    assert resolved.all_day is True
    assert resolved.start_local == "2026-05-01"
    assert resolved.end_local == "2026-05-03"
    assert resolved.start_utc is None
    assert resolved.end_utc is None
    dumped = event.model_dump(mode="json")
    assert dumped["start"] == "2026-05-01"
    assert dumped["end"] == "2026-05-03"


def test_all_day_event_rejects_datetime_boundaries() -> None:
    with pytest.raises(ValidationError):
        make_event(
            start=datetime(2026, 5, 1, 0, 0),
            end=datetime(2026, 5, 3, 0, 0),
            all_day=True,
        )


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (datetime(2026, 5, 1, 10, 0), datetime(2026, 5, 1, 10, 0)),
        (datetime(2026, 5, 1, 11, 0), datetime(2026, 5, 1, 10, 0)),
    ],
)
def test_timed_event_rejects_end_not_after_start(start: datetime, end: datetime) -> None:
    with pytest.raises(ValidationError):
        make_event(start=start, end=end)


def test_all_day_event_rejects_end_not_after_start() -> None:
    with pytest.raises(ValidationError):
        make_event(start=date(2026, 5, 3), end=date(2026, 5, 3), all_day=True)


def test_timed_event_rejects_aware_datetime_wall_time() -> None:
    with pytest.raises(ValidationError):
        make_event(
            start=datetime(2026, 5, 1, 9, 0, tzinfo=UTC),
            end=datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
        )


def test_title_is_required() -> None:
    with pytest.raises(ValidationError):
        make_event(title="   ")


# ---------------------------------------------------------------------------
# Recurrence and attendees
# ---------------------------------------------------------------------------


def test_valid_rrule_is_accepted() -> None:
    event = make_event(recurrence="RRULE:FREQ=WEEKLY;BYDAY=MO")
    assert event.recurrence == "RRULE:FREQ=WEEKLY;BYDAY=MO"


@pytest.mark.parametrize(
    "recurrence",
    [
        "RRULE:FREQ=DAILY\nX-EVIL:1",
        "RRULE:FREQ=DAILY\r\nBYSECOND=0",
        "FREQ=DAILY",
        "RRULE:" + "A" * 600,
    ],
)
def test_invalid_recurrence_is_rejected(recurrence: str) -> None:
    with pytest.raises(ValueError):
        make_event(recurrence=recurrence)
    with pytest.raises(CalendarContractError):
        validate_recurrence(recurrence)


def test_attendees_default_empty_and_are_never_inferred() -> None:
    event = make_event(attendees=())
    assert event.attendees == ()


@pytest.mark.parametrize(
    "attendee",
    [
        "bad\r\nBcc: x@example.com",
        "no-at-sign",
        "two@@example.com",
        "name <a@example.com>",
        "a@example",
    ],
)
def test_invalid_attendee_rejected(attendee: str) -> None:
    with pytest.raises(CalendarContractError):
        validate_address(attendee)
    with pytest.raises(ValidationError):
        make_event(attendees=(attendee,))


def test_attendee_count_is_bounded() -> None:
    with pytest.raises(ValidationError):
        make_event(attendees=tuple(f"user{i}@example.com" for i in range(101)))


# ---------------------------------------------------------------------------
# Mutation, preview and availability contracts
# ---------------------------------------------------------------------------


def make_mutation(**overrides: object) -> EventMutation:
    payload: dict[str, object] = {
        "operation": "create",
        "account_id": "acct-1",
        "calendar_id": "cal-1",
        "event_fields": make_event(),
        "notify_attendees": True,
        "occurrence_scope": "single",
    }
    payload.update(overrides)
    return EventMutation.model_validate(payload)


def test_preview_digest_is_deterministic_and_changes_with_notifications() -> None:
    first = build_event_preview(BINDING, make_mutation())
    second = build_event_preview(BINDING, make_mutation())
    assert first.preview_digest == second.preview_digest
    assert len(first.preview_digest) == 64
    assert first.notify_attendees is True
    assert "1 attendee" in first.notification_consequence
    changed = build_event_preview(BINDING, make_mutation(notify_attendees=False))
    assert changed.preview_digest != first.preview_digest


def test_preview_requires_matching_binding() -> None:
    other = BINDING.model_copy(update={"calendar_id": "cal-2"})
    with pytest.raises(CalendarContractError):
        build_event_preview(other, make_mutation())


def test_update_requires_event_id_and_event_fields() -> None:
    with pytest.raises(ValidationError):
        make_mutation(operation="update", event_fields=make_event())
    with pytest.raises(ValidationError):
        make_mutation(operation="update", event_id="evt-1", event_fields=None)


def test_cancel_requires_event_id() -> None:
    with pytest.raises(ValidationError):
        EventMutation.model_validate(
            {
                "operation": "cancel",
                "account_id": "acct-1",
                "calendar_id": "cal-1",
            }
        )


def test_cancel_preview_has_no_asserted_times() -> None:
    mutation = EventMutation.model_validate(
        {
            "operation": "cancel",
            "account_id": "acct-1",
            "calendar_id": "cal-1",
            "event_id": "evt-1",
            "expected_version": "v1",
        }
    )
    preview = build_event_preview(BINDING, mutation)
    assert preview.start_utc is None
    assert preview.end_utc is None


def test_availability_query_validates_window_and_calendars() -> None:
    now = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
    query = AvailabilityQuery(
        account_id="acct-1",
        calendar_ids=("cal-1",),
        time_min=now,
        time_max=now + timedelta(hours=2),
        timezone="America/New_York",
    )
    assert query.participant_refs == ()
    with pytest.raises(ValidationError):
        AvailabilityQuery(
            account_id="acct-1",
            calendar_ids=(),
            time_min=now,
            time_max=now + timedelta(hours=2),
            timezone="America/New_York",
        )
    with pytest.raises(ValidationError):
        AvailabilityQuery(
            account_id="acct-1",
            calendar_ids=("cal-1",),
            time_min=now + timedelta(hours=2),
            time_max=now,
            timezone="America/New_York",
        )


def test_availability_snapshot_never_claims_a_lock() -> None:
    now = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
    busy = BusyInterval(start=now, end=now + timedelta(minutes=30))
    snapshot = AvailabilitySnapshot(
        busy_intervals=(busy,),
        source="google_calendar_mcp:suggest_time",
        completeness="partial",
        retrieved_at=now,
    )
    assert snapshot.claims_lock is False
    assert snapshot.completeness == "partial"
    assert snapshot.busy_intervals[0].start == now


def test_binding_role_and_ids_are_bounded() -> None:
    with pytest.raises(ValidationError):
        CalendarBinding(
            account_id="acct-1",
            calendar_id="../escape",
            display_name="Work",
            timezone="UTC",
            access_role="owner",
        )
    with pytest.raises(ValidationError):
        CalendarBinding(
            account_id="acct-1",
            calendar_id="cal-1",
            display_name="Work",
            timezone="UTC",
            access_role="owner\n",
        )


def test_all_day_event_boundary_equality_rejected_through_mutation() -> None:
    payload: dict[str, Any] = {
        "account_id": "acct-1",
        "calendar_id": "cal-1",
        "title": "Holiday",
        "start": date(2026, 5, 1),
        "end": date(2026, 5, 1),
        "timezone": "UTC",
        "all_day": True,
    }
    with pytest.raises(ValidationError):
        CalendarEvent.model_validate(payload)


def test_description_and_location_bounds() -> None:
    event = make_event(location="Room 1", description="Agenda")
    assert event.location == "Room 1"
    with pytest.raises(ValidationError):
        make_event(location="x" * 513)
    with pytest.raises(ValidationError):
        make_event(description="x" * 20_001)


def test_aware_event_dump_preserves_local_wall_time() -> None:
    dumped = make_event(fold=0).model_dump(mode="json")
    assert dumped["start"] == "2026-05-01T09:00:00"
    assert dumped["timezone"] == "America/New_York"
    assert cast(Any, dumped)["fold"] == 0
