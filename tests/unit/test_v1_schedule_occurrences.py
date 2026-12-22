"""Tests for pure schedule occurrence computation (YANTRA-001 scheduling)."""

from __future__ import annotations

from datetime import UTC, datetime, time
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from yantra.workflows.schedule import (
    Daily,
    FoldPolicy,
    GapPolicy,
    Interval,
    ScheduleDefinition,
    ScheduleValidationError,
    Weekly,
    due_occurrences,
    next_occurrence,
    occurrences_between,
)

SCHEDULE_ID = UUID("11111111-1111-4111-8111-111111111111")
OWNER_ID = UUID("22222222-2222-4222-8222-222222222222")
TENANT_ID = UUID("33333333-3333-4333-8333-333333333333")


def make_definition(
    *,
    timezone: str = "America/New_York",
    recurrence: Daily | Weekly | Interval | None = None,
    gap_policy: GapPolicy = GapPolicy.SKIP,
    fold_policy: FoldPolicy = FoldPolicy.FIRST,
    catch_up_cap: int = 3,
    catch_up_window_seconds: int = 86_400,
    enabled: bool = True,
    version: int = 1,
) -> ScheduleDefinition:
    return ScheduleDefinition(
        schedule_id=SCHEDULE_ID,
        version=version,
        owner_id=OWNER_ID,
        tenant_id=TENANT_ID,
        timezone=timezone,
        recurrence=recurrence or Daily(times=(time(9, 0),)),
        enabled=enabled,
        gap_policy=gap_policy,
        fold_policy=fold_policy,
        catch_up_cap=catch_up_cap,
        catch_up_window_seconds=catch_up_window_seconds,
        target="mail-reader@1",
    )


def test_spring_forward_gap_skip_drops_nonexistent_time() -> None:
    defn = make_definition(
        timezone="America/New_York",
        recurrence=Daily(times=(time(2, 30),)),
        gap_policy=GapPolicy.SKIP,
    )
    after = datetime(2024, 3, 9, 12, 0, tzinfo=UTC)
    occurrence = next_occurrence(defn, after)
    assert occurrence is not None
    # 2024-03-10 02:30 does not exist in New York; next is 2024-03-11 02:30 EDT.
    assert occurrence.local_time == datetime(2024, 3, 11, 2, 30)
    assert occurrence.utc == datetime(2024, 3, 11, 6, 30, tzinfo=UTC)


def test_spring_forward_gap_shift_forward_moves_to03_00() -> None:
    defn = make_definition(
        timezone="America/New_York",
        recurrence=Daily(times=(time(2, 30),)),
        gap_policy=GapPolicy.SHIFT_FORWARD,
    )
    after = datetime(2024, 3, 9, 12, 0, tzinfo=UTC)
    occurrence = next_occurrence(defn, after)
    assert occurrence is not None
    assert occurrence.local_time == datetime(2024, 3, 10, 3, 0)
    assert occurrence.utc == datetime(2024, 3, 10, 7, 0, tzinfo=UTC)
    assert occurrence.fold == 0


def test_london_spring_forward_gap_shift_forward() -> None:
    defn = make_definition(
        timezone="Europe/London",
        recurrence=Daily(times=(time(1, 30),)),
        gap_policy=GapPolicy.SHIFT_FORWARD,
    )
    after = datetime(2024, 3, 30, 12, 0, tzinfo=UTC)
    occurrence = next_occurrence(defn, after)
    assert occurrence is not None
    assert occurrence.local_time == datetime(2024, 3, 31, 2, 0)
    assert occurrence.utc == datetime(2024, 3, 31, 1, 0, tzinfo=UTC)


def test_fall_back_fold_first_second_and_both_are_distinct() -> None:
    after = datetime(2024, 11, 2, 12, 0, tzinfo=UTC)
    first = make_definition(fold_policy=FoldPolicy.FIRST, recurrence=Daily(times=(time(1, 30),)))
    second = make_definition(fold_policy=FoldPolicy.SECOND, recurrence=Daily(times=(time(1, 30),)))
    both = make_definition(fold_policy=FoldPolicy.BOTH, recurrence=Daily(times=(time(1, 30),)))

    first_occ = next_occurrence(first, after)
    second_occ = next_occurrence(second, after)
    assert first_occ is not None and second_occ is not None
    assert first_occ.local_time == datetime(2024, 11, 3, 1, 30)
    assert first_occ.fold == 0
    assert first_occ.utc == datetime(2024, 11, 3, 5, 30, tzinfo=UTC)
    assert second_occ.fold == 1
    assert second_occ.utc == datetime(2024, 11, 3, 6, 30, tzinfo=UTC)
    assert first_occ.utc < second_occ.utc
    assert first_occ.occurrence_id != second_occ.occurrence_id

    both_result = occurrences_between(
        both,
        datetime(2024, 11, 3, 0, 0, tzinfo=UTC),
        datetime(2024, 11, 3, 23, 59, tzinfo=UTC),
        10,
    )
    assert len(both_result) == 2
    assert [occ.fold for occ in both_result] == [0, 1]
    assert [occ.utc for occ in both_result] == [
        datetime(2024, 11, 3, 5, 30, tzinfo=UTC),
        datetime(2024, 11, 3, 6, 30, tzinfo=UTC),
    ]
    assert len({occ.occurrence_id for occ in both_result}) == 2


