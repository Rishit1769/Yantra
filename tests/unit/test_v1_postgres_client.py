"""Offline contract tests for the v1 PostgreSQL persistence wire client.

Every case uses ``httpx.MockTransport`` only. There is no live endpoint, no
PostgreSQL connection and no real credential. The fixture token exists solely to
prove it never appears in a URL, representation or public error.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

import httpx
import pytest

from yantra.core.errors import RecordNotFoundError, StorageConflictError
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import MessageRole, ProvenanceSource
from yantra.core.states import RunState
from yantra.storage.postgres_client import (
    AdmissionEventReference,
    PostgresAuthorizationError,
    PostgresConflictError,
    PostgresNotFoundError,
    PostgresProtocolError,
    PostgresRequestError,
    PostgresServiceClient,
    PostgresTimeoutError,
    PostgresTransportError,
    PostgresUnavailableError,
    ServiceCapabilities,
    ServiceCheckpoint,
    ServiceEvent,
    ServiceHealth,
    ServiceMessage,
    ServiceRun,
    ServiceSession,
    ServiceTransitionResult,
    TransitionCheckpointReference,
)

BASE_URL = "https://persistence.fixture.test"
TOKEN = "fixture-workload-token-not-real"
CANARY = "fixture-response-canary-must-not-leak"
RECORDED_AT = "2026-12-02T00:00:00+00:00"

OWNER_ID = UUID("11111111-1111-4111-8111-111111111111")
TENANT_ID = UUID("22222222-2222-4222-8222-222222222222")
OTHER_OWNER_ID = UUID("33333333-3333-4333-8333-333333333333")
INSTANCE_ID = UUID("44444444-4444-4444-8444-444444444444")
SESSION_ID = UUID("55555555-5555-4555-8555-555555555555")
RUN_ID = UUID("66666666-6666-4666-8666-666666666666")
MESSAGE_ID = UUID("77777777-7777-4777-8777-777777777777")
EVENT_ID = UUID("88888888-8888-4888-8888-888888888888")
CHECKPOINT_ID = UUID("99999999-9999-4999-8999-999999999999")

PRINCIPAL = Principal(
    owner_id=OWNER_ID,
    tenant_id=TENANT_ID,
    instance_id=INSTANCE_ID,
    channel="test",
    policy_ref="test:none",
    trust_level=TrustLevel.STANDARD,
)

Handler = Callable[[httpx.Request], httpx.Response]
AsyncHandler = Callable[[httpx.Request], Awaitable[httpx.Response]]


def _session_payload(
    *,
    session_id: UUID = SESSION_ID,
    owner_id: UUID = OWNER_ID,
    tenant_id: UUID = TENANT_ID,
) -> dict[str, Any]:
    return {
        "schemaVersion": "1",
        "session": {
            "sessionId": str(session_id),
            "ownerId": str(owner_id),
            "tenantId": str(tenant_id),
            "version": 0,
            "retentionPolicy": "standard",
            "createdAt": RECORDED_AT,
            "updatedAt": RECORDED_AT,
        },
    }


def _message_payload(
    *,
    message_id: UUID = MESSAGE_ID,
    session_id: UUID = SESSION_ID,
    ordinal: int = 1,
    run_id: UUID | None = None,
) -> dict[str, Any]:
    return {
        "schemaVersion": "1",
        "message": {
            "messageId": str(message_id),
            "sessionId": str(session_id),
            "runId": None if run_id is None else str(run_id),
            "ordinal": ordinal,
            "role": "user",
            "contentRef": "artifact:sha256:" + "a" * 64,
            "provenance": "user",
            "sensitivity": "internal",
            "createdAt": RECORDED_AT,
        },
    }


def _run_payload(
    *,
    run_id: UUID = RUN_ID,
    session_id: UUID = SESSION_ID,
    owner_id: UUID = OWNER_ID,
    tenant_id: UUID = TENANT_ID,
    state: str = "created",
    state_version: int = 0,
    event_cursor: int = 1,
) -> dict[str, Any]:
    return {
        "schemaVersion": "1",
        "run": {
            "runId": str(run_id),
            "sessionId": str(session_id),
            "ownerId": str(owner_id),
            "tenantId": str(tenant_id),
            "definitionVersion": "definition:v1",
            "state": state,
            "stateVersion": state_version,
            "deadline": None,
            "budget": {"tokens": 1024},
            "eventCursor": event_cursor,
            "createdAt": RECORDED_AT,
            "updatedAt": RECORDED_AT,
        },
    }


def _event_payload(
    *,
    event_id: UUID = EVENT_ID,
    run_id: UUID = RUN_ID,
    session_id: UUID = SESSION_ID,
    sequence: int = 2,
    event_type: str = "run.transition",
) -> dict[str, Any]:
    return {
        "schemaVersion": "1",
        "event": {
            "eventId": str(event_id),
            "runId": str(run_id),
            "sessionId": str(session_id),
            "sequence": sequence,
            "type": event_type,
            "schemaVersion": "1",
            "occurredAt": RECORDED_AT,
            "actor": "host",
            "payloadRef": "artifact:sha256:" + "b" * 64,
        },
    }


def _transition_payload(
    *,
    state: str = "ready",
    version: int = 1,
    event_sequence: int = 2,
    checkpoint_id: UUID | None = None,
    replayed: bool = False,
) -> dict[str, Any]:
    return {
        "schemaVersion": "1",
        "transition": {
            "runId": str(RUN_ID),
            "sessionId": str(SESSION_ID),
            "state": state,
            "version": version,
            "eventSequence": event_sequence,
            "checkpointId": None if checkpoint_id is None else str(checkpoint_id),
            "idempotencyKey": "transition-key-1",
            "requestDigest": "c" * 64,
            "replayed": replayed,
            "committedAt": RECORDED_AT,
        },
    }


def _checkpoint_payload(
    *,
    checkpoint_id: UUID = CHECKPOINT_ID,
    run_id: UUID = RUN_ID,
    state_version: int = 1,
    event_cursor: int = 2,
    digest: str = "a" * 64,
    state_ref: str | None = "artifact:sha256:" + "b" * 64,
) -> dict[str, Any]:
    return {
        "schemaVersion": "1",
        "checkpoint": {
            "checkpointId": str(checkpoint_id),
            "runId": str(run_id),
            "stateVersion": state_version,
            "eventCursor": event_cursor,
            "digest": digest,
            "stateRef": state_ref,
            "createdAt": RECORDED_AT,
        },
    }


def _capabilities_payload(
    *,
    durable: bool = True,
    atomic_transitions: bool = True,
    durable_effect_journal: bool = False,
    keyword_search: bool = False,
    vector_search: bool = False,
    distributed_leases: bool = False,
    schema_version: Any = 1,
    envelope_version: str = "1",
) -> dict[str, Any]:
    return {
        "schemaVersion": envelope_version,
        "capabilities": {
            "durable": durable,
            "atomicTransitions": atomic_transitions,
            "durableEffectJournal": durable_effect_journal,
            "keywordSearch": keyword_search,
            "vectorSearch": vector_search,
            "distributedLeases": distributed_leases,
            "schemaVersion": schema_version,
        },
    }


def _client(handler: Handler | AsyncHandler) -> PostgresServiceClient:
    transport = httpx.MockTransport(cast(Any, handler))
    return PostgresServiceClient(
        BASE_URL,
        principal=PRINCIPAL,
        token_supplier=lambda: TOKEN,
        transport=transport,
    )


def _json_body(request: httpx.Request) -> dict[str, Any]:
    return json.loads(request.content)


# -- construction and transport policy --------------------------------------


@pytest.mark.parametrize(
    "base_url",
    [
        "http://persistence.fixture.test",
        "https://user:secret@persistence.fixture.test",
        "https://persistence.fixture.test?token=leak",
        "https://persistence.fixture.test#fragment",
        "https://persistence.fixture.test/prefix",
        "",
        "not-a-url",
    ],
)
def test_rejects_unsafe_base_urls(base_url: str) -> None:
    with pytest.raises(ValueError):
        PostgresServiceClient(
            base_url,
            principal=PRINCIPAL,
            token_supplier=lambda: TOKEN,
        )


def test_internal_client_denies_redirects_and_ambient_proxy_credentials() -> None:
    client = PostgresServiceClient(
        BASE_URL + "/",
        principal=PRINCIPAL,
        token_supplier=lambda: TOKEN,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
    )
    assert client.base_url == BASE_URL
    assert client.follows_redirects is False
    assert client.trusts_environment is False
    assert TOKEN not in repr(client)
    assert "Authorization" not in repr(client)


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"timeout_seconds": 0.0}, ValueError),
        ({"timeout_seconds": 301.0}, ValueError),
        ({"max_request_bytes": 0}, ValueError),
        ({"max_request_bytes": 2_000_000}, ValueError),
        ({"max_response_bytes": 0}, ValueError),
    ],
)
def test_rejects_unbounded_configuration(kwargs: dict[str, Any], expected: type[Exception]) -> None:
    with pytest.raises(expected):
        PostgresServiceClient(
            BASE_URL,
            principal=PRINCIPAL,
            token_supplier=lambda: TOKEN,
            **kwargs,
        )


# -- health, auth and redaction ---------------------------------------------


async def test_health_is_unauthenticated_and_validates_numeric_version() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["authorization"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "service": "yantra-persistence-service",
                "schemaVersion": 1,
            },
        )

    client = _client(handler)
    try:
        health = await client.health()
    finally:
        await client.aclose()

    assert isinstance(health, ServiceHealth)
    assert health.schema_version == 1
    assert seen == {"path": "/v1/health", "authorization": None}


async def test_health_rejects_an_unknown_numeric_version() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "service": "yantra-persistence-service",
                "schemaVersion": 2,
            },
        )

    client = _client(handler)
    try:
        with pytest.raises(PostgresProtocolError):
            await client.health()
    finally:
        await client.aclose()


async def test_missing_token_is_authorization_error_before_any_request() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=_session_payload())

    client = PostgresServiceClient(
        BASE_URL,
        principal=PRINCIPAL,
        token_supplier=lambda: "",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(PostgresAuthorizationError):
            await client.get_session(SESSION_ID)
    finally:
        await client.aclose()

    assert calls == []


@pytest.mark.parametrize("status", [401, 403])
async def test_service_authorization_failures_are_typed_and_redacted(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            json={"error": {"code": "unauthenticated", "message": CANARY}},
        )

    client = _client(handler)
    try:
        with pytest.raises(PostgresAuthorizationError) as raised:
            await client.get_session(SESSION_ID)
    finally:
        await client.aclose()

    error = raised.value
    assert error.http_status == status
    assert error.service_error_code == "unauthenticated"
    rendered = f"{error!s} {error!r}"
    assert CANARY not in rendered
    assert TOKEN not in rendered


async def test_unknown_service_error_code_is_discarded() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={"error": {"code": "arbitrary-server-string", "message": CANARY}},
        )

    client = _client(handler)
    try:
        with pytest.raises(PostgresConflictError) as raised:
            await client.create_session(retention_policy="standard")
    finally:
        await client.aclose()

    assert raised.value.service_error_code is None
    assert CANARY not in str(raised.value)


# -- sessions ---------------------------------------------------------------


async def test_non_uuid_identifier_cannot_change_the_authenticated_route() -> None:
    def forbidden(_request: httpx.Request) -> httpx.Response:
        pytest.fail("a request with an invalid route identifier was sent")

    async with _client(forbidden) as client:
        with pytest.raises(PostgresRequestError, match="must be a UUID"):
            await client.get_run("../../sessions")  # type: ignore[arg-type]


async def test_create_session_sends_bearer_and_principal_assertions() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["authorization"] = request.headers.get("authorization")
        seen["api_version"] = request.headers.get("x-yantra-api-version")
        seen["url"] = str(request.url)
        seen["body"] = _json_body(request)
        return httpx.Response(201, json=_session_payload())

    client = _client(handler)
    try:
        session = await client.create_session(retention_policy="standard")
    finally:
        await client.aclose()

    assert isinstance(session, ServiceSession)
    assert session.session_id == SESSION_ID
    assert seen["method"] == "POST"
    assert seen["path"] == "/v1/sessions"
    assert seen["authorization"] == f"Bearer {TOKEN}"
    assert seen["api_version"] == "1"
    assert seen["body"] == {
        "retentionPolicy": "standard",
        "ownerId": str(OWNER_ID),
        "tenantId": str(TENANT_ID),
    }
    assert TOKEN not in seen["url"]
    assert seen["url"].endswith("/v1/sessions")


async def test_get_session_maps_not_found_and_rejects_foreign_owner() -> None:
    def not_found(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"code": "not_found", "message": CANARY}})

    client = _client(not_found)
    try:
        with pytest.raises(PostgresNotFoundError) as raised:
            await client.get_session(SESSION_ID)
    finally:
        await client.aclose()

    assert isinstance(raised.value, RecordNotFoundError)
    assert raised.value.http_status == 404
    assert raised.value.service_error_code == "not_found"

    def foreign(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_session_payload(owner_id=OTHER_OWNER_ID))

    client = _client(foreign)
    try:
        with pytest.raises(PostgresAuthorizationError):
            await client.get_session(SESSION_ID)
    finally:
        await client.aclose()


async def test_session_response_shape_and_version_are_enforced() -> None:
    def wrong_version(request: httpx.Request) -> httpx.Response:
        payload = _session_payload()
        payload["schemaVersion"] = "2"
        return httpx.Response(200, json=payload)

    client = _client(wrong_version)
    try:
        with pytest.raises(PostgresProtocolError):
            await client.get_session(SESSION_ID)
    finally:
        await client.aclose()

    def unknown_field(request: httpx.Request) -> httpx.Response:
        payload = _session_payload()
        payload["session"]["unexpected"] = True
        return httpx.Response(200, json=payload)

    client = _client(unknown_field)
    try:
        with pytest.raises(PostgresProtocolError):
            await client.get_session(SESSION_ID)
    finally:
        await client.aclose()


# -- messages ---------------------------------------------------------------


async def test_append_message_uses_reference_fields_only() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = _json_body(request)
        return httpx.Response(201, json=_message_payload(run_id=RUN_ID))

    client = _client(handler)
    try:
        message = await client.append_message(
            SESSION_ID,
            message_id=MESSAGE_ID,
            role=MessageRole.USER,
            content_ref="artifact:sha256:" + "d" * 64,
            sensitivity="internal",
            provenance=ProvenanceSource.USER,
            run_id=RUN_ID,
        )
    finally:
        await client.aclose()

    assert isinstance(message, ServiceMessage)
    assert message.ordinal == 1
    assert message.run_id == RUN_ID
    assert seen["path"] == f"/v1/sessions/{SESSION_ID}/messages"
    assert seen["body"]["messageId"] == str(MESSAGE_ID)
    assert seen["body"]["contentRef"].startswith("artifact:sha256:")
    assert seen["body"]["ownerId"] == str(OWNER_ID)
    assert seen["body"]["tenantId"] == str(TENANT_ID)


async def test_list_messages_is_bounded_and_checks_count() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(
            200,
            json={
                "schemaVersion": "1",
                "sessionId": str(SESSION_ID),
                "messages": [_message_payload()["message"]],
                "count": 1,
            },
        )

    client = _client(handler)
    try:
        messages = await client.list_messages(SESSION_ID, after_ordinal=4, limit=10)
    finally:
        await client.aclose()

    assert len(messages) == 1
    assert messages[0].message_id == MESSAGE_ID
    assert seen["params"] == {"afterOrdinal": "4", "limit": "10"}

    def bad_count(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "schemaVersion": "1",
                "sessionId": str(SESSION_ID),
                "messages": [_message_payload()["message"]],
                "count": 2,
            },
        )

    client = _client(bad_count)
    try:
        with pytest.raises(PostgresProtocolError):
            await client.list_messages(SESSION_ID)
    finally:
        await client.aclose()


@pytest.mark.parametrize("limit", [0, 201, -1, True])
async def test_list_messages_rejects_out_of_range_limits(limit: int) -> None:
    client = _client(lambda request: httpx.Response(200, json={}))
    try:
        with pytest.raises(ValueError):
            await client.list_messages(SESSION_ID, limit=limit)
    finally:
        await client.aclose()


# -- runs -------------------------------------------------------------------


async def test_create_run_sends_admission_reference_and_scope() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = _json_body(request)
        return httpx.Response(201, json=_run_payload())

    client = _client(handler)
    try:
        run = await client.create_run(
            session_id=SESSION_ID,
            definition_version="definition:v1",
            run_id=RUN_ID,
            budget={"tokens": 1024},
            admission=AdmissionEventReference(
                event_id=EVENT_ID,
                occurred_at=datetime(2026, 12, 2, tzinfo=UTC),
                actor="host",
                payload_ref="artifact:sha256:" + "e" * 64,
            ),
        )
    finally:
        await client.aclose()

    assert isinstance(run, ServiceRun)
    assert run.state is RunState.CREATED
    assert run.state_version == 0
    assert seen["path"] == "/v1/runs"
    assert seen["body"]["sessionId"] == str(SESSION_ID)
    assert seen["body"]["runId"] == str(RUN_ID)
    assert seen["body"]["ownerId"] == str(OWNER_ID)
    assert seen["body"]["event"]["eventId"] == str(EVENT_ID)
    assert seen["body"]["event"]["type"] == "run.created"
    assert seen["body"]["event"]["sequence"] == 1


async def test_get_run_maps_scope_and_projections() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_run_payload(state="running", state_version=3, event_cursor=7),
        )

    client = _client(handler)
    try:
        run = await client.get_run(RUN_ID)
    finally:
        await client.aclose()

    assert run.run_id == RUN_ID
    assert run.state is RunState.RUNNING
    assert run.state_version == 3
    assert run.event_cursor == 7
    assert run.budget == {"tokens": 1024}


# -- transitions ------------------------------------------------------------


async def test_transition_run_sends_cas_event_and_checkpoint() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = _json_body(request)
        return httpx.Response(
            200,
            json=_transition_payload(checkpoint_id=CHECKPOINT_ID),
        )

    checkpoint = TransitionCheckpointReference(
        checkpoint_id=CHECKPOINT_ID,
        run_id=RUN_ID,
        state_version=1,
        event_cursor=2,
        digest="f" * 64,
        state_ref="artifact:sha256:" + "0" * 64,
    )
    client = _client(handler)
    try:
        result = await client.transition_run(
            RUN_ID,
            current_state=RunState.CREATED,
            next_state=RunState.READY,
            expected_version=0,
            expected_event_sequence=2,
            event_id=EVENT_ID,
            event_type="run.transition",
            idempotency_key="transition-key-1",
            occurred_at=datetime(2026, 12, 2, tzinfo=UTC),
            actor="host",
            payload_ref="artifact:sha256:" + "1" * 64,
            session_id=SESSION_ID,
            checkpoint=checkpoint,
        )
    finally:
        await client.aclose()

    assert isinstance(result, ServiceTransitionResult)
    assert result.state is RunState.READY
    assert result.version == 1
    assert result.checkpoint_id == CHECKPOINT_ID
    assert seen["path"] == f"/v1/runs/{RUN_ID}/transitions"
    body = seen["body"]
    assert body["currentState"] == "created"
    assert body["nextState"] == "ready"
    assert body["expectedVersion"] == 0
    assert body["expectedEventSequence"] == 2
    assert body["event"]["sequence"] == 2
    assert body["event"]["eventId"] == str(EVENT_ID)
    assert body["idempotencyKey"] == "transition-key-1"
    assert body["ownerId"] == str(OWNER_ID)
    assert body["tenantId"] == str(TENANT_ID)
    assert body["sessionId"] == str(SESSION_ID)
    assert body["checkpoint"]["checkpointId"] == str(CHECKPOINT_ID)


async def test_transition_replay_is_returned_without_retry() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=_transition_payload(replayed=True))

    client = _client(handler)
    try:
        result = await client.transition_run(
            RUN_ID,
            current_state=RunState.CREATED,
            next_state=RunState.READY,
            expected_version=0,
            expected_event_sequence=2,
            event_id=EVENT_ID,
            event_type="run.transition",
            idempotency_key="transition-key-1",
        )
    finally:
        await client.aclose()

    assert result.replayed is True
    assert len(calls) == 1


async def test_transition_rejects_a_response_that_describes_another_commit() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_transition_payload(state="running"))

    client = _client(handler)
    try:
        with pytest.raises(PostgresProtocolError):
            await client.transition_run(
                RUN_ID,
                current_state=RunState.CREATED,
                next_state=RunState.READY,
                expected_version=0,
                expected_event_sequence=2,
                event_id=EVENT_ID,
                event_type="run.transition",
                idempotency_key="transition-key-1",
            )
    finally:
        await client.aclose()


async def test_transition_conflict_maps_to_storage_conflict() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"error": {"code": "conflict", "message": CANARY}})

    client = _client(handler)
    try:
        with pytest.raises(PostgresConflictError) as raised:
            await client.transition_run(
                RUN_ID,
                current_state=RunState.CREATED,
                next_state=RunState.READY,
                expected_version=0,
                expected_event_sequence=2,
                event_id=EVENT_ID,
                event_type="run.transition",
                idempotency_key="transition-key-1",
            )
    finally:
        await client.aclose()

    assert isinstance(raised.value, StorageConflictError)
    assert raised.value.http_status == 409
    assert raised.value.service_error_code == "conflict"
    assert CANARY not in str(raised.value)


# -- events -----------------------------------------------------------------


async def test_append_and_list_events_round_trip_reference_shape() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(201, json=_event_payload())
        return httpx.Response(
            200,
            json={
                "schemaVersion": "1",
                "runId": str(RUN_ID),
                "events": [_event_payload(sequence=1, event_type="run.created")["event"]],
                "count": 1,
            },
        )

    client = _client(handler)
    try:
        event = await client.append_event(
            RUN_ID,
            event_id=EVENT_ID,
            sequence=2,
            event_type="run.transition",
            actor="host",
            payload_ref="artifact:sha256:" + "2" * 64,
        )
        events = await client.list_events(RUN_ID, after_sequence=0, limit=5)
    finally:
        await client.aclose()

    assert isinstance(event, ServiceEvent)
    assert event.sequence == 2
    post_body = _json_body(seen[0])
    assert post_body["eventId"] == str(EVENT_ID)
    assert post_body["sequence"] == 2
    assert post_body["type"] == "run.transition"
    assert post_body["ownerId"] == str(OWNER_ID)
    assert seen[1].url.path == f"/v1/runs/{RUN_ID}/events"
    assert dict(seen[1].url.params) == {"afterSequence": "0", "limit": "5"}
    assert len(events) == 1
    assert events[0].sequence == 1


# -- bounds, transport and ambiguity ---------------------------------------


async def test_response_over_the_bound_is_a_protocol_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_session_payload())

    client = PostgresServiceClient(
        BASE_URL,
        principal=PRINCIPAL,
        token_supplier=lambda: TOKEN,
        transport=httpx.MockTransport(handler),
        max_response_bytes=16,
    )
    try:
        with pytest.raises(PostgresProtocolError):
            await client.get_session(SESSION_ID)
    finally:
        await client.aclose()


async def test_request_over_the_bound_is_rejected_before_sending() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(201, json=_session_payload())

    client = PostgresServiceClient(
        BASE_URL,
        principal=PRINCIPAL,
        token_supplier=lambda: TOKEN,
        transport=httpx.MockTransport(handler),
        max_request_bytes=8,
    )
    try:
        with pytest.raises(PostgresRequestError):
            await client.create_session(retention_policy="standard")
    finally:
        await client.aclose()

    assert calls == []


async def test_redirect_response_is_not_followed() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(302, headers={"location": "https://elsewhere.test/v1/health"})

    client = _client(handler)
    try:
        with pytest.raises(PostgresProtocolError):
            await client.health()
    finally:
        await client.aclose()

    assert len(calls) == 1


async def test_unavailable_and_server_failures_are_typed() -> None:
    def unavailable(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            json={"error": {"code": "persistence_unavailable", "message": CANARY}},
        )

    client = _client(unavailable)
    try:
        with pytest.raises(PostgresUnavailableError) as raised:
            await client.get_run(RUN_ID)
    finally:
        await client.aclose()

    assert raised.value.http_status == 503
    assert raised.value.service_error_code == "persistence_unavailable"


async def test_mutation_timeout_is_ambiguous_and_is_not_retried() -> None:
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        await asyncio.sleep(0.05)
        return httpx.Response(201, json=_session_payload())

    client = PostgresServiceClient(
        BASE_URL,
        principal=PRINCIPAL,
        token_supplier=lambda: TOKEN,
        transport=httpx.MockTransport(handler),
        timeout_seconds=0.01,
    )
    try:
        with pytest.raises(PostgresTimeoutError) as raised:
            await client.create_session(retention_policy="standard")
    finally:
        await client.aclose()

    assert raised.value.operation_may_have_committed is True
    assert raised.value.retryable is False
    assert len(calls) == 1


async def test_read_timeout_is_not_reported_as_a_possible_commit() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return httpx.Response(200, json=_session_payload())

    client = PostgresServiceClient(
        BASE_URL,
        principal=PRINCIPAL,
        token_supplier=lambda: TOKEN,
        transport=httpx.MockTransport(handler),
        timeout_seconds=0.01,
    )
    try:
        with pytest.raises(PostgresTimeoutError) as raised:
            await client.get_session(SESSION_ID)
    finally:
        await client.aclose()

    assert raised.value.operation_may_have_committed is False
    assert raised.value.retryable is True


async def test_transmitted_transport_failure_is_conservatively_ambiguous() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("fixture read timeout", request=request)

    client = _client(handler)
    try:
        with pytest.raises(PostgresTimeoutError) as raised:
            await client.create_session(retention_policy="standard")
    finally:
        await client.aclose()

    assert raised.value.operation_may_have_committed is True


async def test_connect_failure_is_not_reported_as_possible_commit() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("fixture connect failure", request=request)

    client = _client(handler)
    try:
        with pytest.raises(PostgresTransportError) as raised:
            await client.create_session(retention_policy="standard")
    finally:
        await client.aclose()

    assert raised.value.operation_may_have_committed is False


async def test_http_deadline_status_preserves_mutation_ambiguity() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            408,
            json={"error": {"code": "request_timeout", "message": CANARY}},
        )

    client = _client(handler)
    try:
        with pytest.raises(PostgresTimeoutError) as raised:
            await client.create_session(retention_policy="standard")
    finally:
        await client.aclose()

    assert raised.value.http_status == 408
    assert raised.value.service_error_code == "request_timeout"
    assert raised.value.operation_may_have_committed is True


# -- workload-token deadline and syntax -------------------------------------


async def test_async_token_supplier_wait_is_bounded_and_non_committing() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(201, json=_session_payload())

    async def slow_supplier() -> str:
        await asyncio.sleep(0.3)
        return TOKEN

    client = PostgresServiceClient(
        BASE_URL,
        principal=PRINCIPAL,
        token_supplier=slow_supplier,
        transport=httpx.MockTransport(handler),
        timeout_seconds=0.05,
    )
    try:
        with pytest.raises(PostgresTimeoutError) as raised:
            await client.create_session(retention_policy="standard")
    finally:
        await client.aclose()

    # Nothing was transmitted, so a mutation cannot have committed.
    assert raised.value.operation_may_have_committed is False
    assert raised.value.retryable is True
    assert calls == []


async def test_supplier_and_request_share_one_absolute_deadline() -> None:
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        await asyncio.sleep(0.15)
        return httpx.Response(201, json=_session_payload())

    async def moderately_slow_supplier() -> str:
        await asyncio.sleep(0.15)
        return TOKEN

    # 0.15 s + 0.15 s is longer than the single 0.25 s budget; each phase alone
    # would fit, so success here would prove two separate deadlines.
    client = PostgresServiceClient(
        BASE_URL,
        principal=PRINCIPAL,
        token_supplier=moderately_slow_supplier,
        transport=httpx.MockTransport(handler),
        timeout_seconds=0.25,
    )
    try:
        with pytest.raises(PostgresTimeoutError) as raised:
            await client.create_session(retention_policy="standard")
    finally:
        await client.aclose()

    assert raised.value.operation_may_have_committed is True
    assert len(calls) == 1


async def test_supplier_raised_timeout_is_typed_and_non_committing() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(201, json=_session_payload())

    async def timed_out_supplier() -> str:
        raise TimeoutError("fixture supplier deadline")

    client = PostgresServiceClient(
        BASE_URL,
        principal=PRINCIPAL,
        token_supplier=timed_out_supplier,
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(PostgresTimeoutError) as raised:
            await client.create_session(retention_policy="standard")
    finally:
        await client.aclose()

    assert raised.value.operation_may_have_committed is False
    assert calls == []


BAD_TOKENS = [
    "",
    "token with space",
    "token\twith\ttab",
    "token\nwith\nnewline",
    "tokén",
    "\x00control",
    "a" * 8_193,
    cast(Any, b"bytes-not-str"),
    cast(Any, None),
    cast(Any, 12345),
]


@pytest.mark.parametrize("bad_token", BAD_TOKENS)
async def test_malformed_tokens_are_rejected_generically_before_sending(bad_token: Any) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=_session_payload())

    client = PostgresServiceClient(
        BASE_URL,
        principal=PRINCIPAL,
        token_supplier=lambda: bad_token,
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(PostgresAuthorizationError) as raised:
            await client.get_session(SESSION_ID)
    finally:
        await client.aclose()

    assert calls == []
    rendered = f"{raised.value!s} {raised.value!r}"
    assert "fixture" not in rendered
    if isinstance(bad_token, str) and bad_token:
        assert bad_token not in rendered


async def test_maximum_length_token_is_accepted_and_sent_once() -> None:
    seen: list[str | None] = []
    longest = "a" * 8_192

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json=_session_payload())

    client = PostgresServiceClient(
        BASE_URL,
        principal=PRINCIPAL,
        token_supplier=lambda: longest,
        transport=httpx.MockTransport(handler),
    )
    try:
        await client.get_session(SESSION_ID)
    finally:
        await client.aclose()

    assert seen == [f"Bearer {longest}"]


# -- compression, raw bounds and post-transmit uncertainty ------------------


class _ChunkedBody(httpx.AsyncByteStream):
    """Async response stream so the client's raw-byte path is exercised."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


