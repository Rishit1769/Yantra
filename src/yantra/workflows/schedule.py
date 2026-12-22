"""Pure, bounded schedule occurrence computation.

This module contains no I/O, storage or timer handling. It validates immutable
schedule definitions, resolves local wall times across daylight-saving gaps and
folds, and derives deterministic occurrence identities so a durable scheduler
can atomically claim unique firings.

All public functions accept timezone-aware UTC datetimes and raise
:class:`ScheduleValidationError` for invalid input. Messages are generic and
never echo user content.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import Annotated, Final, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator

from yantra.core.errors import YantraError

#: Bounded limits from the approved scheduling contract (§15.3, §15.6).
MAX_TIMES_PER_DAY: Final = 24
MIN_INTERVAL_MINUTES: Final = 5
MAX_INTERVAL_MINUTES: Final = 10_080
MAX_CATCH_UP_CAP: Final = 3
MAX_CATCH_UP_WINDOW_SECONDS: Final = 7 * 24 * 60 * 60
MAX_OCCURRENCE_LIMIT: Final = 1000
MAX_DUE_SCAN: Final = 5000

_ZONE_PATTERN: Final = re.compile(r"^[A-Za-z][A-Za-z0-9_+\-]*(?:/[A-Za-z0-9_+\-]+)*$")
_TARGET_PATTERN: Final = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}@[1-9][0-9]{0,5}$")
_OCCURRENCE_ID_PATTERN: Final = re.compile(r"^[0-9a-f]{64}$")

Fold = Literal[0, 1]


class ScheduleValidationError(YantraError):
    """A schedule definition or occurrence query violates the contract."""

    code = "schedule_validation_error"


class OverlapPolicy(StrEnum):
    """Behavior when a prior occurrence is still running."""

    NO_OVERLAP = "no_overlap"
    SKIP = "skip"
    DEFER = "defer"


class GapPolicy(StrEnum):
    """Behavior for local wall times that do not exist during a DST gap."""

    SKIP = "skip"
    SHIFT_FORWARD = "shift_forward"


class FoldPolicy(StrEnum):
    """Behavior for local wall times repeated during a DST fold."""

    FIRST = "first"
    SECOND = "second"
    BOTH = "both"


def _validate_timezone_name(value: str) -> str:
    if len(value) > 64 or not _ZONE_PATTERN.fullmatch(value):
        raise ScheduleValidationError("invalid timezone name")
    if value.lower() in {"localtime", "posixrules"}:
        raise ScheduleValidationError("invalid timezone name")
    if any(part in {"localtime", "posixrules", "..", "."} for part in value.split("/")):
        raise ScheduleValidationError("invalid timezone name")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ScheduleValidationError("unknown timezone") from exc
    return value


def _validate_times(values: tuple[time, ...]) -> tuple[time, ...]:
    if not (1 <= len(values) <= MAX_TIMES_PER_DAY):
        raise ValueError("times must contain 1 to 24 entries")
    for value in values:
        if value.tzinfo is not None:
            raise ValueError("times must be naive local wall times")
    if tuple(sorted(set(values))) != values:
        raise ValueError("times must be unique and sorted")
    return values


def _validate_naive_required(value: datetime, label: str) -> datetime:
    if value.tzinfo is not None or value.utcoffset() is not None:
        raise ValueError(f"{label} must be a naive local time")
    return value


def _require_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ScheduleValidationError(f"{label} must be timezone-aware UTC")
    if value.utcoffset() != timedelta(0):
        raise ScheduleValidationError(f"{label} must be UTC")
    return value.astimezone(UTC)


class Daily(BaseModel):
    """Daily local wall-clock times."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["daily"] = "daily"
    times: Annotated[tuple[time, ...], Field(min_length=1, max_length=MAX_TIMES_PER_DAY)]

    @field_validator("times")
    @classmethod
    def _times_are_valid(cls, value: tuple[time, ...]) -> tuple[time, ...]:
        return _validate_times(value)