def test_london_fall_back_both() -> None:
    defn = make_definition(
        timezone="Europe/London",
        recurrence=Daily(times=(time(1, 30),)),
        fold_policy=FoldPolicy.BOTH,
    )
    result = occurrences_between(
        defn,
        datetime(2024, 10, 27, 0, 0, tzinfo=UTC),
        datetime(2024, 10, 27, 23, 59, tzinfo=UTC),
        10,
    )
    assert len(result) == 2
    assert [occ.utc for occ in result] == [
        datetime(2024, 10, 27, 0, 30, tzinfo=UTC),
        datetime(2024, 10, 27, 1, 30, tzinfo=UTC),
    ]


def test_occurrence_id_is_stable_and_version_sensitive() -> None:
    after = datetime(2024, 5, 1, 0, 0, tzinfo=UTC)
    defn_v1 = make_definition(version=1)
    defn_v2 = make_definition(version=2)
    occ_a = next_occurrence(defn_v1, after)
    occ_b = next_occurrence(defn_v1, after)
    occ_v2 = next_occurrence(defn_v2, after)
    assert occ_a is not None and occ_b is not None and occ_v2 is not None
    assert occ_a.occurrence_id == occ_b.occurrence_id
    assert len(occ_a.occurrence_id) == 64
    assert occ_a.occurrence_id != occ_v2.occurrence_id
    assert occ_a.utc == occ_v2.utc


def test_restart_after_ten_missed_runs_at_most_three_and_reports_rest() -> None:
    defn = make_definition(
        recurrence=Daily(times=(time(9, 0),)),
        catch_up_cap=3,
        catch_up_window_seconds=7 * 24 * 60 * 60,
        timezone="UTC",
    )
    # 10 daily occurrences from May 1 .. May 10; last evaluated just before first.
    last_evaluated = datetime(2024, 5, 1, 8, 59, tzinfo=UTC)
    now = datetime(2024, 5, 10, 9, 30, tzinfo=UTC)
    result = due_occurrences(defn, last_evaluated, now)
    assert len(result.run) == 3
    assert len(result.missed) == 7
    assert [occ.local_time.day for occ in result.run] == [8, 9, 10]
    assert [occ.local_time.day for occ in result.missed] == [1, 2, 3, 4, 5, 6, 7]
    run_ids = {occ.occurrence_id for occ in result.run}
    missed_ids = {occ.occurrence_id for occ in result.missed}
    assert run_ids.isdisjoint(missed_ids)


def test_outside_catch_up_window_everything_is_missed() -> None:
    defn = make_definition(
        recurrence=Daily(times=(time(9, 0),)),
        catch_up_window_seconds=60,
        timezone="UTC",
    )
    last_evaluated = datetime(2024, 5, 1, 8, 59, tzinfo=UTC)
    now = datetime(2024, 5, 3, 10, 0, tzinfo=UTC)
    result = due_occurrences(defn, last_evaluated, now)
    assert result.run == ()
    assert len(result.missed) == 3
    assert [occ.local_time.day for occ in result.missed] == [1, 2, 3]


def test_catch_up_cap_zero_runs_nothing() -> None:
    defn = make_definition(
        recurrence=Daily(times=(time(9, 0),)),
        catch_up_cap=0,
        timezone="UTC",
    )
    result = due_occurrences(
        defn,
        datetime(2024, 5, 1, 8, 0, tzinfo=UTC),
        datetime(2024, 5, 1, 10, 0, tzinfo=UTC),
    )
    assert result.run == ()
    assert len(result.missed) == 1


def test_disabled_schedule_yields_nothing() -> None:
    defn = make_definition(enabled=False, timezone="UTC")
    assert next_occurrence(defn, datetime(2024, 5, 1, 0, 0, tzinfo=UTC)) is None
    assert (
        occurrences_between(
            defn,
            datetime(2024, 5, 1, 0, 0, tzinfo=UTC),
            datetime(2024, 5, 5, 0, 0, tzinfo=UTC),
            10,
        )
        == ()
    )
    result = due_occurrences(
        defn,
        datetime(2024, 5, 1, 0, 0, tzinfo=UTC),
        datetime(2024, 5, 5, 0, 0, tzinfo=UTC),
    )
    assert result.run == ()
    assert result.missed == ()