async def test_requests_identity_encoding_and_rejects_a_compressed_response() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["accept_encoding"] = request.headers.get("accept-encoding")
        # Streamed so the fixture never decodes the body; a client that read it
        # would hit a decoding failure instead of rejecting the encoding.
        return httpx.Response(
            201,
            headers={"content-encoding": "gzip"},
            stream=_ChunkedBody([b"\x1f\x8b\x08\x00not-actually-gzip"]),
        )

    client = _client(handler)
    try:
        with pytest.raises(PostgresProtocolError) as raised:
            await client.create_session(retention_policy="standard")
    finally:
        await client.aclose()

    assert seen["accept_encoding"] == "identity"
    assert "compressed" in str(raised.value)
    # A mutation was transmitted, so the commit is uncertain even though the
    # response could not be decoded.
    assert raised.value.operation_may_have_committed is True


async def test_compressed_error_body_preserves_the_stable_status_mapping() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            headers={"content-encoding": "gzip"},
            stream=_ChunkedBody([b"\x1f\x8b\x08\x00not-actually-gzip"]),
        )

    client = _client(handler)
    try:
        with pytest.raises(PostgresConflictError) as raised:
            await client.create_session(retention_policy="standard")
    finally:
        await client.aclose()

    # The status still maps, without an optional service code from the
    # undecodable body.
    assert raised.value.http_status == 409
    assert raised.value.service_error_code is None