class Weekly(BaseModel):
    """Weekly local wall-clock times on ISO weekdays (1=Monday .. 7=Sunday)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["weekly"] = "weekly"
    weekdays: Annotated[frozenset[int], Field(min_length=1, max_length=7)]
    times: Annotated[tuple[time, ...], Field(min_length=1, max_length=MAX_TIMES_PER_DAY)]

    @field_validator("weekdays")
    @classmethod
    def _weekdays_are_valid(cls, value: frozenset[int]) -> frozenset[int]:
        if any(day < 1 or day > 7 for day in value):
            raise ValueError("weekdays must be between 1 and 7")
        return value

    @field_validator("times")
    @classmethod
    def _times_are_valid(cls, value: tuple[time, ...]) -> tuple[time, ...]:
        return _validate_times(value)


class Interval(BaseModel):
    """Fixed local interval anchored to a naive local datetime."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["interval"] = "interval"
    every_minutes: int = Field(ge=MIN_INTERVAL_MINUTES, le=MAX_INTERVAL_MINUTES)
    anchor_local: datetime

    @field_validator("anchor_local")
    @classmethod
    def _anchor_is_naive(cls, value: datetime) -> datetime:
        return _validate_naive_required(value, "anchor_local")


Recurrence = Daily | Weekly | Interval


class ScheduleDefinition(BaseModel):
    """Immutable schedule definition pinned to a versioned target."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schedule_id: UUID
    version: int = Field(ge=1)
    owner_id: UUID
    tenant_id: UUID
    timezone: str
    recurrence: Recurrence
    enabled: bool = True
    overlap: OverlapPolicy = OverlapPolicy.NO_OVERLAP
    gap_policy: GapPolicy = GapPolicy.SKIP
    fold_policy: FoldPolicy = FoldPolicy.FIRST
    catch_up_cap: int = Field(default=MAX_CATCH_UP_CAP, ge=0, le=MAX_CATCH_UP_CAP)
    catch_up_window_seconds: int = Field(
        default=86_400,
        ge=1,
        le=MAX_CATCH_UP_WINDOW_SECONDS,
    )
    target: str

    @field_validator("timezone")
    @classmethod
    def _timezone_is_known(cls, value: str) -> str:
        return _validate_timezone_name(value)

    @field_validator("target")
    @classmethod
    def _target_is_pinned_ref(cls, value: str) -> str:
        if not _TARGET_PATTERN.fullmatch(value):
            raise ValueError("target must be a pinned name@version reference")
        return value


class Occurrence(BaseModel):
    """One resolved occurrence with a deterministic identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schedule_id: UUID
    schedule_version: int = Field(ge=1)
    local_time: datetime
    fold: Fold
    utc: datetime
    occurrence_id: str

    @field_validator("local_time")
    @classmethod
    def _local_is_naive(cls, value: datetime) -> datetime:
        return _validate_naive_required(value, "local_time")

    @field_validator("utc")
    @classmethod
    def _utc_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise ValueError("utc must be timezone-aware UTC")
        return value.astimezone(UTC)

    @field_validator("occurrence_id")
    @classmethod
    def _id_is_digest(cls, value: str) -> str:
        if not _OCCURRENCE_ID_PATTERN.fullmatch(value):
            raise ValueError("occurrence_id must be a sha256 hex digest")
        return value


