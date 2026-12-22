"""Google Calendar MCP backend for the unified calendar contract.

Implements the semantics map and approval boundary of dream_build.md §20.2–20.3:
read tools (``list_calendars``, ``list_events``, ``get_event``,
``search_events``, ``suggest_time``) are classified READ_ONLY; write tools
(``create_event``, ``update_event``, ``delete_event``, ``respond_to_event``)
are REVERSIBLE/IRREVERSIBLE calendar effects whose attendee notifications need
explicit runtime approval. Provider elicitation is an additional confirmation
and is denied unless a trusted host callback approves it. ``suggest_time``
partial/unknown completeness is reported as unknown, never as a guarantee.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, date, datetime
from typing import Any, Final, cast
from uuid import UUID
from zoneinfo import ZoneInfo

from yantra.core.errors import YantraError
from yantra.integrations.accounts.bindings import AccountBinding
from yantra.integrations.accounts.policy import ProviderDataPolicy, ScopePolicyError
from yantra.integrations.accounts.quota import ConnectorQuota, QuotaExhaustedError
from yantra.integrations.mcp.catalog import ToolSemantics
from yantra.tools.base import SideEffect

from .contract import (
    AvailabilityQuery,
    AvailabilitySnapshot,
    BusyInterval,
    CalendarBinding,
    CalendarContractError,
    CalendarEvent,
    EventMutation,
    EventResult,
    EventState,
    build_event_preview,
    resolve_event_times,
)
from .effects import CalendarEffectExecutor

_MAX_EVENT_LIST = 250
_READ_SCOPE_TOKENS: Final = frozenset(
    {
        "calendar",
        "calendar.readonly",
        "calendar.events",
        "calendar.events.readonly",
        "calendar.events.owned",
        "calendar.freebusy",
    }
)
_WRITE_SCOPE_TOKENS: Final = frozenset({"calendar", "calendar.events", "calendar.events.owned"})

#: Tool classification map aligned with the operator-managed MCP catalog.
GOOGLE_CALENDAR_TOOL_SEMANTICS: Final[Mapping[str, ToolSemantics]] = {
    "list_calendars": ToolSemantics(side_effect=SideEffect.READ_ONLY),
    "list_events": ToolSemantics(side_effect=SideEffect.READ_ONLY),
    "get_event": ToolSemantics(side_effect=SideEffect.READ_ONLY),
    "search_events": ToolSemantics(side_effect=SideEffect.READ_ONLY),
    "suggest_time": ToolSemantics(side_effect=SideEffect.READ_ONLY),
    "create_event": ToolSemantics(side_effect=SideEffect.REVERSIBLE),
    "update_event": ToolSemantics(side_effect=SideEffect.REVERSIBLE),
    "delete_event": ToolSemantics(side_effect=SideEffect.IRREVERSIBLE),
    "respond_to_event": ToolSemantics(side_effect=SideEffect.IRREVERSIBLE),
}

WRITE_TOOLS: Final[frozenset[str]] = frozenset(
    {"create_event", "update_event", "delete_event", "respond_to_event"}
)


class GoogleCalendarError(YantraError):
    """Base error for the Google Calendar MCP connector."""

    code = "google_calendar_error"


class GoogleCalendarScopeError(GoogleCalendarError):
    """The Google account binding lacks a required or permitted calendar scope."""

    code = "google_calendar_scope_error"


GoogleToolInvoker = Callable[[str, Mapping[str, Any]], Awaitable[Mapping[str, Any]]]
TrustedConfirmation = Callable[[str, Mapping[str, Any]], bool]


def tool_semantics(tool: str) -> ToolSemantics:
    """Return the declared catalog semantics for a Google Calendar MCP tool."""

    semantics = GOOGLE_CALENDAR_TOOL_SEMANTICS.get(tool)
    if semantics is None:
        raise GoogleCalendarError("unknown Google Calendar MCP tool")
    return semantics


def tool_requires_approval(tool: str) -> bool:
    """True for every provider write; notifications are calendar effects."""

    return tool in WRITE_TOOLS


def _scope_token(scope: str) -> str:
    return scope.strip().lower().rsplit("/", 1)[-1]


def _mapping(value: object) -> Mapping[str, Any] | None:
    if isinstance(value, Mapping):
        return cast(Mapping[str, Any], value)
    return None


def _parse_date_only(value: str) -> date:
    return date.fromisoformat(value[:10])


def _parse_event(
    raw: object,
    *,
    account_id: str,
    calendar_id: str,
    fallback_timezone: str,
) -> CalendarEvent | None:
    payload = _mapping(raw)
    if payload is None:
        return None
    raw_id = (
        payload.get("id")
        if isinstance(payload.get("id"), str)
        else payload.get("provider_event_id")
    )
    raw_version_raw = payload.get("version")
    raw_version = raw_version_raw if isinstance(raw_version_raw, str) else payload.get("etag")
    title_raw = (
        payload.get("title") if isinstance(payload.get("title"), str) else payload.get("summary")
    )
    if not isinstance(title_raw, str) or not title_raw.strip():
        return None

    start_mapping = _mapping(payload.get("start"))
    end_mapping = _mapping(payload.get("end"))
    start_timezone = fallback_timezone
    if start_mapping is not None:
        tz_raw = start_mapping.get("timeZone")
        if isinstance(tz_raw, str) and tz_raw:
            start_timezone = tz_raw
    tz_raw_payload = payload.get("timezone")
    if isinstance(tz_raw_payload, str) and tz_raw_payload:
        start_timezone = tz_raw_payload

    all_day = payload.get("all_day") is True
    start_value: date | datetime | None = None
    end_value: date | datetime | None = None
    if start_mapping is not None and end_mapping is not None:
        start_date_raw = start_mapping.get("date")
        end_date_raw = end_mapping.get("date")
        start_dt_raw = start_mapping.get("dateTime")
        end_dt_raw = end_mapping.get("dateTime")
        if isinstance(start_date_raw, str) and isinstance(end_date_raw, str):
            all_day = True
            start_value = _parse_date_only(start_date_raw)
            end_value = _parse_date_only(end_date_raw)
        elif isinstance(start_dt_raw, str) and isinstance(end_dt_raw, str):
            start_aware = datetime.fromisoformat(start_dt_raw.replace("Z", "+00:00"))
            end_aware = datetime.fromisoformat(end_dt_raw.replace("Z", "+00:00"))
            tz = ZoneInfo(start_timezone)
            start_value = (
                start_aware.astimezone(tz).replace(tzinfo=None)
                if start_aware.tzinfo is not None
                else start_aware
            )
            end_value = (
                end_aware.astimezone(tz).replace(tzinfo=None)
                if end_aware.tzinfo is not None
                else end_aware
            )
    else:
        start_raw = payload.get("start")
        end_raw = payload.get("end")
        if isinstance(start_raw, str) and isinstance(end_raw, str):
            if all_day:
                start_value = _parse_date_only(start_raw)
                end_value = _parse_date_only(end_raw)
            else:
                start_value = datetime.fromisoformat(start_raw)
                end_value = datetime.fromisoformat(end_raw)
    if start_value is None or end_value is None:
        return None

    attendees_raw = payload.get("attendees")
    attendees: list[str] = []
    if isinstance(attendees_raw, list):
        for entry in cast(list[object], attendees_raw):
            if isinstance(entry, str):
                attendees.append(entry)
            else:
                entry_mapping = _mapping(entry)
                if entry_mapping is None:
                    continue
                email = entry_mapping.get("email")
                if isinstance(email, str):
                    attendees.append(email)

    recurrence_raw = payload.get("recurrence")
    recurrence: str | None = recurrence_raw if isinstance(recurrence_raw, str) else None
    location_raw = payload.get("location")
    description_raw = payload.get("description")
    response_raw = payload.get("response_status")
    policy_raw = payload.get("notification_policy")
    try:
        return CalendarEvent(
            account_id=account_id,
            calendar_id=calendar_id,
            provider_event_id=raw_id if isinstance(raw_id, str) else None,
            version=raw_version if isinstance(raw_version, str) else None,
            title=title_raw,
            start=start_value,
            end=end_value,
            timezone=start_timezone,
            all_day=all_day,
            location=location_raw if isinstance(location_raw, str) else None,
            description=description_raw if isinstance(description_raw, str) else None,
            attendees=tuple(attendees),
            recurrence=recurrence,
            response_status=response_raw if isinstance(response_raw, str) else None,
            notification_policy=policy_raw if isinstance(policy_raw, str) else "none",
        )
    except CalendarContractError:
        return None


def _event_arguments(event: CalendarEvent) -> dict[str, Any]:
    resolved = resolve_event_times(event)
    if event.all_day:
        start_payload: dict[str, str] = {"date": resolved.start_local}
        end_payload: dict[str, str] = {"date": resolved.end_local}
    else:
        start_payload = {
            "dateTime": resolved.start_local,
            "timeZone": event.timezone,
        }
        end_payload = {
            "dateTime": resolved.end_local,
            "timeZone": event.timezone,
        }
    return {
        "title": event.title,
        "start": start_payload,
        "end": end_payload,
        "timezone": event.timezone,
        "all_day": event.all_day,
        "location": event.location,
        "description": event.description,
        "attendees": list(event.attendees),
        "recurrence": event.recurrence,
        "notification_policy": event.notification_policy,
    }


class GoogleCalendarConnector:
    """Google Calendar MCP connector over an injected bounded tool invoker."""

    def __init__(
        self,
        binding: AccountBinding,
        invoke: GoogleToolInvoker,
        quota: ConnectorQuota,
        *,
        trusted_confirmation: TrustedConfirmation | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if binding.provider != "google":
            raise GoogleCalendarError("Google calendar connector requires a google binding")
        try:
            ProviderDataPolicy().validate_requested_scopes("google", binding.granted_scopes)
        except ScopePolicyError as exc:
            raise GoogleCalendarScopeError("Google binding requests a prohibited scope") from exc
        self._binding = binding
        self._invoke = invoke
        self._quota = quota
        self._trusted_confirmation = trusted_confirmation
        self._clock = clock or (lambda: datetime.now(UTC))

    @property
    def binding(self) -> AccountBinding:
        return self._binding

    def _has_scope(self, accepted_tokens: frozenset[str]) -> bool:
        return any(_scope_token(scope) in accepted_tokens for scope in self._binding.granted_scopes)

    async def _call_tool(self, tool: str, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """Acquire a quota permit per call and invoke the MCP tool."""

        semantics = tool_semantics(tool)
        if semantics.side_effect is SideEffect.READ_ONLY:
            if not self._has_scope(_READ_SCOPE_TOKENS):
                raise GoogleCalendarScopeError("calendar read scope is required")
        elif not self._has_scope(_WRITE_SCOPE_TOKENS):
            raise GoogleCalendarScopeError("calendar write scope is required")
        permit = await self._quota.acquire(self._binding.account_key, tool)
        try:
            raw = await self._invoke(tool, arguments)
        finally:
            permit.release()
        payload = _mapping(raw)
        if payload is None:
            raise GoogleCalendarError("Google Calendar MCP tool returned a non-object result")
        return payload

    async def _invoke_write(
        self, tool: str, arguments: Mapping[str, Any]
    ) -> tuple[Mapping[str, Any] | None, str | None]:
        """Invoke a write tool, handling provider elicitation once.

        Returns ``(payload, denial_receipt)``. A transport failure leaves
        ``payload`` None without a denial receipt to signal an ambiguous send.
        """

        try:
            response = await self._call_tool(tool, arguments)
        except QuotaExhaustedError:
            raise
        except GoogleCalendarScopeError:
            raise
        except (TimeoutError, OSError):
            return None, None
        except GoogleCalendarError:
            return None, None
        if self._elicitation_required(response):
            if self._trusted_confirmation is None or not self._trusted_confirmation(
                tool, arguments
            ):
                return None, "provider_confirmation_required"
            try:
                response = await self._call_tool(tool, arguments)
            except QuotaExhaustedError:
                raise
            except GoogleCalendarScopeError:
                raise
            except (TimeoutError, OSError):
                return None, None
            except GoogleCalendarError:
                return None, None
            if self._elicitation_required(response):
                return None, "provider_confirmation_required"
        return response, None

    @staticmethod
    def _elicitation_required(response: Mapping[str, Any]) -> bool:
        return (
            response.get("elicitation_required") is True
            or response.get("status") == "elicitation_required"
            or response.get("status") == "confirmation_required"
        )

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    async def list_calendars(self) -> tuple[CalendarBinding, ...]:
        """List calendars exposed by the authorized Google account."""

        try:
            response = await self._call_tool("list_calendars", {})
        except QuotaExhaustedError:
            raise
        except (TimeoutError, OSError, GoogleCalendarError) as exc:
            raise GoogleCalendarError("list_calendars failed") from exc
        raw_items = response.get("calendars")
        if not isinstance(raw_items, list):
            raise GoogleCalendarError("list_calendars response lacks calendars")
        bindings: list[CalendarBinding] = []
        for item in cast(list[object], raw_items)[:_MAX_EVENT_LIST]:
            payload = _mapping(item)
            if payload is None:
                continue
            calendar_id = (
                payload.get("calendar_id")
                if isinstance(payload.get("calendar_id"), str)
                else payload.get("id")
            )
            name = (
                payload.get("display_name")
                if isinstance(payload.get("display_name"), str)
                else payload.get("summary")
            )
            timezone = payload.get("timezone")
            access_role = payload.get("access_role")
            if not isinstance(calendar_id, str) or not isinstance(name, str):
                continue
            try:
                bindings.append(
                    CalendarBinding(
                        account_id=self._binding.account_id,
                        calendar_id=calendar_id,
                        display_name=name,
                        timezone=timezone if isinstance(timezone, str) else "UTC",
                        access_role=access_role if isinstance(access_role, str) else "reader",
                    )
                )
            except CalendarContractError:
                continue
        return tuple(bindings)

    async def _read_events(
        self, tool: str, arguments: Mapping[str, Any], calendar_id: str, timezone: str
    ) -> tuple[CalendarEvent, ...]:
        try:
            response = await self._call_tool(tool, arguments)
        except QuotaExhaustedError:
            raise
        except (TimeoutError, OSError, GoogleCalendarError) as exc:
            raise GoogleCalendarError(f"{tool} failed") from exc
        raw_items = response.get("events")
        if not isinstance(raw_items, list):
            raise GoogleCalendarError(f"{tool} response lacks events")
        events: list[CalendarEvent] = []
        for item in cast(list[object], raw_items)[:_MAX_EVENT_LIST]:
            event = _parse_event(
                item,
                account_id=self._binding.account_id,
                calendar_id=calendar_id,
                fallback_timezone=timezone,
            )
            if event is not None:
                events.append(event)
        return tuple(events)

    async def list_events(
        self,
        calendar_id: str,
        query: AvailabilityQuery,
    ) -> tuple[CalendarEvent, ...]:
        """List events for one explicit calendar over the bounded query window."""

        if query.account_id != self._binding.account_id:
            raise GoogleCalendarError("availability query belongs to a different account")
        if calendar_id not in query.calendar_ids:
            raise GoogleCalendarError("calendar_id is not part of the availability query")
        arguments: dict[str, Any] = {
            "calendar_id": calendar_id,
            "time_min": query.time_min.astimezone(UTC).isoformat(),
            "time_max": query.time_max.astimezone(UTC).isoformat(),
            "timezone": query.timezone,
        }
        return await self._read_events("list_events", arguments, calendar_id, query.timezone)

    async def search_events(
        self,
        calendar_id: str,
        *,
        query_text: str,
        timezone: str,
    ) -> tuple[CalendarEvent, ...]:
        """Search events by bounded text within one explicit calendar."""

        if not query_text.strip() or len(query_text) > 512 or "\x00" in query_text:
            raise GoogleCalendarError("search query must be bounded non-empty text")
        arguments = {
            "calendar_id": calendar_id,
            "query": query_text,
            "timezone": timezone,
        }
        return await self._read_events("search_events", arguments, calendar_id, timezone)

    async def get_event(
        self, calendar_id: str, event_id: str, *, timezone: str = "UTC"
    ) -> CalendarEvent | None:
        """Fetch one event or return None when the provider reports not found."""

        arguments = {"calendar_id": calendar_id, "event_id": event_id}
        response = await self._call_tool("get_event", arguments)
        if response.get("found") is False or response.get("event") is None:
            return None
        raw_event = response.get("event")
        parsed = _parse_event(
            raw_event,
            account_id=self._binding.account_id,
            calendar_id=calendar_id,
            fallback_timezone=timezone,
        )
        return parsed

    async def suggest_time(self, query: AvailabilityQuery) -> AvailabilitySnapshot:
        """Return a best-effort availability snapshot; partial data is unknown."""

        if query.account_id != self._binding.account_id:
            raise GoogleCalendarError("availability query belongs to a different account")
        arguments: dict[str, Any] = {
            "calendar_ids": list(query.calendar_ids),
            "time_min": query.time_min.astimezone(UTC).isoformat(),
            "time_max": query.time_max.astimezone(UTC).isoformat(),
            "timezone": query.timezone,
            "participant_refs": list(query.participant_refs),
        }
        try:
            response = await self._call_tool("suggest_time", arguments)
        except QuotaExhaustedError:
            raise
        except (TimeoutError, OSError, GoogleCalendarError) as exc:
            raise GoogleCalendarError("suggest_time failed") from exc
        retrieved_at = self._clock()
        busy: list[BusyInterval] = []
        raw_busy = response.get("busy")
        if isinstance(raw_busy, list):
            for item in cast(list[object], raw_busy):
                interval = _mapping(item)
                if interval is None:
                    continue
                start_raw = interval.get("start")
                end_raw = interval.get("end")
                if not isinstance(start_raw, str) or not isinstance(end_raw, str):
                    continue
                try:
                    start_dt = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
                    end_dt = datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
                    if start_dt.tzinfo is None or end_dt.tzinfo is None:
                        continue
                    busy.append(
                        BusyInterval(
                            start=start_dt.astimezone(UTC),
                            end=end_dt.astimezone(UTC),
                        )
                    )
                except (ValueError, CalendarContractError):
                    continue
        completeness_raw = response.get("completeness")
        completeness = (
            "complete"
            if completeness_raw == "complete" and response.get("busy_complete") is not False
            else "unknown"
        )
        return AvailabilitySnapshot(
            busy_intervals=tuple(busy),
            source="google_calendar_mcp:suggest_time",
            completeness=completeness,
            retrieved_at=retrieved_at,
        )

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def _authorize_mutation(
        self,
        binding: CalendarBinding,
        mutation: EventMutation,
    ) -> EventResult | None:
        """Validate account/calendar binding, scope and approved preview digest."""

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

    async def _version_conflict(
        self,
        binding: CalendarBinding,
        mutation: EventMutation,
        *,
        tool: str,
    ) -> EventResult | None:
        """Read the current provider version; require an exact expected version."""

        if mutation.event_id is None:
            return EventResult(state=EventState.DENIED, receipt="event_id_required")
        arguments = {"calendar_id": binding.calendar_id, "event_id": mutation.event_id}
        try:
            response = await self._call_tool(tool, arguments)
        except QuotaExhaustedError:
            raise
        except GoogleCalendarScopeError:
            raise
        except (TimeoutError, OSError, GoogleCalendarError):
            return EventResult(state=EventState.UNKNOWN, receipt="version_check_unknown")
        raw_event = _mapping(response.get("event"))
        if raw_event is None or response.get("found") is False:
            return EventResult(state=EventState.FAILED, receipt="event_not_found")
        current_version_raw = (
            raw_event.get("version")
            if isinstance(raw_event.get("version"), str)
            else raw_event.get("etag")
        )
        current_version = current_version_raw if isinstance(current_version_raw, str) else None
        if current_version is not None and (
            mutation.expected_version is None or mutation.expected_version != current_version
        ):
            return EventResult(state=EventState.CONFLICT, receipt="stale_version")
        return None

    async def apply_mutation(
        self,
        binding: CalendarBinding,
        mutation: EventMutation,
        *,
        effect_id: UUID | None = None,
    ) -> EventResult:
        """Create, update or cancel exactly one approved event."""

        denied = self._authorize_mutation(binding, mutation)
        if denied is not None:
            return denied

        if mutation.operation == "create":
            tool = "create_event"
        elif mutation.operation == "update":
            tool = "update_event"
        else:
            tool = "delete_event"

        if mutation.operation in {"update", "cancel"}:
            version_problem = await self._version_conflict(binding, mutation, tool="get_event")
            if version_problem is not None:
                return version_problem

        arguments: dict[str, Any] = {
            "calendar_id": binding.calendar_id,
            "notify_attendees": mutation.notify_attendees,
            "occurrence_scope": mutation.occurrence_scope,
            "approved_digest": mutation.approved_digest,
        }
        if effect_id is not None:
            arguments["effect_id"] = str(effect_id)
        if mutation.event_id is not None:
            arguments["event_id"] = mutation.event_id
        if mutation.expected_version is not None:
            arguments["expected_version"] = mutation.expected_version
        if mutation.event_fields is not None:
            arguments["event"] = _event_arguments(mutation.event_fields)

        response, denial = await self._invoke_write(tool, arguments)
        if denial is not None:
            return EventResult(state=EventState.DENIED, receipt=denial)
        if response is None:
            return EventResult(state=EventState.UNKNOWN, receipt="dispatch_uncertain")

        raw_status = response.get("status")
        if raw_status == "unsupported":
            return EventResult(state=EventState.UNSUPPORTED, receipt="provider_unsupported")
        if raw_status in {"conflict", "stale_version"}:
            return EventResult(state=EventState.CONFLICT, receipt="stale_version")

        event_payload = _mapping(response.get("event"))
        if event_payload is None:
            return EventResult(state=EventState.UNKNOWN, receipt="unexpected_response")
        raw_id = event_payload.get("id")
        if not isinstance(raw_id, str) or not raw_id:
            raw_id = event_payload.get("provider_event_id")
        if not isinstance(raw_id, str) or not raw_id:
            return EventResult(state=EventState.UNKNOWN, receipt="missing_provider_event_id")
        raw_version = event_payload.get("version")
        if not isinstance(raw_version, str):
            raw_version = event_payload.get("etag")
        version = raw_version if isinstance(raw_version, str) else None
        state = {
            "create": EventState.CONFIRMED,
            "update": EventState.UPDATED,
            "cancel": EventState.CANCELLED,
        }[mutation.operation]
        return EventResult(
            state=state,
            provider_event_id=raw_id,
            version=version,
            receipt=f"google-calendar-mcp:{tool}:{raw_id}",
        )

    async def reconcile_create(
        self,
        binding: CalendarBinding,
        mutation: EventMutation,
        *,
        effect_id: UUID | None = None,
    ) -> EventResult:
        """Reconcile an ambiguous create by exact title+start+calendar match.

        Never asserts that the event exists: zero or multiple matches stay
        UNKNOWN, and no second event is created.
        """

        del effect_id
        if mutation.operation != "create" or mutation.event_fields is None:
            return EventResult(state=EventState.DENIED, receipt="not_a_create")
        if mutation.account_id != binding.account_id or mutation.calendar_id != binding.calendar_id:
            return EventResult(state=EventState.DENIED, receipt="binding_mismatch")
        if not self._has_scope(_READ_SCOPE_TOKENS):
            return EventResult(state=EventState.DENIED, receipt="scope_required")
        expected = mutation.event_fields
        resolved = resolve_event_times(expected)
        try:
            events = await self.search_events(
                binding.calendar_id,
                query_text=expected.title,
                timezone=expected.timezone,
            )
        except QuotaExhaustedError:
            raise
        except GoogleCalendarError:
            return EventResult(state=EventState.UNKNOWN, receipt="reconcile_unavailable")
        matches: list[CalendarEvent] = []
        for event in events:
            if event.title != expected.title:
                continue
            if event.calendar_id != binding.calendar_id:
                continue
            if event.all_day != expected.all_day:
                continue
            event_resolved = resolve_event_times(event)
            if event_resolved.start_local != resolved.start_local:
                continue
            matches.append(event)
        if len(matches) != 1:
            return EventResult(state=EventState.UNKNOWN, receipt="reconcile_inconclusive")
        match = matches[0]
        return EventResult(
            state=EventState.CONFIRMED,
            provider_event_id=match.provider_event_id,
            version=match.version,
            receipt=f"google-calendar-mcp:reconciled:{match.provider_event_id or ''}",
        )


__all__ = [
    "GOOGLE_CALENDAR_TOOL_SEMANTICS",
    "WRITE_TOOLS",
    "CalendarEffectExecutor",
    "GoogleCalendarConnector",
    "GoogleCalendarError",
    "GoogleCalendarScopeError",
    "GoogleToolInvoker",
    "TrustedConfirmation",
    "tool_requires_approval",
    "tool_semantics",
]
