"""Unified calendar contract shared by Google Calendar MCP and Microsoft Graph.

Implements the normalized contract of dream_build.md §20.1–20.5. All-day
events use local date boundaries (end exclusive), never an assumed midnight UTC
instant. Timed events carry naive local wall times with an explicit IANA
timezone and are resolved through ``zoneinfo``; nonexistent (daylight-saving
gap) or ambiguous (fold) local times raise
:class:`CalendarTimeAmbiguityError` unless the caller states an explicit
``fold`` / ``gap_resolution``. Free/busy snapshots are best-effort and never a
lock on availability. Participant addresses are validated emails and are never
inferred.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Any, Final, Literal, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_TITLE_LENGTH: Final = 998
MAX_RECURRENCE_LENGTH: Final = 512
MAX_ATTENDEES: Final = 100
MAX_ADDRESS_LENGTH: Final = 254
MAX_IDENTIFIER_LENGTH: Final = 512
MAX_LOCATION_LENGTH: Final = 512
MAX_DESCRIPTION_LENGTH: Final = 20_000
MAX_POLICY_LENGTH: Final = 128
MAX_CALENDARS_PER_QUERY: Final = 50

_HARD_FORBIDDEN: Final = ("\r", "\n", "\x00")
_CONTROL_PATTERN: Final = re.compile(r"[\x00-\x1f\x7f]")
_IDENTIFIER_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._=+:@/-]{0,511}$")
_LOCAL_PART_PATTERN: Final = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*$"
)
_DOMAIN_LABEL_PATTERN: Final = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_SHA256_PATTERN: Final = re.compile(r"^[0-9a-f]{64}$")
_TIMEZONE_PATTERN: Final = re.compile(r"^[A-Za-z0-9_+./-]{1,64}$")


class CalendarContractError(ValueError):
    """Raised when normalized calendar input violates the bounded contract."""


class CalendarTimeAmbiguityError(Exception):
    """A local wall time is nonexistent (DST gap) or ambiguous without resolution.

    Deliberately not a ``ValueError`` so pydantic model validators propagate it
    directly instead of wrapping it in ``ValidationError``.
    """


def validate_timezone(value: str) -> str:
    """Validate an IANA timezone name against the installed zoneinfo database."""

    if (
        not value
        or not _TIMEZONE_PATTERN.fullmatch(value)
        or any(marker in value for marker in _HARD_FORBIDDEN)
    ):
        raise CalendarContractError("timezone must be a bounded IANA timezone name")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise CalendarContractError("timezone is not a known IANA timezone") from exc
    return value


def validate_identifier(value: str, *, label: str = "identifier") -> str:
    """Validate a bounded provider/account identifier without URL-unsafe text."""

    if (
        not value
        or len(value) > MAX_IDENTIFIER_LENGTH
        or value in {".", ".."}
        or not _IDENTIFIER_PATTERN.fullmatch(value)
    ):
        raise CalendarContractError(f"{label} is not a bounded safe identifier")
    return value


def validate_address(value: str) -> str:
    """Validate a single bare participant email address; never accept CR/LF."""

    if not value or len(value) > MAX_ADDRESS_LENGTH:
        raise CalendarContractError("address must be non-empty and bounded")
    if any(marker in value for marker in _HARD_FORBIDDEN) or _CONTROL_PATTERN.search(value):
        raise CalendarContractError("address contains forbidden control characters")
    if any(character.isspace() for character in value):
        raise CalendarContractError("address contains whitespace")
    if any(character in value for character in '<>(),;:"[]\\'):
        raise CalendarContractError("address must be a bare address without delimiters")
    if value.count("@") != 1:
        raise CalendarContractError("address must contain exactly one @")
    local, domain = value.split("@", 1)
    if not local or len(local) > 64 or not _LOCAL_PART_PATTERN.fullmatch(local):
        raise CalendarContractError("address local part is invalid")
    labels = domain.split(".")
    if len(labels) < 2 or any(not _DOMAIN_LABEL_PATTERN.fullmatch(label) for label in labels):
        raise CalendarContractError("address domain is invalid")
    return value


def validate_recurrence(value: str) -> str:
    """Validate an explicit bounded RRULE string (never inferred or expanded)."""

    if len(value) > MAX_RECURRENCE_LENGTH:
        raise CalendarContractError(f"recurrence exceeds {MAX_RECURRENCE_LENGTH} characters")
    if any(marker in value for marker in _HARD_FORBIDDEN):
        raise CalendarContractError("recurrence must not contain CR, LF or NUL")
    if not value.startswith("RRULE:"):
        raise CalendarContractError("recurrence must be an explicit RRULE: string")
    return value


def _validate_text(
    value: str | None,
    *,
    label: str,
    max_length: int,
    allow_empty: bool = True,
) -> str | None:
    if value is None:
        return None
    if not allow_empty and not value.strip():
        raise CalendarContractError(f"{label} must not be empty")
    if len(value) > max_length:
        raise CalendarContractError(f"{label} exceeds {max_length} characters")
    if "\x00" in value:
        raise CalendarContractError(f"{label} must not contain NUL")
    return value


def _validate_identifier_list(
    value: tuple[str, ...], *, label: str, max_count: int
) -> tuple[str, ...]:
    if len(value) > max_count:
        raise CalendarContractError(f"{label} exceeds {max_count} entries")
    for entry in value:
        validate_identifier(entry, label=label)
    return value


class CalendarBinding(BaseModel):
    """Explicit account/calendar/timezone/access-role identity; never a default guess."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    account_id: str
    calendar_id: str
    display_name: str
    timezone: str
    access_role: str

    @field_validator("account_id")
    @classmethod
    def _check_account_id(cls, value: str) -> str:
        return validate_identifier(value, label="account_id")

    @field_validator("calendar_id")
    @classmethod
    def _check_calendar_id(cls, value: str) -> str:
        return validate_identifier(value, label="calendar_id")

    @field_validator("display_name")
    @classmethod
    def _check_display_name(cls, value: str) -> str:
        cleaned = _validate_text(value, label="display_name", max_length=256, allow_empty=False)
        assert cleaned is not None
        return cleaned

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        return validate_timezone(value)

    @field_validator("access_role")
    @classmethod
    def _check_access_role(cls, value: str) -> str:
        if not value.strip() or len(value) > 64 or _CONTROL_PATTERN.search(value):
            raise CalendarContractError("access_role must be a bounded non-empty value")
        return value


