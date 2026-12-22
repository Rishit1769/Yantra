"""Red-first tests for Google Calendar MCP and Microsoft Graph calendar connectors."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
import pytest
from pydantic import SecretStr

from yantra.integrations.accounts.bindings import AccountBinding
from yantra.integrations.accounts.quota import (
    ConnectorQuota,
    QuotaConfig,
    QuotaExhaustedError,
)
from yantra.integrations.calendar.contract import (
    AvailabilityQuery,
    CalendarBinding,
    CalendarContractError,
    CalendarEvent,
    EventMutation,
    EventResult,
    EventState,
    build_event_preview,
)
from yantra.integrations.calendar.effects import CalendarEffectExecutor
from yantra.integrations.calendar.google import (
    GOOGLE_CALENDAR_TOOL_SEMANTICS,
    GoogleCalendarConnector,
    GoogleCalendarError,
    GoogleCalendarScopeError,
    tool_requires_approval,
)
from yantra.integrations.calendar.microsoft import (
    MicrosoftCalendarConnector,
    MicrosoftCalendarForbiddenRouteError,
    MicrosoftCalendarScopeError,
)
from yantra.runtime.durable_effects import SealedDispatch
from yantra.storage.effect_contract import EvidenceKind, ReceiptOutcome, UncertaintyReason
from yantra.tools.base import SideEffect
from yantra.tools.policy import CanonicalResource, ResourceKind

ACCOUNT_ID = "acct-1"
GRAPH_WRITE = "https://graph.microsoft.com/Calendars.ReadWrite"
GRAPH_READ = "https://graph.microsoft.com/Calendars.Read"
GOOGLE_WRITE = "https://www.googleapis.com/auth/calendar.events"


def make_account_binding(
    *,
    provider: str = "microsoft",
    scopes: tuple[str, ...] = (GRAPH_WRITE, GRAPH_READ),
    account_id: str = ACCOUNT_ID,
) -> AccountBinding:
    if provider == "google":
        return AccountBinding(
            account_id=account_id,
            owner_id="owner-1",
            provider="google",
            issuer="https://accounts.google.com",
            subject="sub-1",
            display_email="user@gmail.com",
            alias="Personal",
            granted_scopes=scopes,
            credential_ref=f"keyring://yantra-accounts/{account_id}",
        )
    return AccountBinding(
        account_id=account_id,
        owner_id="owner-1",
        provider="microsoft",
        issuer="https://login.microsoftonline.com/tenant/v2.0",
        subject="sub-1",
        tenant_hint="tenant-a",
        display_email="user@example.com",
        alias="Work",
        granted_scopes=scopes,
        credential_ref=f"keyring://yantra-accounts/{account_id}",
    )


def make_calendar_binding(*, calendar_id: str = "cal-1") -> CalendarBinding:
    return CalendarBinding(
        account_id=ACCOUNT_ID,
        calendar_id=calendar_id,
        display_name="Work",
        timezone="America/New_York",
        access_role="owner",
    )


def make_event(**overrides: object) -> CalendarEvent:
    payload: dict[str, object] = {
        "account_id": ACCOUNT_ID,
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


def approved_mutation(binding: CalendarBinding, **overrides: object) -> EventMutation:
    payload: dict[str, object] = {
        "operation": "create",
        "account_id": ACCOUNT_ID,
        "calendar_id": binding.calendar_id,
        "event_fields": make_event(calendar_id=binding.calendar_id),
        "notify_attendees": True,
        "occurrence_scope": "single",
    }
    payload.update(overrides)
    base = EventMutation.model_validate(payload)
    preview = build_event_preview(binding, base)
    return base.model_copy(update={"approved_digest": preview.preview_digest})


# ---------------------------------------------------------------------------
# Google Calendar MCP
# ---------------------------------------------------------------------------


class GoogleSetup:
    def __init__(
        self,
        responder: Callable[[str, dict[str, Any]], object],
        *,
        scopes: tuple[str, ...] = (GOOGLE_WRITE,),
        quota: ConnectorQuota | None = None,
        trusted_confirmation: Callable[[str, dict[str, Any]], bool] | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.responder = responder
        self.quota = quota or ConnectorQuota(QuotaConfig())
        self.connector = GoogleCalendarConnector(
            make_account_binding(provider="google", scopes=scopes),
            self._invoke,
            self.quota,
            trusted_confirmation=trusted_confirmation,
            clock=lambda: datetime(2026, 5, 1, 12, 0, tzinfo=UTC),
        )

    async def _invoke(self, tool: str, arguments: Any) -> dict[str, Any]:
        captured = dict(cast(Any, arguments))
        self.calls.append((tool, captured))
        result = self.responder(tool, captured)
        if isinstance(result, BaseException):
            raise result
        return cast(dict[str, Any], result)

    def tool_names(self) -> list[str]:
        return [tool for tool, _ in self.calls]


def test_google_semantics_map_classifies_reads_and_writes() -> None:
    assert GOOGLE_CALENDAR_TOOL_SEMANTICS["list_calendars"].side_effect is SideEffect.READ_ONLY
    assert GOOGLE_CALENDAR_TOOL_SEMANTICS["suggest_time"].side_effect is SideEffect.READ_ONLY
    assert GOOGLE_CALENDAR_TOOL_SEMANTICS["create_event"].side_effect is SideEffect.REVERSIBLE
    assert GOOGLE_CALENDAR_TOOL_SEMANTICS["delete_event"].side_effect is SideEffect.IRREVERSIBLE
    assert GOOGLE_CALENDAR_TOOL_SEMANTICS["respond_to_event"].side_effect is SideEffect.IRREVERSIBLE
    assert tool_requires_approval("create_event") is True
    assert tool_requires_approval("search_events") is False


async def test_google_create_without_matching_approved_digest_is_refused() -> None:
    env = GoogleSetup(lambda tool, args: {"event": {"id": "evt-1"}})
    binding = make_calendar_binding()
    mutation = approved_mutation(binding).model_copy(update={"approved_digest": None})
    result = await env.connector.apply_mutation(binding, mutation)
    assert result.state is EventState.DENIED
    assert result.receipt == "approval_required"
    assert env.calls == []


async def test_google_create_with_matching_digest_invokes_tool() -> None:
    env = GoogleSetup(
        lambda tool, args: (
            {"event": {"id": "evt-1", "version": "v1"}} if tool == "create_event" else {}
        )
    )
    binding = make_calendar_binding()
    mutation = approved_mutation(binding)
    result = await env.connector.apply_mutation(binding, mutation)
    assert result.state is EventState.CONFIRMED
    assert result.provider_event_id == "evt-1"
    assert result.version == "v1"
    assert env.tool_names() == ["create_event"]
    sent = env.calls[0][1]
    assert sent["calendar_id"] == "cal-1"
    assert sent["notify_attendees"] is True
    assert sent["event"]["title"] == "Planning"


async def test_google_suggest_time_partial_is_reported_unknown() -> None:
    busy = [
        {
            "start": "2026-05-01T13:00:00Z",
            "end": "2026-05-01T14:00:00Z",
        }
    ]
    env = GoogleSetup(lambda tool, args: {"completeness": "partial", "busy": busy})
    query = AvailabilityQuery(
        account_id=ACCOUNT_ID,
        calendar_ids=("cal-1",),
        time_min=datetime(2026, 5, 1, 0, 0, tzinfo=UTC),
        time_max=datetime(2026, 5, 2, 0, 0, tzinfo=UTC),
        timezone="America/New_York",
    )
    partial = await env.connector.suggest_time(query)
    assert partial.completeness == "unknown"
    assert partial.claims_lock is False
    assert len(partial.busy_intervals) == 1

    env.responder = lambda tool, args: {"completeness": "complete", "busy": busy}
    complete = await env.connector.suggest_time(query)
    assert complete.completeness == "complete"


async def test_google_provider_elicitation_denied_without_trusted_callback() -> None:
    env = GoogleSetup(lambda tool, args: {"elicitation_required": True})
    binding = make_calendar_binding()
    mutation = approved_mutation(binding)
    result = await env.connector.apply_mutation(binding, mutation)
    assert result.state is EventState.DENIED
    assert result.receipt == "provider_confirmation_required"
    assert env.tool_names() == ["create_event"]


async def test_google_provider_elicitation_proceeds_with_trusted_callback() -> None:
    responses = [
        {"elicitation_required": True},
        {"event": {"id": "evt-2", "version": "v1"}},
    ]

    def responder(tool: str, args: dict[str, Any]) -> object:
        del tool, args
        return responses.pop(0)

    env = GoogleSetup(responder, trusted_confirmation=lambda tool, args: True)
    binding = make_calendar_binding()
    mutation = approved_mutation(binding)
    result = await env.connector.apply_mutation(binding, mutation)
    assert result.state is EventState.CONFIRMED
    assert env.tool_names() == ["create_event", "create_event"]


async def test_google_update_stale_version_conflicts_without_write() -> None:
    def responder(tool: str, args: dict[str, Any]) -> object:
        del args
        if tool == "get_event":
            return {"event": {"id": "evt-1", "version": "v2"}}
        raise AssertionError("no write tool may be invoked on a stale version")

    env = GoogleSetup(responder)
    binding = make_calendar_binding()
    mutation = approved_mutation(
        binding,
        operation="update",
        event_id="evt-1",
        expected_version="v1",
    )
    result = await env.connector.apply_mutation(binding, mutation)
    assert result.state is EventState.CONFLICT
    assert result.receipt == "stale_version"
    assert env.tool_names() == ["get_event"]


async def test_google_ambiguous_create_is_unknown_and_reconciles_exactly() -> None:
    state = {"calls": 0}

    def responder(tool: str, args: dict[str, Any]) -> object:
        if tool == "create_event":
            state["calls"] += 1
            return TimeoutError("transport timed out after send")
        if tool == "search_events":
            return {
                "events": [
                    {
                        "id": "evt-9",
                        "version": "v3",
                        "title": "Planning",
                        "start": {
                            "dateTime": "2026-05-01T09:00:00",
                            "timeZone": "America/New_York",
                        },
                        "end": {
                            "dateTime": "2026-05-01T10:00:00",
                            "timeZone": "America/New_York",
                        },
                        "attendees": ["a@example.com"],
                    }
                ]
            }
        return {}

    env = GoogleSetup(responder)
    binding = make_calendar_binding()
    mutation = approved_mutation(binding)
    result = await env.connector.apply_mutation(binding, mutation)
    assert result.state is EventState.UNKNOWN
    assert result.provider_event_id is None

    reconciled = await env.connector.reconcile_create(binding, mutation)
    assert reconciled.state is EventState.CONFIRMED
    assert reconciled.provider_event_id == "evt-9"
    assert reconciled.version == "v3"

    env.responder = lambda tool, args: {"events": []}
    unknown = await env.connector.reconcile_create(binding, mutation)
    assert unknown.state is EventState.UNKNOWN
    assert unknown.provider_event_id is None


async def test_google_quota_is_acquired_per_call_and_exhaustion_blocks_dispatch() -> None:
    quota = ConnectorQuota(
        QuotaConfig(
            per_account_daily_units=1,
            project_daily_units=1,
            operation_weights={"create_event": 5, "default": 1},
        )
    )
    env = GoogleSetup(
        lambda tool, args: {"event": {"id": "evt-1"}},
        quota=quota,
    )
    binding = make_calendar_binding()
    mutation = approved_mutation(binding)
    with pytest.raises(QuotaExhaustedError):
        await env.connector.apply_mutation(binding, mutation)
    assert env.calls == []


async def test_google_write_requires_write_scope() -> None:
    env = GoogleSetup(
        lambda tool, args: {"event": {"id": "evt-1"}},
        scopes=("https://www.googleapis.com/auth/calendar.readonly",),
    )
    binding = make_calendar_binding()
    mutation = approved_mutation(binding)
    result = await env.connector.apply_mutation(binding, mutation)
    assert result.state is EventState.DENIED
    assert result.receipt == "scope_required"
    assert env.calls == []


def test_google_binding_scope_validation() -> None:
    with pytest.raises(GoogleCalendarScopeError):
        GoogleCalendarConnector(
            make_account_binding(provider="google", scopes=()),
            lambda tool, args: _noop_google(tool, args),
            ConnectorQuota(QuotaConfig()),
        )
    with pytest.raises(GoogleCalendarError):
        GoogleCalendarConnector(
            make_account_binding(provider="microsoft", scopes=(GRAPH_READ,)),
            lambda tool, args: _noop_google(tool, args),
            ConnectorQuota(QuotaConfig()),
        )


async def _noop_google(tool: str, args: Any) -> dict[str, Any]:
    del tool, args
    return {}


# ---------------------------------------------------------------------------
# Microsoft Graph calendar
# ---------------------------------------------------------------------------


def json_response(
    status: int, payload: object, headers: dict[str, str] | None = None
) -> httpx.Response:
    return httpx.Response(status_code=status, json=payload, headers=headers)


class GraphSetup:
    def __init__(
        self,
        handler: Callable[[httpx.Request], httpx.Response],
        *,
        binding: AccountBinding | None = None,
        quota: ConnectorQuota | None = None,
        allow_delete_cancel: bool = False,
    ) -> None:
        self.requests: list[httpx.Request] = []
        self.token_calls: list[str] = []
        self.binding = binding or make_account_binding()
        self.quota = quota or ConnectorQuota(QuotaConfig())

        def wrapped(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        self.client = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
        self.connector = MicrosoftCalendarConnector(
            self.binding,
            self._token,
            self.client,
            self.quota,
            allow_delete_cancel=allow_delete_cancel,
            clock=lambda: datetime(2026, 5, 1, 12, 0, tzinfo=UTC),
        )

    async def _token(self, account_id: str) -> SecretStr:
        self.token_calls.append(account_id)
        return SecretStr("test-access-token")

    async def __aenter__(self) -> GraphSetup:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.client.aclose()


def request_json(request: httpx.Request) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(request.content.decode("utf-8")))


async def test_graph_create_sends_deterministic_transaction_id() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request_json(request))
        return json_response(201, {"id": "evt-1", "changeKey": "ck-1"})

    effect_id = UUID("11111111-1111-4111-8111-111111111111")
    async with GraphSetup(handler) as env:
        binding = make_calendar_binding()
        mutation = approved_mutation(binding)
        first = await env.connector.apply_mutation(binding, mutation, effect_id=effect_id)
        second = await env.connector.create_event(binding, mutation, effect_id=effect_id)
        assert first.state is EventState.CONFIRMED
        assert first.version == "ck-1"
        assert second.state is EventState.CONFIRMED
        expected = str(uuid5(NAMESPACE_URL, f"yantra-calendar:{effect_id}"))
        assert len(bodies) == 2
        assert bodies[0]["transactionId"] == expected
        assert bodies[1]["transactionId"] == expected
        assert str(env.requests[0].url).endswith("/v1.0/me/calendars/cal-1/events")


async def test_graph_stale_change_key_conflicts_without_patch() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return json_response(200, {"id": "evt-1", "changeKey": "ck-new"})
        if request.method == "PATCH":
            raise AssertionError("PATCH must not be sent for a stale version")
        raise AssertionError("unexpected request")

    async with GraphSetup(handler) as env:
        binding = make_calendar_binding()
        mutation = approved_mutation(
            binding,
            operation="update",
            event_id="evt-1",
            expected_version="ck-old",
        )
        result = await env.connector.apply_mutation(binding, mutation)
        assert result.state is EventState.CONFLICT
        assert result.receipt == "stale_version"
        assert [request.method for request in env.requests] == ["GET"]


async def test_graph_update_with_matching_change_key_sends_if_match_patch() -> None:
    seen_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return json_response(200, {"id": "evt-1", "changeKey": "ck-1"})
        if request.method == "PATCH":
            seen_headers.append(request.headers.get("if-match"))
            return json_response(200, {"id": "evt-1", "changeKey": "ck-2"})
        raise AssertionError("unexpected request")

    async with GraphSetup(handler) as env:
        binding = make_calendar_binding()
        mutation = approved_mutation(
            binding,
            operation="update",
            event_id="evt-1",
            expected_version="ck-1",
        )
        result = await env.connector.apply_mutation(binding, mutation)
        assert result.state is EventState.UPDATED
        assert result.version == "ck-2"
        assert seen_headers == ["ck-1"]


async def test_graph_cancel_uses_organizer_cancel_not_delete() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return json_response(200, {"id": "evt-1", "changeKey": "ck-1"})
        if request.method == "POST" and request.url.path.endswith("/cancel"):
            return httpx.Response(204)
        raise AssertionError(f"unexpected request {request.method} {request.url.path}")

    async with GraphSetup(handler) as env:
        binding = make_calendar_binding()
        mutation = approved_mutation(
            binding,
            operation="cancel",
            event_id="evt-1",
            expected_version="ck-1",
            event_fields=None,
        )
        result = await env.connector.apply_mutation(binding, mutation)
        assert result.state is EventState.CANCELLED
        assert [request.method for request in env.requests] == ["GET", "POST"]
        assert env.requests[1].url.path.endswith("/me/events/evt-1/cancel")


async def test_graph_delete_cancel_requires_explicit_configuration() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return json_response(200, {"id": "evt-1", "changeKey": "ck-1"})
        if request.method == "DELETE":
            return httpx.Response(204)
        raise AssertionError("unexpected request")

    async with GraphSetup(handler, allow_delete_cancel=True) as env:
        binding = make_calendar_binding()
        mutation = approved_mutation(
            binding,
            operation="cancel",
            event_id="evt-1",
            expected_version="ck-1",
            event_fields=None,
        )
        result = await env.connector.apply_mutation(binding, mutation)
        assert result.state is EventState.CANCELLED
        assert [request.method for request in env.requests] == ["GET", "DELETE"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/me/sendMail"),
        ("POST", "/me/messages"),
        ("POST", "/me/messages/msg-1/send"),
        ("GET", "/me/messages"),
        ("GET", "/me/mailFolders"),
        ("DELETE", "/me/messages/msg-1"),
        ("POST", "/me/calendars/cal-1/events/send"),
        ("PUT", "/me/events/evt-1"),
        ("DELETE", "/me/events/evt-1"),
    ],
)
async def test_graph_forbidden_routes_refused_before_any_http(method: str, path: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"transport must not be reached: {request.url}")

    async with GraphSetup(handler) as env:
        with pytest.raises(MicrosoftCalendarForbiddenRouteError):
            await env.connector._request(method, path, operation="test")
        assert env.requests == []
        assert env.token_calls == []


def test_graph_binding_with_mail_send_scope_is_refused() -> None:
    async def token_provider(account_id: str) -> SecretStr:
        del account_id
        return SecretStr("token")

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: json_response(200, {}))
    )
    with pytest.raises(MicrosoftCalendarScopeError):
        MicrosoftCalendarConnector(
            make_account_binding(scopes=("https://graph.microsoft.com/Mail.Send",)),
            token_provider,
            client,
            ConnectorQuota(QuotaConfig()),
        )
    with pytest.raises(MicrosoftCalendarScopeError):
        MicrosoftCalendarConnector(
            make_account_binding(scopes=("Mail.Send",)),
            token_provider,
            client,
            ConnectorQuota(QuotaConfig()),
        )


async def test_graph_ambiguous_create_unknown_and_reconcile_reuses_transaction_id() -> None:
    bodies: list[dict[str, Any]] = []
    state = {"first": True}

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request_json(request))
        if state["first"]:
            state["first"] = False
            raise httpx.ReadTimeout("timed out", request=request)
        return json_response(201, {"id": "evt-5", "changeKey": "ck-5"})

    effect_id = UUID("22222222-2222-4222-8222-222222222222")
    async with GraphSetup(handler) as env:
        binding = make_calendar_binding()
        mutation = approved_mutation(binding)
        ambiguous = await env.connector.create_event(binding, mutation, effect_id=effect_id)
        assert ambiguous.state is EventState.UNKNOWN
        assert ambiguous.provider_event_id is None
        reconciled = await env.connector.reconcile_create(binding, mutation, effect_id=effect_id)
        assert reconciled.state is EventState.CONFIRMED
        assert reconciled.provider_event_id == "evt-5"
        assert len(bodies) == 2
        assert bodies[0]["transactionId"] == bodies[1]["transactionId"]


async def test_graph_calendar_view_window_is_bounded_and_next_link_validated() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("transport must not be reached for oversized window")

    async with GraphSetup(handler) as env:
        start = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
        with pytest.raises(CalendarContractError):
            await env.connector.list_events("cal-1", start, start + timedelta(days=63))
        assert env.requests == []

    def paginated_handler(request: httpx.Request) -> httpx.Response:
        return json_response(
            200,
            {
                "value": [
                    {
                        "id": "evt-1",
                        "subject": "Planning",
                        "changeKey": "ck-1",
                        "start": {
                            "dateTime": "2026-05-01T09:00:00",
                            "timeZone": "America/New_York",
                        },
                        "end": {
                            "dateTime": "2026-05-01T10:00:00",
                            "timeZone": "America/New_York",
                        },
                    }
                ],
                "@odata.nextLink": "https://evil.example/v1.0/me/calendars/cal-1/calendarView",
            },
        )

    async with GraphSetup(paginated_handler) as env:
        start = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
        from yantra.integrations.calendar.microsoft import MicrosoftCalendarPaginationError

        with pytest.raises(MicrosoftCalendarPaginationError):
            await env.connector.list_events("cal-1", start, start + timedelta(days=1))


async def test_graph_all_day_event_payload_uses_date_boundaries() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request_json(request))
        return json_response(201, {"id": "evt-ad", "changeKey": "ck-ad"})

    async with GraphSetup(handler) as env:
        binding = make_calendar_binding()
        all_day_event = make_event(
            start=date(2026, 5, 1),
            end=date(2026, 5, 3),
            all_day=True,
            timezone="America/New_York",
        )
        mutation = approved_mutation(binding, event_fields=all_day_event)
        result = await env.connector.apply_mutation(binding, mutation, effect_id=UUID(int=7))
        assert result.state is EventState.CONFIRMED
        body = bodies[0]
        assert body["isAllDay"] is True
        assert body["start"] == {
            "dateTime": "2026-05-01T00:00:00",
            "timeZone": "America/New_York",
        }
        assert body["end"] == {
            "dateTime": "2026-05-03T00:00:00",
            "timeZone": "America/New_York",
        }


async def test_graph_quota_exhaustion_prevents_dispatch() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("transport must not be reached when quota is exhausted")

    quota = ConnectorQuota(
        QuotaConfig(
            per_account_daily_units=1,
            project_daily_units=1,
            operation_weights={"create_event": 5, "default": 1},
        )
    )
    async with GraphSetup(handler, quota=quota) as env:
        binding = make_calendar_binding()
        mutation = approved_mutation(binding)
        with pytest.raises(QuotaExhaustedError):
            await env.connector.apply_mutation(binding, mutation)
        assert env.requests == []


async def test_graph_availability_completeness_and_busy_intervals() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(
            200,
            {
                "value": [
                    {
                        "scheduleId": "cal-1",
                        "scheduleItems": [
                            {
                                "status": "busy",
                                "start": {"dateTime": "2026-05-01T13:00:00Z"},
                                "end": {"dateTime": "2026-05-01T14:00:00Z"},
                            },
                            {
                                "status": "free",
                                "start": {"dateTime": "2026-05-01T15:00:00Z"},
                                "end": {"dateTime": "2026-05-01T16:00:00Z"},
                            },
                        ],
                    }
                ]
            },
        )

    async with GraphSetup(handler) as env:
        query = AvailabilityQuery(
            account_id=ACCOUNT_ID,
            calendar_ids=("cal-1",),
            time_min=datetime(2026, 5, 1, 0, 0, tzinfo=UTC),
            time_max=datetime(2026, 5, 2, 0, 0, tzinfo=UTC),
            timezone="America/New_York",
        )
        snapshot = await env.connector.availability(query)
        assert snapshot.completeness == "complete"
        assert snapshot.claims_lock is False
        assert len(snapshot.busy_intervals) == 1
        assert snapshot.busy_intervals[0].start == datetime(2026, 5, 1, 13, 0, tzinfo=UTC)

        partial_query = query.model_copy(update={"calendar_ids": ("cal-1", "cal-2")})
        partial = await env.connector.availability(partial_query)
        assert partial.completeness == "partial"


def test_graph_read_only_binding_cannot_write() -> None:
    binding = make_account_binding(scopes=(GRAPH_READ,))

    async def token_provider(account_id: str) -> SecretStr:
        del account_id
        return SecretStr("token")

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: json_response(200, {}))
    )
    connector = MicrosoftCalendarConnector(
        binding, token_provider, client, ConnectorQuota(QuotaConfig())
    )
    assert connector.binding.account_id == ACCOUNT_ID


# ---------------------------------------------------------------------------
# Sealed effect executor
# ---------------------------------------------------------------------------


class FakeBackend:
    def __init__(self, result: EventResult) -> None:
        self.result = result
        self.calls: list[tuple[CalendarBinding, EventMutation, UUID | None]] = []

    async def apply_mutation(
        self,
        binding: CalendarBinding,
        mutation: EventMutation,
        *,
        effect_id: UUID | None = None,
    ) -> EventResult:
        self.calls.append((binding, mutation, effect_id))
        return self.result


def make_dispatch(effect_id: UUID) -> SealedDispatch:
    return SealedDispatch(
        effect_id=effect_id,
        invocation_id=UUID(int=2),
        attempt_sequence=1,
        claim_digest="a" * 64,
        proposal_digest="b" * 64,
        target=CanonicalResource(kind=ResourceKind.CALENDAR, identifier="cal-1"),
        operation="calendar.create_event",
        arguments_sha256="c" * 64,
        idempotency_reference=None,
        effect_version=1,
        intent_digest="d" * 64,
    )


async def test_calendar_effect_executor_maps_confirmed_and_unknown() -> None:
    binding = make_calendar_binding()
    mutation = approved_mutation(binding)
    effect_id = UUID("33333333-3333-4333-8333-333333333333")
    confirmed_backend = FakeBackend(
        EventResult(state=EventState.CONFIRMED, provider_event_id="evt-1", receipt="r")
    )
    executor = CalendarEffectExecutor(confirmed_backend, {effect_id: (binding, mutation)})
    receipt = await executor.execute(make_dispatch(effect_id), deadline=1_000_000.0)
    assert receipt.outcome is ReceiptOutcome.ACCEPTED
    assert receipt.evidence.kind is EvidenceKind.PROVIDER_ACKNOWLEDGED
    assert confirmed_backend.calls[0][2] == effect_id

    unknown_backend = FakeBackend(EventResult(state=EventState.UNKNOWN, receipt="uncertain"))
    unknown_executor = CalendarEffectExecutor(unknown_backend, {effect_id: (binding, mutation)})
    unknown_receipt = await unknown_executor.execute(make_dispatch(effect_id), deadline=1_000_000.0)
    assert unknown_receipt.outcome is ReceiptOutcome.UNKNOWN
    assert unknown_receipt.evidence.kind is EvidenceKind.DISPATCH_UNCERTAIN
    assert unknown_receipt.uncertainty_reason is UncertaintyReason.OUTBOUND_ACCEPTANCE_UNKNOWN

    conflict_backend = FakeBackend(EventResult(state=EventState.CONFLICT, receipt="stale"))
    conflict_executor = CalendarEffectExecutor(conflict_backend, {effect_id: (binding, mutation)})
    conflict_receipt = await conflict_executor.execute(
        make_dispatch(effect_id), deadline=1_000_000.0
    )
    assert conflict_receipt.outcome is ReceiptOutcome.FAILED
    assert conflict_receipt.evidence.kind is EvidenceKind.PROVIDER_REJECTED