async def test_streamed_response_is_bounded_by_raw_bytes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=_ChunkedBody([b'{"schemaVersion":"1",', b'"x":"' + b"y" * 64]),
        )

    client = PostgresServiceClient(
        BASE_URL,
        principal=PRINCIPAL,
        token_supplier=lambda: TOKEN,
        transport=httpx.MockTransport(handler),
        max_response_bytes=32,
    )
    try:
        with pytest.raises(PostgresProtocolError) as raised:
            await client.transition_run(
                RUN_ID,
                current_state=RunState.CREATED,
                next_state=RunState.READY,
                expected_version=0,
                expected_event_sequence=2,
                event_id=EVENT_ID,
                event_type="run.transition",
                idempotency_key="transition-key-1",
            )
    finally:
        await client.aclose()

    assert raised.value.operation_may_have_committed is True


async def test_malformed_mutation_responses_report_uncertainty() -> None:
    def empty_transition(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"schemaVersion": "1", "transition": {"runId": str(RUN_ID)}},
        )

    client = _client(empty_transition)
    try:
        with pytest.raises(PostgresProtocolError) as shape:
            await client.transition_run(
                RUN_ID,
                current_state=RunState.CREATED,
                next_state=RunState.READY,
                expected_version=0,
                expected_event_sequence=2,
                event_id=EVENT_ID,
                event_type="run.transition",
                idempotency_key="transition-key-1",
            )
    finally:
        await client.aclose()

    assert shape.value.operation_may_have_committed is True
    assert CANARY not in str(shape.value)

    def invalid_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, content=b"not-json-at-all")

    client = _client(invalid_json)
    try:
        with pytest.raises(PostgresProtocolError) as malformed:
            await client.create_session(retention_policy="standard")
    finally:
        await client.aclose()

    assert malformed.value.operation_may_have_committed is True

    def oversized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json=_session_payload())

    client = PostgresServiceClient(
        BASE_URL,
        principal=PRINCIPAL,
        token_supplier=lambda: TOKEN,
        transport=httpx.MockTransport(oversized),
        max_response_bytes=16,
    )
    try:
        with pytest.raises(PostgresProtocolError) as bounded:
            await client.create_session(retention_policy="standard")
    finally:
        await client.aclose()

    assert bounded.value.operation_may_have_committed is True