@dataclass(frozen=True, slots=True)
class ResolvedTimes:
    """Resolved event boundaries; all-day events have no UTC instant."""

    all_day: bool
    start_local: str
    end_local: str
    start_utc: datetime | None
    end_utc: datetime | None


def _resolve_wall_time(
    naive: datetime,
    tz: ZoneInfo,
    timezone_name: str,
    *,
    fold: int | None,
    gap_resolution: Literal["shift_forward", "shift_backward"] | None,
    label: str,
) -> datetime:
    """Resolve a naive local wall time, refusing unresolved DST ambiguity."""

    if naive.tzinfo is not None:
        raise CalendarContractError(f"{label} must be a naive local wall time")
    if fold is not None and fold not in (0, 1):
        raise CalendarContractError("fold must be 0 or 1")

    aware0 = naive.replace(tzinfo=tz, fold=0)
    aware1 = naive.replace(tzinfo=tz, fold=1)
    offset0 = aware0.utcoffset()
    offset1 = aware1.utcoffset()
    if offset0 == offset1:
        return aware0

    back0 = aware0.astimezone(UTC).astimezone(tz)
    back1 = aware1.astimezone(UTC).astimezone(tz)
    valid0 = back0.replace(tzinfo=None) == naive and back0.fold == 0
    valid1 = back1.replace(tzinfo=None) == naive and back1.fold == 1

    if valid0 and valid1:
        if fold is None:
            raise CalendarTimeAmbiguityError(
                f"{label} is ambiguous in {timezone_name}; supply an explicit fold"
            )
        chosen = aware0 if fold == 0 else aware1
        return chosen.astimezone(UTC).astimezone(tz)
    if not valid0 and not valid1:
        if gap_resolution is None:
            raise CalendarTimeAmbiguityError(
                f"{label} does not exist in {timezone_name}; supply a gap_resolution"
            )
        chosen = aware0 if gap_resolution == "shift_forward" else aware1
        return chosen.astimezone(UTC).astimezone(tz)
    # One interpretation round-trips cleanly; use it.
    return (aware0 if valid0 else aware1).astimezone(UTC).astimezone(tz)