class DueResult(BaseModel):
    """Bounded classification of due occurrences into runnable and missed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run: tuple[Occurrence, ...]
    missed: tuple[Occurrence, ...]


def _resolve_local(
    tz: ZoneInfo,
    local: datetime,
    gap_policy: GapPolicy,
    fold_policy: FoldPolicy,
) -> tuple[tuple[datetime, Fold, datetime], ...]:
    """Resolve a naive local wall time into zero, one or two UTC instants."""
    candidate0 = local.replace(tzinfo=tz, fold=0)
    candidate1 = local.replace(tzinfo=tz, fold=1)
    utc0 = candidate0.astimezone(UTC)
    utc1 = candidate1.astimezone(UTC)
    roundtrip0 = utc0.astimezone(tz).replace(tzinfo=None)
    if roundtrip0 != local:
        # Nonexistent local wall time within a DST gap.
        if gap_policy is GapPolicy.SKIP:
            return ()
        # Shift forward to the first valid instant after the gap.
        lo_utc = min(utc0, utc1)
        hi_utc = max(utc0, utc1)
        lo_seconds = int(lo_utc.timestamp())
        hi_seconds = int(hi_utc.timestamp())
        while lo_seconds < hi_seconds:
            mid_seconds = (lo_seconds + hi_seconds) // 2
            mid_utc = datetime.fromtimestamp(mid_seconds, UTC)
            mid_local = mid_utc.astimezone(tz).replace(tzinfo=None)
            if mid_local >= local:
                hi_seconds = mid_seconds
            else:
                lo_seconds = mid_seconds + 1
        shifted_utc = datetime.fromtimestamp(lo_seconds, UTC)
        shifted_aware = shifted_utc.astimezone(tz)
        shifted_local = shifted_aware.replace(tzinfo=None)
        shifted_fold: Fold = 0 if shifted_aware.fold == 0 else 1
        return ((shifted_local, shifted_fold, shifted_utc),)
    if utc0 == utc1:
        return ((local, 0, utc0),)
    first: tuple[datetime, Fold, datetime] = (local, 0, utc0)
    second: tuple[datetime, Fold, datetime] = (local, 1, utc1)
    if fold_policy is FoldPolicy.FIRST:
        return (first,)
    if fold_policy is FoldPolicy.SECOND:
        return (second,)
    return (first, second)


def _build_occurrence(
    defn: ScheduleDefinition,
    local: datetime,
    fold: Fold,
    utc: datetime,
) -> Occurrence:
    utc_norm = utc.astimezone(UTC)
    local_iso = local.isoformat()
    utc_iso = utc_norm.isoformat()
    payload = {
        "schedule_id": str(defn.schedule_id),
        "version": defn.version,
        "local": local_iso,
        "fold": fold,
        "utc": utc_iso,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    occurrence_id = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return Occurrence(
        schedule_id=defn.schedule_id,
        schedule_version=defn.version,
        local_time=local,
        fold=fold,
        utc=utc_norm,
        occurrence_id=occurrence_id,
    )


def _iter_occurrences(
    defn: ScheduleDefinition,
    after_utc: datetime,
    until_utc: datetime,
) -> Iterator[Occurrence]:
    tz = ZoneInfo(defn.timezone)
    recurrence = defn.recurrence
    if isinstance(recurrence, (Daily, Weekly)):
        start_day = after_utc.astimezone(tz).date() - timedelta(days=1)
        end_day = until_utc.astimezone(tz).date() + timedelta(days=1)
        weekdays: frozenset[int] | None = None
        if isinstance(recurrence, Weekly):
            weekdays = recurrence.weekdays
        times = recurrence.times
        day: date = start_day
        while day <= end_day:
            if weekdays is None or day.isoweekday() in weekdays:
                day_candidates: list[Occurrence] = []
                for wall_time in times:
                    local = datetime.combine(day, wall_time)
                    for actual_local, fold, utc in _resolve_local(
                        tz, local, defn.gap_policy, defn.fold_policy
                    ):
                        if after_utc < utc <= until_utc:
                            day_candidates.append(_build_occurrence(defn, actual_local, fold, utc))
                day_candidates.sort(key=lambda item: (item.utc, item.fold, item.local_time))
                yield from day_candidates
            day += timedelta(days=1)
        return
    anchor = recurrence.anchor_local
    every_minutes = recurrence.every_minutes
    step_minutes = every_minutes
    start_local = after_utc.astimezone(tz).replace(tzinfo=None)
    end_local = until_utc.astimezone(tz).replace(tzinfo=None) + timedelta(days=1)
    delta = start_local - anchor
    if delta <= timedelta(0):
        index = 0
    else:
        elapsed_intervals = int(delta.total_seconds() // (step_minutes * 60))
        index = max(0, elapsed_intervals - 300)
    while True:
        local = anchor + timedelta(minutes=step_minutes * index)
        if local > end_local:
            break
        for actual_local, fold, utc in _resolve_local(tz, local, defn.gap_policy, defn.fold_policy):
            if after_utc < utc <= until_utc:
                yield _build_occurrence(defn, actual_local, fold, utc)
        index += 1


def _collect(
    defn: ScheduleDefinition,
    after_utc: datetime,
    until_utc: datetime,
    *,
    max_raw: int,
    limit: int | None,
) -> tuple[Occurrence, ...]:
    raw: list[Occurrence] = []
    for occurrence in _iter_occurrences(defn, after_utc, until_utc):
        raw.append(occurrence)
        if len(raw) >= max_raw:
            break
    seen: set[str] = set()
    unique: list[Occurrence] = []
    for occurrence in sorted(raw, key=lambda item: (item.utc, item.fold, item.local_time)):
        if occurrence.occurrence_id in seen:
            continue
        seen.add(occurrence.occurrence_id)
        unique.append(occurrence)
        if limit is not None and len(unique) >= limit:
            break
    return tuple(unique)


def next_occurrence(defn: ScheduleDefinition, after_utc: datetime) -> Occurrence | None:
    """Return the first occurrence strictly after ``after_utc``, or ``None``."""
    after = _require_utc(after_utc, "after_utc")
    if not defn.enabled:
        return None
    found = _collect(
        defn,
        after,
        after + timedelta(days=16),
        max_raw=64,
        limit=1,
    )
    return found[0] if found else None


def occurrences_between(
    defn: ScheduleDefinition,
    start_utc: datetime,
    end_utc: datetime,
    limit: int = MAX_OCCURRENCE_LIMIT,
) -> tuple[Occurrence, ...]:
    """Return bounded occurrences in the inclusive UTC interval ``[start, end]``."""
    start = _require_utc(start_utc, "start_utc")
    end = _require_utc(end_utc, "end_utc")
    if not (1 <= limit <= 1000):
        raise ScheduleValidationError("limit must be between 1 and 1000")
    if not defn.enabled or end < start:
        return ()
    inclusive_after = start - timedelta(microseconds=1)
    return _collect(
        defn,
        inclusive_after,
        end,
        max_raw=limit + 64,
        limit=limit,
    )


def due_occurrences(
    defn: ScheduleDefinition,
    last_evaluated_utc: datetime,
    now_utc: datetime,
) -> DueResult:
    """Classify due occurrences into bounded runnable and missed sets.

    Occurrences in ``(last_evaluated_utc, now_utc]`` that fall inside the
    catch-up window are eligible; at most the most recent ``catch_up_cap`` of
    them are returned in ``run``. All other due occurrences are reported in
    ``missed`` so a missed firing never implies success.
    """
    last_evaluated = _require_utc(last_evaluated_utc, "last_evaluated_utc")
    now = _require_utc(now_utc, "now_utc")
    if not defn.enabled or now <= last_evaluated:
        return DueResult(run=(), missed=())
    due = _collect(
        defn,
        last_evaluated,
        now,
        max_raw=MAX_DUE_SCAN,
        limit=None,
    )
    if not due:
        return DueResult(run=(), missed=())
    cutoff = now - timedelta(seconds=defn.catch_up_window_seconds)
    eligible = [occurrence for occurrence in due if occurrence.utc >= cutoff]
    cap = defn.catch_up_cap
    if cap == 0 or not eligible:
        return DueResult(run=(), missed=due)
    run = tuple(eligible[-cap:])
    run_ids = {occurrence.occurrence_id for occurrence in run}
    missed = tuple(occurrence for occurrence in due if occurrence.occurrence_id not in run_ids)
    return DueResult(run=run, missed=missed)