async def test_malformed_read_response_is_not_reported_as_possible_commit() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json-at-all")

    client = _client(handler)
    try:
        with pytest.raises(PostgresProtocolError) as raised:
            await client.get_session(SESSION_ID)
    finally:
        await client.aclose()

    assert raised.value.operation_may_have_committed is False


# -- authenticated capability negotiation ----------------------------------


async def test_capabilities_are_authenticated_and_validated() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["method"] = request.method
        seen["authorization"] = request.headers.get("authorization")
        seen["api_version"] = request.headers.get("x-yantra-api-version")
        return httpx.Response(200, json=_capabilities_payload())

    client = _client(handler)
    try:
        capabilities = await client.get_capabilities()
    finally:
        await client.aclose()

    assert isinstance(capabilities, ServiceCapabilities)
    assert seen == {
        "path": "/v1/capabilities",
        "method": "GET",
        "authorization": f"Bearer {TOKEN}",
        "api_version": "1",
    }
    assert capabilities.durable is True
    assert capabilities.atomic_transitions is True
    assert capabilities.durable_effect_journal is False
    assert capabilities.keyword_search is False
    assert capabilities.vector_search is False
    assert capabilities.distributed_leases is False
    assert capabilities.schema_version == 1


@pytest.mark.parametrize(
    "payload",
    [
        _capabilities_payload(envelope_version="2"),
        _capabilities_payload(schema_version="1"),
        _capabilities_payload(schema_version=-1),
        {**_capabilities_payload(), "extra": True},
        {
            "schemaVersion": "1",
            "capabilities": {"durable": True, "atomicTransitions": True},
        },
    ],
)
async def test_malformed_capability_reports_are_protocol_errors(payload: dict[str, Any]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    client = _client(handler)
    try:
        with pytest.raises(PostgresProtocolError):
            await client.get_capabilities()
    finally:
        await client.aclose()


async def test_capability_negotiation_preserves_the_typed_status_mapping() -> None:
    def unavailable(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503, json={"error": {"code": "persistence_unavailable", "message": CANARY}}
        )

    client = _client(unavailable)
    try:
        with pytest.raises(PostgresUnavailableError) as raised:
            await client.get_capabilities()
    finally:
        await client.aclose()

    assert raised.value.service_error_code == "persistence_unavailable"
    assert CANARY not in f"{raised.value!s} {raised.value!r}"

    def forbidden(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": {"code": "insufficient_scope"}})

    client = _client(forbidden)
    try:
        with pytest.raises(PostgresAuthorizationError) as denied:
            await client.get_capabilities()
    finally:
        await client.aclose()

    # The authenticated route (events:read) can be refused: that is an
    # authorization failure, never an availability one.
    assert denied.value.http_status == 403


# -- exact checkpoint reads -------------------------------------------------


async def test_get_checkpoint_uses_the_fixed_scoped_route() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["authorization"] = request.headers.get("authorization")
        seen["content"] = request.content
        return httpx.Response(200, json=_checkpoint_payload())

    client = _client(handler)
    try:
        checkpoint = await client.get_checkpoint(RUN_ID, CHECKPOINT_ID)
    finally:
        await client.aclose()

    assert isinstance(checkpoint, ServiceCheckpoint)
    assert seen["method"] == "GET"
    assert seen["path"] == f"/v1/runs/{RUN_ID}/checkpoints/{CHECKPOINT_ID}"
    assert seen["authorization"] == f"Bearer {TOKEN}"
    assert seen["content"] == b""
    assert checkpoint.checkpoint_id == CHECKPOINT_ID
    assert checkpoint.run_id == RUN_ID
    assert checkpoint.state_version == 1
    assert checkpoint.event_cursor == 2
    assert checkpoint.digest == "a" * 64
    assert checkpoint.state_ref == "artifact:sha256:" + "b" * 64
    assert checkpoint.created_at == datetime(2026, 12, 2, tzinfo=UTC)


@pytest.mark.parametrize(
    "payload",
    [
        _checkpoint_payload(run_id=UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")),
        _checkpoint_payload(checkpoint_id=UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")),
    ],
)
async def test_get_checkpoint_rejects_a_reply_for_another_boundary(
    payload: dict[str, Any],
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    client = _client(handler)
    try:
        with pytest.raises(PostgresProtocolError) as raised:
            await client.get_checkpoint(RUN_ID, CHECKPOINT_ID)
    finally:
        await client.aclose()

    # A checkpoint read is never ambiguous: nothing was written.
    assert raised.value.operation_may_have_committed is False


async def test_get_checkpoint_rejects_unrepresentable_boundaries() -> None:
    def not_hex(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_checkpoint_payload(digest="z" * 64))

    client = _client(not_hex)
    try:
        with pytest.raises(PostgresProtocolError):
            await client.get_checkpoint(RUN_ID, CHECKPOINT_ID)
    finally:
        await client.aclose()

    def bad_ref(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_checkpoint_payload(state_ref="../../escape"))

    client = _client(bad_ref)
    try:
        with pytest.raises(PostgresProtocolError):
            await client.get_checkpoint(RUN_ID, CHECKPOINT_ID)
    finally:
        await client.aclose()


async def test_get_checkpoint_preserves_not_found_unavailable_and_bounds() -> None:
    def missing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"code": "not_found", "message": CANARY}})

    client = _client(missing)
    try:
        with pytest.raises(PostgresNotFoundError) as raised:
            await client.get_checkpoint(RUN_ID, CHECKPOINT_ID)
    finally:
        await client.aclose()

    assert raised.value.service_error_code == "not_found"
    assert CANARY not in f"{raised.value!s} {raised.value!r}"

    def unavailable(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"code": "persistence_unavailable"}})

    client = _client(unavailable)
    try:
        with pytest.raises(PostgresUnavailableError):
            await client.get_checkpoint(RUN_ID, CHECKPOINT_ID)
    finally:
        await client.aclose()

    def oversized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_checkpoint_payload())

    client = PostgresServiceClient(
        BASE_URL,
        principal=PRINCIPAL,
        token_supplier=lambda: TOKEN,
        transport=httpx.MockTransport(oversized),
        max_response_bytes=32,
    )
    try:
        with pytest.raises(PostgresProtocolError):
            await client.get_checkpoint(RUN_ID, CHECKPOINT_ID)
    finally:
        await client.aclose()


def test_wire_client_is_opt_in_and_models_are_reference_only() -> None:
    import yantra.storage as storage_package
    import yantra.storage.postgres_client as wire_module

    # The client is not a Storage adapter export and the wire message model has
    # no inline content field: callers cannot mistake it for the full port.
    assert "PostgresServiceClient" not in storage_package.__all__
    assert not hasattr(wire_module, "Storage")
    assert "content" not in ServiceMessage.model_fields
    assert "content_ref" in ServiceMessage.model_fields