def resolve_local_datetime(
    naive: datetime,
    timezone: str,
    *,
    fold: int | None = None,
    gap_resolution: Literal["shift_forward", "shift_backward"] | None = None,
    label: str = "time",
) -> datetime:
    """Resolve a bounded naive local time in an IANA timezone."""

    tz_name = validate_timezone(timezone)
    if naive.tzinfo is not None:
        raise CalendarContractError(f"{label} must be a naive local datetime")
    aware = _resolve_wall_time(
        naive,
        ZoneInfo(tz_name),
        tz_name,
        fold=fold,
        gap_resolution=gap_resolution,
        label=label,
    )
    return aware


def _is_date_only(value: object) -> bool:
    return isinstance(value, date) and not isinstance(value, datetime)


class CalendarEvent(BaseModel):
    """Normalized calendar event retaining provider id/version and timezone semantics."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    account_id: str
    calendar_id: str
    provider_event_id: str | None = None
    version: str | None = None
    title: str
    start: date | datetime
    end: date | datetime
    timezone: str
    all_day: bool
    location: str | None = None
    description: str | None = None
    attendees: tuple[str, ...] = ()
    recurrence: str | None = None
    response_status: str | None = None
    notification_policy: str = "none"
    fold: int | None = None
    gap_resolution: Literal["shift_forward", "shift_backward"] | None = None

    @field_validator("account_id")
    @classmethod
    def _check_account_id(cls, value: str) -> str:
        return validate_identifier(value, label="account_id")

    @field_validator("calendar_id")
    @classmethod
    def _check_calendar_id(cls, value: str) -> str:
        return validate_identifier(value, label="calendar_id")

    @field_validator("provider_event_id", "version")
    @classmethod
    def _check_optional_id(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        label = str(getattr(info, "field_name", "identifier"))
        return validate_identifier(value, label=label)

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str) -> str:
        if not value.strip():
            raise CalendarContractError("title is required")
        cleaned = _validate_text(value, label="title", max_length=MAX_TITLE_LENGTH)
        assert cleaned is not None
        return cleaned

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        return validate_timezone(value)

    @field_validator("location")
    @classmethod
    def _check_location(cls, value: str | None) -> str | None:
        return _validate_text(value, label="location", max_length=MAX_LOCATION_LENGTH)

    @field_validator("description")
    @classmethod
    def _check_description(cls, value: str | None) -> str | None:
        return _validate_text(value, label="description", max_length=MAX_DESCRIPTION_LENGTH)

    @field_validator("attendees")
    @classmethod
    def _check_attendees(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > MAX_ATTENDEES:
            raise CalendarContractError(f"attendees exceed {MAX_ATTENDEES} entries")
        for address in value:
            validate_address(address)
        return value

    @field_validator("recurrence")
    @classmethod
    def _check_recurrence(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_recurrence(value)

    @field_validator("response_status")
    @classmethod
    def _check_response_status(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip() or len(value) > 64 or _CONTROL_PATTERN.search(value):
            raise CalendarContractError("response_status must be bounded")
        return value

    @field_validator("notification_policy")
    @classmethod
    def _check_notification_policy(cls, value: str) -> str:
        if not value.strip() or len(value) > MAX_POLICY_LENGTH or _CONTROL_PATTERN.search(value):
            raise CalendarContractError("notification_policy must be bounded")
        return value

    @model_validator(mode="after")
    def _check_event_contract(self) -> CalendarEvent:
        if self.all_day:
            if not _is_date_only(self.start) or not _is_date_only(self.end):
                raise CalendarContractError(
                    "all-day events require date boundaries (not datetimes)"
                )
            start_date = cast(date, self.start)
            end_date = cast(date, self.end)
            if end_date <= start_date:
                raise CalendarContractError("end must be after start (exclusive)")
        else:
            if not isinstance(self.start, datetime) or not isinstance(self.end, datetime):
                raise CalendarContractError("timed events require local datetime boundaries")
            if self.start.tzinfo is not None or self.end.tzinfo is not None:
                raise CalendarContractError(
                    "timed events use naive local wall times plus an explicit timezone"
                )
            if self.fold is not None and self.fold not in (0, 1):
                raise CalendarContractError("fold must be 0 or 1")
            start_aware = resolve_local_datetime(
                self.start,
                self.timezone,
                fold=self.fold,
                gap_resolution=self.gap_resolution,
                label="start",
            )
            end_aware = resolve_local_datetime(
                self.end,
                self.timezone,
                fold=self.fold,
                gap_resolution=self.gap_resolution,
                label="end",
            )
            if end_aware.astimezone(UTC) <= start_aware.astimezone(UTC):
                raise CalendarContractError("end must be after start")
        return self


def resolve_event_times(event: CalendarEvent) -> ResolvedTimes:
    """Resolve event boundaries into local and UTC representations."""

    if event.all_day:
        if not _is_date_only(event.start) or not _is_date_only(event.end):
            raise CalendarContractError("all-day events require date boundaries")
        start_date = cast(date, event.start)
        end_date = cast(date, event.end)
        return ResolvedTimes(
            all_day=True,
            start_local=start_date.isoformat(),
            end_local=end_date.isoformat(),
            start_utc=None,
            end_utc=None,
        )
    assert isinstance(event.start, datetime) and isinstance(event.end, datetime)
    start_aware = resolve_local_datetime(
        event.start,
        event.timezone,
        fold=event.fold,
        gap_resolution=event.gap_resolution,
        label="start",
    )
    end_aware = resolve_local_datetime(
        event.end,
        event.timezone,
        fold=event.fold,
        gap_resolution=event.gap_resolution,
        label="end",
    )
    return ResolvedTimes(
        all_day=False,
        start_local=start_aware.isoformat(),
        end_local=end_aware.isoformat(),
        start_utc=start_aware.astimezone(UTC),
        end_utc=end_aware.astimezone(UTC),
    )


Operation = Literal["create", "update", "cancel"]
OccurrenceScope = Literal["single", "series", "following"]


class EventMutation(BaseModel):
    """One explicit calendar write request; never expands or infers scope."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation: Operation
    account_id: str
    calendar_id: str
    event_id: str | None = None
    expected_version: str | None = None
    event_fields: CalendarEvent | None = None
    occurrence_scope: OccurrenceScope | None = None
    notify_attendees: bool = False
    approved_digest: str | None = None

    @field_validator("account_id")
    @classmethod
    def _check_account_id(cls, value: str) -> str:
        return validate_identifier(value, label="account_id")

    @field_validator("calendar_id")
    @classmethod
    def _check_calendar_id(cls, value: str) -> str:
        return validate_identifier(value, label="calendar_id")

    @field_validator("event_id")
    @classmethod
    def _check_event_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_identifier(value, label="event_id")

    @field_validator("expected_version")
    @classmethod
    def _check_expected_version(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if (
            not value
            or len(value) > MAX_IDENTIFIER_LENGTH
            or _CONTROL_PATTERN.search(value)
            or any(marker in value for marker in _HARD_FORBIDDEN)
        ):
            raise CalendarContractError("expected_version must be bounded and control-free")
        return value

    @field_validator("approved_digest")
    @classmethod
    def _check_approved_digest(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not _SHA256_PATTERN.fullmatch(value):
            raise CalendarContractError("approved_digest must be a lowercase sha256 hex digest")
        return value

    @model_validator(mode="after")
    def _check_mutation_contract(self) -> EventMutation:
        if self.operation == "create":
            if self.event_fields is None:
                raise CalendarContractError("create requires event_fields")
            if self.event_id is not None:
                raise CalendarContractError("create must not carry an existing event_id")
        elif self.operation == "update":
            if self.event_id is None:
                raise CalendarContractError("update requires event_id")
            if self.event_fields is None:
                raise CalendarContractError("update requires event_fields")
        else:
            if self.event_id is None:
                raise CalendarContractError("cancel requires event_id")
        if self.event_fields is not None:
            if (
                self.event_fields.account_id != self.account_id
                or self.event_fields.calendar_id != self.calendar_id
            ):
                raise CalendarContractError(
                    "event_fields must belong to the same account and calendar"
                )
        return self


class AvailabilityQuery(BaseModel):
    """Bounded free/busy query over explicit calendars; never a default calendar."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    account_id: str = Field(min_length=1)
    calendar_ids: tuple[str, ...]
    time_min: datetime
    time_max: datetime
    timezone: str
    participant_refs: tuple[str, ...] = ()

    @field_validator("account_id")
    @classmethod
    def _check_account_id(cls, value: str) -> str:
        return validate_identifier(value, label="account_id")

    @field_validator("calendar_ids")
    @classmethod
    def _check_calendar_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise CalendarContractError("availability query requires at least one calendar_id")
        return _validate_identifier_list(
            value, label="calendar_id", max_count=MAX_CALENDARS_PER_QUERY
        )

    @field_validator("participant_refs")
    @classmethod
    def _check_participants(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_identifier_list(value, label="participant_ref", max_count=MAX_ATTENDEES)

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        return validate_timezone(value)

    @model_validator(mode="after")
    def _check_window(self) -> AvailabilityQuery:
        if self.time_min.tzinfo is None or self.time_max.tzinfo is None:
            raise CalendarContractError("time_min and time_max must be timezone-aware")
        if self.time_max <= self.time_min:
            raise CalendarContractError("time_max must be after time_min")
        return self


class BusyInterval(BaseModel):
    """One provider-reported busy interval in UTC."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start: datetime
    end: datetime

    @model_validator(mode="after")
    def _check_interval(self) -> BusyInterval:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise CalendarContractError("busy interval boundaries must be timezone-aware")
        if self.end <= self.start:
            raise CalendarContractError("busy interval end must be after start")
        return self


Completeness = Literal["complete", "partial", "unknown"]


class AvailabilitySnapshot(BaseModel):
    """Best-effort free/busy snapshot; never claims a lock on availability."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    busy_intervals: tuple[BusyInterval, ...] = ()
    source: str
    completeness: Completeness
    retrieved_at: datetime

    @field_validator("source")
    @classmethod
    def _check_source(cls, value: str) -> str:
        if not value.strip() or len(value) > 128 or _CONTROL_PATTERN.search(value):
            raise CalendarContractError("source must be a bounded non-empty label")
        return value

    @model_validator(mode="after")
    def _check_retrieved(self) -> AvailabilitySnapshot:
        if self.retrieved_at.tzinfo is None:
            raise CalendarContractError("retrieved_at must be timezone-aware")
        return self

    @property
    def claims_lock(self) -> bool:
        """A snapshot never locks availability; races with other clients remain."""

        return False


class EventPreview(BaseModel):
    """Approval-bound preview of one exact calendar operation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    calendar: CalendarBinding
    timezone: str
    start_local: str | None = None
    end_local: str | None = None
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    attendees: tuple[str, ...] = ()
    notify_attendees: bool
    notification_consequence: str
    recurrence: str | None = None
    occurrence_scope: OccurrenceScope | None = None
    preview_digest: str

    @model_validator(mode="after")
    def _check_digest(self) -> EventPreview:
        if not _SHA256_PATTERN.fullmatch(self.preview_digest):
            raise CalendarContractError("preview_digest must be a lowercase sha256 hex digest")
        return self


def _notification_consequence(
    binding: CalendarBinding,
    mutation: EventMutation,
    attendee_count: int,
) -> str:
    calendar_label = f"{binding.display_name} ({binding.calendar_id})"
    if mutation.operation == "create":
        action = "create the event"
    elif mutation.operation == "update":
        action = "update the event"
    else:
        action = "cancel the event"
    if mutation.notify_attendees:
        if attendee_count == 0:
            return (
                f"Calendar {calendar_label}: {action} with attendee notifications requested; "
                "no attendees are listed so provider behavior depends on the account defaults."
            )
        return (
            f"Calendar {calendar_label}: {action} and the provider will send invitation/"
            f"cancellation notifications to {attendee_count} attendee(s) as a calendar effect."
        )
    return (
        f"Calendar {calendar_label}: {action} without requesting attendee notifications; "
        "the provider may still apply its account notification defaults."
    )


def build_event_preview(binding: CalendarBinding, mutation: EventMutation) -> EventPreview:
    """Build the exact approval preview and deterministic sha256 digest for a mutation."""

    if mutation.account_id != binding.account_id:
        raise CalendarContractError("mutation account does not match the calendar binding")
    if mutation.calendar_id != binding.calendar_id:
        raise CalendarContractError("mutation calendar does not match the calendar binding")

    fields = mutation.event_fields
    start_local: str | None = None
    end_local: str | None = None
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    attendees: tuple[str, ...] = ()
    recurrence: str | None = None
    timezone = binding.timezone
    if fields is not None:
        resolved = resolve_event_times(fields)
        start_local = resolved.start_local
        end_local = resolved.end_local
        start_utc = resolved.start_utc
        end_utc = resolved.end_utc
        attendees = fields.attendees
        recurrence = fields.recurrence
        timezone = fields.timezone

    consequence = _notification_consequence(binding, mutation, len(attendees))
    digest_document: dict[str, Any] = {
        "binding": binding.model_dump(mode="json"),
        "mutation": mutation.model_dump(mode="json", exclude={"approved_digest"}),
        "preview": {
            "attendees": list(attendees),
            "end_local": end_local,
            "end_utc": end_utc.astimezone(UTC).isoformat() if end_utc is not None else None,
            "notification_consequence": consequence,
            "notify_attendees": mutation.notify_attendees,
            "occurrence_scope": mutation.occurrence_scope,
            "recurrence": recurrence,
            "start_local": start_local,
            "start_utc": start_utc.astimezone(UTC).isoformat() if start_utc is not None else None,
            "timezone": timezone,
        },
    }
    encoded = json.dumps(
        digest_document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    return EventPreview(
        calendar=binding,
        timezone=timezone,
        start_local=start_local,
        end_local=end_local,
        start_utc=start_utc,
        end_utc=end_utc,
        attendees=attendees,
        notify_attendees=mutation.notify_attendees,
        notification_consequence=consequence,
        recurrence=recurrence,
        occurrence_scope=mutation.occurrence_scope,
        preview_digest=digest,
    )


class EventState(StrEnum):
    """Normalized provider outcome of one calendar operation."""

    CONFIRMED = "CONFIRMED"
    UPDATED = "UPDATED"
    CANCELLED = "CANCELLED"
    CONFLICT = "CONFLICT"
    UNSUPPORTED = "UNSUPPORTED"
    DENIED = "DENIED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


class EventResult(BaseModel):
    """Normalized calendar write result; UNKNOWN never asserts the event exists."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: EventState
    provider_event_id: str | None = None
    version: str | None = None
    receipt: str | None = None


def query_window_days(query: AvailabilityQuery) -> float:
    """Return the query window duration in days for provider bounding checks."""

    return (query.time_max - query.time_min) / timedelta(days=1)


__all__ = [
    "MAX_ATTENDEES",
    "MAX_CALENDARS_PER_QUERY",
    "MAX_DESCRIPTION_LENGTH",
    "MAX_LOCATION_LENGTH",
    "MAX_RECURRENCE_LENGTH",
    "MAX_TITLE_LENGTH",
    "AvailabilityQuery",
    "AvailabilitySnapshot",
    "BusyInterval",
    "CalendarBinding",
    "CalendarContractError",
    "CalendarEvent",
    "CalendarTimeAmbiguityError",
    "EventMutation",
    "EventPreview",
    "EventResult",
    "EventState",
    "OccurrenceScope",
    "Operation",
    "ResolvedTimes",
    "build_event_preview",
    "query_window_days",
    "resolve_event_times",
    "resolve_local_datetime",
    "validate_address",
    "validate_identifier",
    "validate_recurrence",
    "validate_timezone",
]
