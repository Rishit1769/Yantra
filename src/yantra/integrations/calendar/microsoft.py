"""Microsoft Graph v1.0 Calendar connector for the unified calendar contract.

Implements dream_build.md §20.1–20.5 over delegated Graph access with the
``Calendars.Read`` / ``Calendars.ReadWrite`` scopes. A request guard validates
the origin, method and exact calendar route before any token lookup, quota
acquisition or HTTP dispatch; ``/sendMail`` and ``/messages`` paths are
permanently refused (and ``Mail.Send`` is refused at binding validation). The
connector never infers a default calendar: every operation names an explicit
calendar binding. Create requests carry a deterministic ``transactionId``
derived from the effect id for provider-side idempotency; updates compare the
provider ``changeKey`` and use ``If-Match``, and a stale version yields
``CONFLICT`` without any PATCH. Cancellation uses the organizer ``cancel``
action unless explicit DELETE approval is configured.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final, cast
from urllib.parse import quote, urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
from pydantic import SecretStr

from yantra.core.errors import YantraError
from yantra.integrations.accounts.bindings import AccountBinding
from yantra.integrations.accounts.policy import ProviderDataPolicy, ScopePolicyError
from yantra.integrations.accounts.quota import ConnectorQuota, QuotaExhaustedError

from .contract import (
    AvailabilityQuery,
    AvailabilitySnapshot,
    BusyInterval,
    CalendarBinding,
    CalendarContractError,
    CalendarEvent,
    Completeness,
    EventMutation,
    EventResult,
    EventState,
    build_event_preview,
    query_window_days,
)
from .effects import CalendarEffectExecutor

GRAPH_BASE_URL: Final = "https://graph.microsoft.com/v1.0"
GRAPH_HOST: Final = "graph.microsoft.com"
MAX_PAGE_SIZE: Final = 50
DEFAULT_PAGE_SIZE: Final = 50
MAX_CALENDAR_VIEW_DAYS: Final = 62.0
DEFAULT_RETRY_AFTER_SECONDS: Final = 60.0
MAX_RETRY_AFTER_SECONDS: Final = 86_400.0

_READ_SCOPE_TOKENS: Final = frozenset(
    {"calendars.read", "calendars.readbasic", "calendars.readwrite"}
)
_WRITE_SCOPE_TOKENS: Final = frozenset({"calendars.readwrite"})
_FORBIDDEN_SEGMENTS: Final = frozenset(
    {
        "sendmail",
        "messages",
        "mailfolders",
        "mailfolder",
        "drafts",
        "send",
        "reply",
        "replyall",
        "forward",
    }
)
_SEGMENT = r"[A-Za-z0-9%._~-]{1,512}"
_GET_ROUTES: Final = (
    re.compile(r"^/v1\.0/me/calendars$"),
    re.compile(rf"^/v1\.0/me/calendars/{_SEGMENT}$"),
    re.compile(rf"^/v1\.0/me/calendars/{_SEGMENT}/calendarView$"),
    re.compile(rf"^/v1\.0/me/calendars/{_SEGMENT}/events$"),
    re.compile(rf"^/v1\.0/me/events/{_SEGMENT}$"),
)
_POST_ROUTES: Final = (
    re.compile(r"^/v1\.0/me/calendar/getSchedule$"),
    re.compile(rf"^/v1\.0/me/calendars/{_SEGMENT}/events$"),
    re.compile(rf"^/v1\.0/me/events/{_SEGMENT}/cancel$"),
)
_PATCH_ROUTES: Final = (re.compile(rf"^/v1\.0/me/events/{_SEGMENT}$"),)
_DELETE_ROUTES: Final = (re.compile(rf"^/v1\.0/me/events/{_SEGMENT}$"),)

_EVENT_SELECT: Final = (
    "id,subject,start,end,isAllDay,location,bodyPreview,attendees,organizer,"
    "recurrence,responseStatus,changeKey,webLink"
)
_CHANGE_KEY_PATTERN: Final = re.compile(r"^[A-Za-z0-9._=+/:@{}-]{1,512}$")


class MicrosoftCalendarError(YantraError):
    """Base error for the Microsoft Graph calendar connector."""

    code = "microsoft_calendar_error"


class MicrosoftCalendarForbiddenRouteError(MicrosoftCalendarError):
    """A prohibited or unknown Graph route was refused before dispatch."""

    code = "microsoft_calendar_forbidden_route"


class MicrosoftCalendarScopeError(MicrosoftCalendarError):
    """The binding lacks a required scope or requests a prohibited scope."""

    code = "microsoft_calendar_scope_error"


class MicrosoftCalendarPaginationError(MicrosoftCalendarError):
    """A Graph pagination link failed same-origin/route validation."""

    code = "microsoft_calendar_pagination_error"


class MicrosoftCalendarResponseError(MicrosoftCalendarError):
    """Graph returned an unexpected or malformed response."""

    code = "microsoft_calendar_response_error"


class MicrosoftCalendarRateLimitedError(MicrosoftCalendarError):
    """Graph returned 429; Retry-After has been recorded on the quota permit."""

    code = "microsoft_calendar_rate_limited"


def _mapping(value: object) -> Mapping[str, Any] | None:
    if isinstance(value, Mapping):
        return cast(Mapping[str, Any], value)
    return None


def _scope_token(scope: str) -> str:
    return scope.strip().lower().rsplit("/", 1)[-1]


def _parse_graph_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or len(value) < 19:
        return None
    head = value[:19]
    try:
        parsed = datetime.fromisoformat(head)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _parse_retry_after(header_value: str | None) -> float:
    if header_value is None:
        return DEFAULT_RETRY_AFTER_SECONDS
    try:
        seconds = float(header_value.strip())
    except ValueError:
        return DEFAULT_RETRY_AFTER_SECONDS
    if seconds != seconds or seconds < 0:
        return DEFAULT_RETRY_AFTER_SECONDS
    return min(seconds, MAX_RETRY_AFTER_SECONDS)


def _graph_datetime_value(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S")


def _event_to_graph_payload(event: CalendarEvent, *, transaction_id: str | None) -> dict[str, Any]:
    if event.all_day:
        if isinstance(event.start, datetime) or isinstance(event.end, datetime):
            raise CalendarContractError("all-day event requires date boundaries")
        start_date = event.start
        end_date = event.end
        start_payload = {
            "dateTime": f"{start_date.isoformat()}T00:00:00",
            "timeZone": event.timezone,
        }
        end_payload = {
            "dateTime": f"{end_date.isoformat()}T00:00:00",
            "timeZone": event.timezone,
        }
    else:
        if not isinstance(event.start, datetime) or not isinstance(event.end, datetime):
            raise CalendarContractError("timed event requires local datetimes")
        start_payload = {
            "dateTime": _graph_datetime_value(event.start),
            "timeZone": event.timezone,
        }
        end_payload = {
            "dateTime": _graph_datetime_value(event.end),
            "timeZone": event.timezone,
        }
    payload: dict[str, Any] = {
        "subject": event.title,
        "start": start_payload,
        "end": end_payload,
        "isAllDay": event.all_day,
        "attendees": [
            {"emailAddress": {"address": address}, "type": "required"}
            for address in event.attendees
        ],
    }
    if event.location is not None:
        payload["location"] = {"displayName": event.location}
    if event.description is not None:
        payload["body"] = {"contentType": "text", "content": event.description}
    if transaction_id is not None:
        payload["transactionId"] = transaction_id
    return payload


def _parse_graph_event(
    payload: Mapping[str, Any],
    *,
    account_id: str,
    calendar_id: str,
    fallback_timezone: str = "UTC",
) -> CalendarEvent | None:
    raw_id = payload.get("id")
    if not isinstance(raw_id, str) or not raw_id:
        return None
    subject = payload.get("subject")
    if not isinstance(subject, str) or not subject.strip():
        return None
    start_map = _mapping(payload.get("start"))
    end_map = _mapping(payload.get("end"))
    if start_map is None or end_map is None:
        return None
    timezone_raw = start_map.get("timeZone")
    timezone = timezone_raw if isinstance(timezone_raw, str) and timezone_raw else fallback_timezone
    all_day = payload.get("isAllDay") is True
    start_raw = start_map.get("dateTime")
    end_raw = end_map.get("dateTime")
    start_value: date | datetime | None
    end_value: date | datetime | None
    if all_day:
        if not isinstance(start_raw, str) or not isinstance(end_raw, str):
            return None
        try:
            start_value = date.fromisoformat(start_raw[:10])
            end_value = date.fromisoformat(end_raw[:10])
        except ValueError:
            return None
    else:
        start_value = _parse_graph_datetime(start_raw)
        end_value = _parse_graph_datetime(end_raw)
        if start_value is None or end_value is None:
            return None

    change_key_raw = payload.get("changeKey")
    change_key = (
        change_key_raw
        if isinstance(change_key_raw, str) and _CHANGE_KEY_PATTERN.fullmatch(change_key_raw)
        else None
    )
    attendees_raw = payload.get("attendees")
    attendees: list[str] = []
    if isinstance(attendees_raw, list):
        for entry in cast(list[object], attendees_raw):
            entry_map = _mapping(entry)
            if entry_map is None:
                continue
            email_map = _mapping(entry_map.get("emailAddress"))
            if email_map is None:
                continue
            address = email_map.get("address")
            if isinstance(address, str):
                attendees.append(address)
    location_map = _mapping(payload.get("location"))
    location: str | None = None
    if location_map is not None:
        display_name = location_map.get("displayName")
        location = display_name if isinstance(display_name, str) else None
    description_raw = payload.get("description")
    if not isinstance(description_raw, str):
        body_preview = payload.get("bodyPreview")
        description_raw = body_preview if isinstance(body_preview, str) else None
    recurrence_raw = payload.get("recurrence")
    recurrence = recurrence_raw if isinstance(recurrence_raw, str) else None
    response_map = _mapping(payload.get("responseStatus"))
    response_status: str | None = None
    if response_map is not None:
        response_raw = response_map.get("response")
        response_status = response_raw if isinstance(response_raw, str) else None
    try:
        return CalendarEvent(
            account_id=account_id,
            calendar_id=calendar_id,
            provider_event_id=raw_id,
            version=change_key,
            title=subject,
            start=start_value,
            end=end_value,
            timezone=timezone,
            all_day=all_day,
            location=location,
            description=description_raw,
            attendees=tuple(attendees),
            recurrence=recurrence,
            response_status=response_status,
            notification_policy="provider_default",
        )
    except CalendarContractError:
        return None


class MicrosoftCalendarConnector:
    """Bounded Microsoft Graph calendar connector with a pre-dispatch route guard."""

    def __init__(
        self,
        binding: AccountBinding,
        token_provider: Callable[[str], Awaitable[SecretStr]],
        http: httpx.AsyncClient,
        quota: ConnectorQuota,
        *,
        clock: Callable[[], datetime] | None = None,
        allow_delete_cancel: bool = False,
    ) -> None:
        if binding.provider != "microsoft":
            raise MicrosoftCalendarError("calendar connector requires a microsoft binding")
        try:
            ProviderDataPolicy().validate_requested_scopes("microsoft", binding.granted_scopes)
        except ScopePolicyError as exc:
            raise MicrosoftCalendarScopeError(
                "Microsoft binding requests a prohibited scope such as Mail.Send"
            ) from exc
        self._binding = binding
        self._token_provider = token_provider
        self._http = http
        self._quota = quota
        self._clock = clock or (lambda: datetime.now(UTC))
        self._allow_delete_cancel = allow_delete_cancel

    @property
    def binding(self) -> AccountBinding:
        return self._binding

    def _has_scope(self, accepted_tokens: frozenset[str]) -> bool:
        return any(_scope_token(scope) in accepted_tokens for scope in self._binding.granted_scopes)

    # ------------------------------------------------------------------
    # Route guard and HTTP request seam
    # ------------------------------------------------------------------

    def _validate_target(self, method: str, url: str, *, allow_delete: bool = False) -> None:
        """Refuse mail routes, foreign origins and non-calendar routes before anything runs."""

        upper = method.upper()
        parsed = urlsplit(url)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != GRAPH_HOST:
            raise MicrosoftCalendarForbiddenRouteError("request target is not Microsoft Graph v1.0")
        if parsed.username is not None or parsed.password is not None or parsed.port is not None:
            raise MicrosoftCalendarForbiddenRouteError("request target carries forbidden authority")
        path = parsed.path
        if not path.startswith("/v1.0/me/"):
            raise MicrosoftCalendarForbiddenRouteError(
                "request path is outside the /me calendar scope"
            )
        segments = [segment.lower() for segment in path.split("/") if segment]
        for segment in segments:
            if segment in _FORBIDDEN_SEGMENTS:
                raise MicrosoftCalendarForbiddenRouteError(
                    "mail delivery and unrelated mailbox routes are permanently refused"
                )
        if upper == "GET":
            routes: tuple[re.Pattern[str], ...] = _GET_ROUTES
        elif upper == "POST":
            routes = _POST_ROUTES
        elif upper == "PATCH":
            routes = _PATCH_ROUTES
        elif upper == "DELETE" and allow_delete:
            routes = _DELETE_ROUTES
        else:
            raise MicrosoftCalendarForbiddenRouteError(
                f"HTTP method {upper} is not allowed for calendar operations"
            )
        if not any(route.fullmatch(path) for route in routes):
            raise MicrosoftCalendarForbiddenRouteError(
                "request route is not a permitted calendar operation"
            )

    def _build_url(self, path_or_url: str) -> str:
        if path_or_url.startswith("https://"):
            return path_or_url
        if not path_or_url.startswith("/") or path_or_url.startswith("//"):
            raise MicrosoftCalendarError("request path must be an absolute Graph path")
        return f"{GRAPH_BASE_URL}{path_or_url}"

    async def _request(
        self,
        method: str,
        path_or_url: str,
        *,
        operation: str,
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        allow_delete: bool = False,
    ) -> httpx.Response:
        url = self._build_url(path_or_url)
        self._validate_target(method, url, allow_delete=allow_delete)
        access_token: SecretStr = await self._token_provider(self._binding.account_id)
        permit = await self._quota.acquire(self._binding.account_key, operation)
        try:
            request_headers: dict[str, str] = {
                "Authorization": f"Bearer {access_token.get_secret_value()}",
                "Accept": "application/json",
            }
            if json_body is not None:
                request_headers["Content-Type"] = "application/json"
            if headers:
                for name, value in headers.items():
                    request_headers[name] = value
            response = await self._http.request(
                method.upper(),
                url,
                params=params,
                json=json_body,
                headers=request_headers,
            )
            if response.status_code == 429:
                permit.record_retry_after(_parse_retry_after(response.headers.get("Retry-After")))
                raise MicrosoftCalendarRateLimitedError("Microsoft Graph rate limited the request")
            return response
        finally:
            permit.release()

    @staticmethod
    def _json_object(response: httpx.Response) -> dict[str, Any]:
        try:
            raw_payload: object = response.json()
        except (ValueError, TypeError) as exc:
            raise MicrosoftCalendarResponseError("Graph returned invalid JSON") from exc
        payload = _mapping(raw_payload)
        if payload is None:
            raise MicrosoftCalendarResponseError("Graph returned an unexpected response shape")
        return dict(payload)

    def _validate_next_link(self, next_link: str) -> str:
        if (
            not next_link
            or len(next_link) > 4096
            or any(character in next_link for character in ("\r", "\n", "\x00"))
        ):
            raise MicrosoftCalendarPaginationError("pagination link is malformed")
        parsed = urlsplit(next_link)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != GRAPH_HOST:
            raise MicrosoftCalendarPaginationError("pagination link has a foreign origin")
        if parsed.username is not None or parsed.password is not None or parsed.port is not None:
            raise MicrosoftCalendarPaginationError("pagination link carries forbidden authority")
        self._validate_target("GET", next_link)
        if not any(
            route.fullmatch(parsed.path)
            for route in (
                re.compile(rf"^/v1\.0/me/calendars/{_SEGMENT}/calendarView$"),
                re.compile(rf"^/v1\.0/me/calendars/{_SEGMENT}/events$"),
            )
        ):
            raise MicrosoftCalendarPaginationError(
                "pagination link is outside the permitted calendar paths"
            )
        return next_link

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    async def list_calendars(self) -> tuple[CalendarBinding, ...]:
        """List explicit calendars with validated timezone and access role."""

        if not self._has_scope(_READ_SCOPE_TOKENS):
            raise MicrosoftCalendarScopeError("list_calendars requires Calendars.Read")
        response = await self._request("GET", "/me/calendars", operation="list_calendars")
        if response.status_code != 200:
            raise MicrosoftCalendarResponseError(
                f"list_calendars failed with status {response.status_code}"
            )
        payload = self._json_object(response)
        raw_items = payload.get("value")
        if not isinstance(raw_items, list):
            raise MicrosoftCalendarResponseError("list_calendars response lacks a value list")
        calendars: list[CalendarBinding] = []
        for item in cast(list[object], raw_items):
            item_map = _mapping(item)
            if item_map is None:
                continue
            raw_id = item_map.get("id")
            name = item_map.get("name")
            if not isinstance(raw_id, str) or not isinstance(name, str):
                continue
            tz = item_map.get("timeZone")
            can_edit = item_map.get("canEdit")
            access_role_raw = item_map.get("accessRole")
            if isinstance(access_role_raw, str) and access_role_raw:
                access_role = access_role_raw
            else:
                access_role = "owner" if can_edit is True else "reader"
            try:
                calendars.append(
                    CalendarBinding(
                        account_id=self._binding.account_id,
                        calendar_id=raw_id,
                        display_name=name,
                        timezone=tz if isinstance(tz, str) and tz else "UTC",
                        access_role=access_role,
                    )
                )
            except CalendarContractError:
                continue
        return tuple(calendars)

    async def _get_event_response(self, event_id: str) -> httpx.Response:
        return await self._request(
            "GET",
            f"/me/events/{quote(event_id, safe='')}",
            operation="get_event",
            params={"$select": _EVENT_SELECT},
        )

    async def get_event(
        self, calendar_id: str, event_id: str, *, timezone: str = "UTC"
    ) -> CalendarEvent | None:
        """Fetch one event, returning None on 404."""

        if not self._has_scope(_READ_SCOPE_TOKENS):
            raise MicrosoftCalendarScopeError("get_event requires Calendars.Read")
        response = await self._get_event_response(event_id)
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise MicrosoftCalendarResponseError(
                f"get_event failed with status {response.status_code}"
            )
        return _parse_graph_event(
            self._json_object(response),
            account_id=self._binding.account_id,
            calendar_id=calendar_id,
            fallback_timezone=timezone,
        )

    async def list_events(
        self,
        calendar_id: str,
        time_min: datetime,
        time_max: datetime,
        *,
        timezone: str = "UTC",
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> tuple[CalendarEvent, ...]:
        """List events via calendarView over a bounded <=62 day window."""

        if not self._has_scope(_READ_SCOPE_TOKENS):
            raise MicrosoftCalendarScopeError("list_events requires Calendars.Read")
        if time_min.tzinfo is None or time_max.tzinfo is None:
            raise CalendarContractError("time boundaries must be timezone-aware")
        if time_max <= time_min:
            raise CalendarContractError("time_max must be after time_min")
        if (time_max - time_min) / timedelta(days=1) > MAX_CALENDAR_VIEW_DAYS:
            raise CalendarContractError(
                f"calendarView window exceeds {int(MAX_CALENDAR_VIEW_DAYS)} days"
            )
        if isinstance(page_size, bool) or not 1 <= page_size <= MAX_PAGE_SIZE:
            raise CalendarContractError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")
        params: dict[str, str] = {
            "startDateTime": time_min.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "endDateTime": time_max.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "$top": str(page_size),
            "$select": _EVENT_SELECT,
        }
        path = f"/me/calendars/{quote(calendar_id, safe='')}/calendarView"
        response = await self._request("GET", path, operation="list_events", params=params)
        if response.status_code != 200:
            raise MicrosoftCalendarResponseError(
                f"list_events failed with status {response.status_code}"
            )
        payload = self._json_object(response)
        raw_items = payload.get("value")
        if not isinstance(raw_items, list):
            raise MicrosoftCalendarResponseError("list_events response lacks a value list")
        next_link = payload.get("@odata.nextLink")
        if next_link is not None:
            if not isinstance(next_link, str):
                raise MicrosoftCalendarPaginationError("pagination link is malformed")
            self._validate_next_link(next_link)
        events: list[CalendarEvent] = []
        for item in cast(list[object], raw_items)[:MAX_PAGE_SIZE]:
            item_map = _mapping(item)
            if item_map is None:
                continue
            event = _parse_graph_event(
                item_map,
                account_id=self._binding.account_id,
                calendar_id=calendar_id,
                fallback_timezone=timezone,
            )
            if event is not None:
                events.append(event)
        return tuple(events)

    async def availability(self, query: AvailabilityQuery) -> AvailabilitySnapshot:
        """Best-effort getSchedule availability snapshot (never a lock)."""

        if query.account_id != self._binding.account_id:
            raise MicrosoftCalendarError("availability query belongs to a different account")
        if not self._has_scope(_READ_SCOPE_TOKENS):
            raise MicrosoftCalendarScopeError("getSchedule requires Calendars.Read")
        if query_window_days(query) > MAX_CALENDAR_VIEW_DAYS:
            raise CalendarContractError("getSchedule window exceeds 62 days")
        body: dict[str, Any] = {
            "schedules": list(query.calendar_ids),
            "startTime": {
                "dateTime": query.time_min.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "timeZone": "UTC",
            },
            "endTime": {
                "dateTime": query.time_max.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "timeZone": "UTC",
            },
            "availabilityViewInterval": 15,
        }
        response = await self._request(
            "POST",
            "/me/calendar/getSchedule",
            operation="get_schedule",
            json_body=body,
        )
        retrieved_at = self._clock()
        if response.status_code != 200:
            return AvailabilitySnapshot(
                source="microsoft_graph:getSchedule",
                completeness="unknown",
                retrieved_at=retrieved_at,
            )
        try:
            payload = self._json_object(response)
        except MicrosoftCalendarResponseError:
            return AvailabilitySnapshot(
                source="microsoft_graph:getSchedule",
                completeness="unknown",
                retrieved_at=retrieved_at,
            )
        raw_schedules = payload.get("value")
        if not isinstance(raw_schedules, list):
            return AvailabilitySnapshot(
                source="microsoft_graph:getSchedule",
                completeness="unknown",
                retrieved_at=retrieved_at,
            )
        busy: list[BusyInterval] = []
        present_schedules: set[str] = set()
        for entry in cast(list[object], raw_schedules):
            entry_map = _mapping(entry)
            if entry_map is None:
                continue
            schedule_id = entry_map.get("scheduleId")
            if isinstance(schedule_id, str):
                present_schedules.add(schedule_id.lower())
            raw_items = entry_map.get("scheduleItems")
            if not isinstance(raw_items, list):
                continue
            for item in cast(list[object], raw_items):
                item_map = _mapping(item)
                if item_map is None:
                    continue
                status = item_map.get("status")
                if isinstance(status, str) and status.lower() == "free":
                    continue
                start_map = _mapping(item_map.get("start"))
                end_map = _mapping(item_map.get("end"))
                if start_map is None or end_map is None:
                    continue
                start_raw = start_map.get("dateTime")
                end_raw = end_map.get("dateTime")
                if not isinstance(start_raw, str) or not isinstance(end_raw, str):
                    continue
                try:
                    start_dt = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
                    end_dt = datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
                    if start_dt.tzinfo is None:
                        start_dt = start_dt.replace(tzinfo=UTC)
                    if end_dt.tzinfo is None:
                        end_dt = end_dt.replace(tzinfo=UTC)
                    busy.append(
                        BusyInterval(
                            start=start_dt.astimezone(UTC),
                            end=end_dt.astimezone(UTC),
                        )
                    )
                except (ValueError, CalendarContractError):
                    continue
        requested = {calendar_id.lower() for calendar_id in query.calendar_ids}
        if requested and requested.issubset(present_schedules):
            completeness: Completeness = "complete"
        elif present_schedules:
            completeness = "partial"
        else:
            completeness = "unknown"
        return AvailabilitySnapshot(
            busy_intervals=tuple(busy),
            source="microsoft_graph:getSchedule",
            completeness=completeness,
            retrieved_at=retrieved_at,
        )

    # ------------------------------------------------------------------
    # Writes and reconciliation
    # ------------------------------------------------------------------

    def _authorize_mutation(
        self,
        binding: CalendarBinding,
        mutation: EventMutation,
    ) -> EventResult | None:
        if binding.account_id != self._binding.account_id:
            return EventResult(state=EventState.DENIED, receipt="account_mismatch")
        if mutation.account_id != binding.account_id:
            return EventResult(state=EventState.DENIED, receipt="account_mismatch")
        if mutation.calendar_id != binding.calendar_id:
            return EventResult(state=EventState.DENIED, receipt="calendar_mismatch")
        if not self._has_scope(_WRITE_SCOPE_TOKENS):
            return EventResult(state=EventState.DENIED, receipt="scope_required")
        try:
            preview = build_event_preview(binding, mutation)
        except CalendarContractError:
            return EventResult(state=EventState.DENIED, receipt="invalid_mutation")
        if mutation.approved_digest is None or mutation.approved_digest != preview.preview_digest:
            return EventResult(state=EventState.DENIED, receipt="approval_required")
        return None

    def _transaction_id(self, mutation: EventMutation, *, effect_id: UUID | None) -> str:
        seed = (
            str(effect_id)
            if effect_id is not None
            else (mutation.approved_digest or mutation.calendar_id)
        )
        return str(uuid5(NAMESPACE_URL, f"yantra-calendar:{seed}"))

    async def _current_change_key(
        self, event_id: str
    ) -> tuple[bool, str | None, EventResult | None]:
        """Read the current event changeKey before update/cancel.

        Returns ``(ok, change_key, error_result)``. A provider error yields a
        typed pre-dispatch result without any mutation.
        """

        try:
            response = await self._get_event_response(event_id)
        except QuotaExhaustedError:
            raise
        except MicrosoftCalendarScopeError:
            raise
        except (httpx.TimeoutException, httpx.TransportError):
            return False, None, EventResult(state=EventState.FAILED, receipt="version_check_failed")
        except MicrosoftCalendarError:
            return False, None, EventResult(state=EventState.FAILED, receipt="version_check_failed")
        if response.status_code == 404:
            return False, None, EventResult(state=EventState.FAILED, receipt="event_not_found")
        if response.status_code != 200:
            return False, None, EventResult(state=EventState.FAILED, receipt="version_check_failed")
        try:
            payload = self._json_object(response)
        except MicrosoftCalendarResponseError:
            return False, None, EventResult(state=EventState.FAILED, receipt="version_check_failed")
        raw_key = payload.get("changeKey")
        change_key = (
            raw_key if isinstance(raw_key, str) and _CHANGE_KEY_PATTERN.fullmatch(raw_key) else None
        )
        return True, change_key, None

    def _version_matches(self, mutation: EventMutation, current_key: str | None) -> bool:
        if current_key is None:
            return True
        return mutation.expected_version is not None and mutation.expected_version == current_key

    async def create_event(
        self,
        binding: CalendarBinding,
        mutation: EventMutation,
        *,
        effect_id: UUID | None = None,
    ) -> EventResult:
        """Create one event with a deterministic Graph transactionId."""

        denied = self._authorize_mutation(binding, mutation)
        if denied is not None:
            return denied
        if mutation.operation != "create" or mutation.event_fields is None:
            return EventResult(state=EventState.DENIED, receipt="not_a_create")
        if mutation.event_fields.recurrence is not None:
            return EventResult(state=EventState.UNSUPPORTED, receipt="recurrence_unsupported")
        if mutation.occurrence_scope == "following":
            return EventResult(state=EventState.UNSUPPORTED, receipt="occurrence_scope_unsupported")
        transaction_id = self._transaction_id(mutation, effect_id=effect_id)
        body = _event_to_graph_payload(mutation.event_fields, transaction_id=transaction_id)
        path = f"/me/calendars/{quote(binding.calendar_id, safe='')}/events"
        try:
            response = await self._request("POST", path, operation="create_event", json_body=body)
        except QuotaExhaustedError:
            raise
        except MicrosoftCalendarScopeError:
            raise
        except (httpx.TimeoutException, httpx.TransportError, MicrosoftCalendarRateLimitedError):
            return EventResult(state=EventState.UNKNOWN, receipt="dispatch_uncertain")
        return self._create_result(response, operation="create_event")

    def _create_result(self, response: httpx.Response, *, operation: str) -> EventResult:
        if response.status_code in {200, 201}:
            try:
                payload = self._json_object(response)
            except MicrosoftCalendarResponseError:
                return EventResult(state=EventState.UNKNOWN, receipt="invalid_response")
            raw_id = payload.get("id")
            if not isinstance(raw_id, str) or not raw_id:
                return EventResult(state=EventState.UNKNOWN, receipt="missing_event_id")
            raw_key = payload.get("changeKey")
            version = (
                raw_key
                if isinstance(raw_key, str) and _CHANGE_KEY_PATTERN.fullmatch(raw_key)
                else None
            )
            state = EventState.CONFIRMED if operation == "create_event" else EventState.UPDATED
            return EventResult(
                state=state,
                provider_event_id=raw_id,
                version=version,
                receipt=f"microsoft-graph:{operation}:{raw_id}",
            )
        if response.status_code in {409, 412}:
            return EventResult(state=EventState.CONFLICT, receipt="version_conflict")
        if 400 <= response.status_code < 500:
            return EventResult(state=EventState.FAILED, receipt="provider_rejected")
        return EventResult(state=EventState.UNKNOWN, receipt="provider_unavailable")

    async def update_event(
        self,
        binding: CalendarBinding,
        mutation: EventMutation,
    ) -> EventResult:
        """Update one event; stale changeKey yields CONFLICT without any PATCH."""

        denied = self._authorize_mutation(binding, mutation)
        if denied is not None:
            return denied
        if mutation.operation != "update" or mutation.event_id is None:
            return EventResult(state=EventState.DENIED, receipt="not_an_update")
        if mutation.event_fields is None:
            return EventResult(state=EventState.DENIED, receipt="missing_event_fields")
        if mutation.event_fields.recurrence is not None:
            return EventResult(state=EventState.UNSUPPORTED, receipt="recurrence_unsupported")
        if mutation.occurrence_scope == "following":
            return EventResult(state=EventState.UNSUPPORTED, receipt="occurrence_scope_unsupported")
        ok, current_key, problem = await self._current_change_key(mutation.event_id)
        if not ok:
            return problem or EventResult(state=EventState.FAILED, receipt="version_check_failed")
        if not self._version_matches(mutation, current_key):
            return EventResult(state=EventState.CONFLICT, receipt="stale_version")
        if_match = mutation.expected_version or current_key
        headers = {"If-Match": if_match} if if_match is not None else None
        try:
            body = _event_to_graph_payload(mutation.event_fields, transaction_id=None)
        except CalendarContractError:
            return EventResult(state=EventState.DENIED, receipt="invalid_event_fields")
        try:
            response = await self._request(
                "PATCH",
                f"/me/events/{quote(mutation.event_id, safe='')}",
                operation="update_event",
                json_body=body,
                headers=headers,
            )
        except QuotaExhaustedError:
            raise
        except MicrosoftCalendarScopeError:
            raise
        except (httpx.TimeoutException, httpx.TransportError, MicrosoftCalendarRateLimitedError):
            return EventResult(state=EventState.UNKNOWN, receipt="dispatch_uncertain")
        if response.status_code == 200:
            try:
                payload = self._json_object(response)
            except MicrosoftCalendarResponseError:
                return EventResult(state=EventState.UNKNOWN, receipt="invalid_response")
            raw_id = payload.get("id")
            event_id = raw_id if isinstance(raw_id, str) and raw_id else mutation.event_id
            raw_key = payload.get("changeKey")
            version = (
                raw_key
                if isinstance(raw_key, str) and _CHANGE_KEY_PATTERN.fullmatch(raw_key)
                else None
            )
            return EventResult(
                state=EventState.UPDATED,
                provider_event_id=event_id,
                version=version,
                receipt=f"microsoft-graph:update_event:{event_id}",
            )
        if response.status_code in {409, 412}:
            return EventResult(state=EventState.CONFLICT, receipt="version_conflict")
        if 400 <= response.status_code < 500:
            return EventResult(state=EventState.FAILED, receipt="provider_rejected")
        return EventResult(state=EventState.UNKNOWN, receipt="provider_unavailable")

    async def cancel_event(
        self,
        binding: CalendarBinding,
        mutation: EventMutation,
    ) -> EventResult:
        """Cancel one event via organizer cancel, or DELETE only with explicit approval."""

        denied = self._authorize_mutation(binding, mutation)
        if denied is not None:
            return denied
        if mutation.operation != "cancel" or mutation.event_id is None:
            return EventResult(state=EventState.DENIED, receipt="not_a_cancel")
        ok, current_key, problem = await self._current_change_key(mutation.event_id)
        if not ok:
            return problem or EventResult(state=EventState.FAILED, receipt="version_check_failed")
        if not self._version_matches(mutation, current_key):
            return EventResult(state=EventState.CONFLICT, receipt="stale_version")
        if_match = mutation.expected_version or current_key
        headers = {"If-Match": if_match} if if_match is not None else None
        event_path = f"/me/events/{quote(mutation.event_id, safe='')}"
        try:
            if self._allow_delete_cancel:
                response = await self._request(
                    "DELETE",
                    event_path,
                    operation="cancel_event",
                    headers=headers,
                    allow_delete=True,
                )
            else:
                response = await self._request(
                    "POST",
                    f"{event_path}/cancel",
                    operation="cancel_event",
                    json_body={},
                    headers=headers,
                )
        except QuotaExhaustedError:
            raise
        except MicrosoftCalendarScopeError:
            raise
        except (httpx.TimeoutException, httpx.TransportError, MicrosoftCalendarRateLimitedError):
            return EventResult(state=EventState.UNKNOWN, receipt="dispatch_uncertain")
        if response.status_code in {200, 204}:
            return EventResult(
                state=EventState.CANCELLED,
                provider_event_id=mutation.event_id,
                version=current_key,
                receipt=f"microsoft-graph:cancel_event:{mutation.event_id}",
            )
        if response.status_code in {409, 412}:
            return EventResult(state=EventState.CONFLICT, receipt="version_conflict")
        if response.status_code in {401, 403}:
            return EventResult(state=EventState.DENIED, receipt="organizer_required")
        if 400 <= response.status_code < 500:
            return EventResult(state=EventState.FAILED, receipt="provider_rejected")
        return EventResult(state=EventState.UNKNOWN, receipt="provider_unavailable")

    async def apply_mutation(
        self,
        binding: CalendarBinding,
        mutation: EventMutation,
        *,
        effect_id: UUID | None = None,
    ) -> EventResult:
        """Dispatch one approved mutation to the matching Graph operation."""

        if mutation.operation == "create":
            return await self.create_event(binding, mutation, effect_id=effect_id)
        if mutation.operation == "update":
            return await self.update_event(binding, mutation)
        return await self.cancel_event(binding, mutation)

    async def reconcile_create(
        self,
        binding: CalendarBinding,
        mutation: EventMutation,
        *,
        effect_id: UUID | None = None,
    ) -> EventResult:
        """Reconcile an ambiguous create by re-sending with the same transactionId.

        Graph treats the repeated client ``transactionId`` as the same operation
        and never creates a second event; any non-confirmed response stays
        UNKNOWN rather than asserting existence.
        """

        denied = self._authorize_mutation(binding, mutation)
        if denied is not None:
            return denied
        if mutation.operation != "create" or mutation.event_fields is None:
            return EventResult(state=EventState.DENIED, receipt="not_a_create")
        if mutation.event_fields.recurrence is not None:
            return EventResult(state=EventState.UNSUPPORTED, receipt="recurrence_unsupported")
        transaction_id = self._transaction_id(mutation, effect_id=effect_id)
        body = _event_to_graph_payload(mutation.event_fields, transaction_id=transaction_id)
        path = f"/me/calendars/{quote(binding.calendar_id, safe='')}/events"
        try:
            response = await self._request(
                "POST", path, operation="reconcile_create", json_body=body
            )
        except QuotaExhaustedError:
            raise
        except MicrosoftCalendarScopeError:
            raise
        except (httpx.TimeoutException, httpx.TransportError, MicrosoftCalendarRateLimitedError):
            return EventResult(state=EventState.UNKNOWN, receipt="reconcile_uncertain")
        result = self._create_result(response, operation="create_event")
        if result.state is not EventState.CONFIRMED:
            return EventResult(state=EventState.UNKNOWN, receipt="reconcile_inconclusive")
        return result.model_copy(update={"receipt": f"microsoft-graph:reconciled:{transaction_id}"})


__all__ = [
    "DEFAULT_PAGE_SIZE",
    "GRAPH_BASE_URL",
    "MAX_CALENDAR_VIEW_DAYS",
    "MAX_PAGE_SIZE",
    "CalendarEffectExecutor",
    "MicrosoftCalendarConnector",
    "MicrosoftCalendarError",
    "MicrosoftCalendarForbiddenRouteError",
    "MicrosoftCalendarPaginationError",
    "MicrosoftCalendarRateLimitedError",
    "MicrosoftCalendarResponseError",
    "MicrosoftCalendarScopeError",
]