def test_naive_datetime_inputs_raise() -> None:
    defn = make_definition(timezone="UTC")
    naive = datetime(2024, 5, 1, 0, 0)
    with pytest.raises(ScheduleValidationError):
        next_occurrence(defn, naive)
    with pytest.raises(ScheduleValidationError):
        occurrences_between(defn, naive, datetime(2024, 5, 2, tzinfo=UTC), 10)
    with pytest.raises(ScheduleValidationError):
        due_occurrences(defn, naive, datetime(2024, 5, 2, tzinfo=UTC))


def test_non_utc_aware_datetime_inputs_raise() -> None:
    defn = make_definition(timezone="UTC")
    offset = datetime(2024, 5, 1, 2, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    with pytest.raises(ScheduleValidationError):
        next_occurrence(defn, offset)


def test_unknown_timezone_rejected() -> None:
    with pytest.raises(ScheduleValidationError):
        make_definition(timezone="Mars/Olympus_Mons")
    with pytest.raises(ScheduleValidationError):
        make_definition(timezone="localtime")
    with pytest.raises(ScheduleValidationError):
        make_definition(timezone="/etc/localtime")


def test_interval_recurrence() -> None:
    defn = make_definition(
        timezone="UTC",
        recurrence=Interval(
            every_minutes=15,
            anchor_local=datetime(2024, 5, 1, 9, 0),
        ),
    )
    after = datetime(2024, 5, 1, 9, 0, tzinfo=UTC)
    occurrence = next_occurrence(defn, after)
    assert occurrence is not None
    assert occurrence.utc == datetime(2024, 5, 1, 9, 15, tzinfo=UTC)
    window = occurrences_between(
        defn,
        datetime(2024, 5, 1, 9, 0, tzinfo=UTC),
        datetime(2024, 5, 1, 10, 0, tzinfo=UTC),
        100,
    )
    assert [occ.utc.minute for occ in window] == [0, 15, 30, 45, 0]
    assert len(window) == 5


def test_weekly_recurrence() -> None:
    defn = make_definition(
        timezone="UTC",
        recurrence=Weekly(weekdays=frozenset({1, 3}), times=(time(8, 0),)),
    )
    after = datetime(2024, 5, 6, 0, 0, tzinfo=UTC)  # Monday
    occurrence = next_occurrence(defn, after)
    assert occurrence is not None
    assert occurrence.utc == datetime(2024, 5, 6, 8, 0, tzinfo=UTC)
    weekly = occurrences_between(
        defn,
        datetime(2024, 5, 6, 0, 0, tzinfo=UTC),
        datetime(2024, 5, 15, 23, 59, tzinfo=UTC),
        10,
    )
    assert [occ.utc.day for occ in weekly] == [6, 8, 13, 15]


def test_occurrences_between_is_limited_and_bounded() -> None:
    defn = make_definition(
        timezone="UTC",
        recurrence=Daily(times=(time(9, 0),)),
    )
    result = occurrences_between(
        defn,
        datetime(2024, 5, 1, 0, 0, tzinfo=UTC),
        datetime(2024, 5, 31, 23, 59, tzinfo=UTC),
        5,
    )
    assert len(result) == 5
    with pytest.raises(ScheduleValidationError):
        occurrences_between(
            defn,
            datetime(2024, 5, 1, 0, 0, tzinfo=UTC),
            datetime(2024, 5, 31, 23, 59, tzinfo=UTC),
            1001,
        )


def test_definition_validation_bounds() -> None:
    with pytest.raises(ValidationError):
        Daily(times=())
    with pytest.raises(ValidationError):
        Daily(times=(time(10, 0), time(9, 0)))
    with pytest.raises(ValidationError):
        Weekly(weekdays=frozenset({0}), times=(time(9, 0),))
    with pytest.raises(ValidationError):
        Interval(every_minutes=1, anchor_local=datetime(2024, 1, 1, 0, 0))
    with pytest.raises(ValidationError):
        make_definition(catch_up_cap=4)
    with pytest.raises(ValidationError):
        make_definition(version=0)
    with pytest.raises(ValidationError):
        ScheduleDefinition(
            schedule_id=SCHEDULE_ID,
            version=1,
            owner_id=OWNER_ID,
            tenant_id=TENANT_ID,
            timezone="UTC",
            recurrence=Daily(times=(time(9, 0),)),
            target="not-pinned",
        )
