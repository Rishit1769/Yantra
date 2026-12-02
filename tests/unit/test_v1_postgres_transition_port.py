"""Offline contract tests for the service-backed atomic transition port.

Every case uses ``httpx.MockTransport`` only. No service, PostgreSQL instance or
real credential is involved. The fixture token exists solely to prove it is
never required for the port's own validation paths.

These tests pin the delta between the shared transition contract and the
versioned wire API: the host principal is exact, versions/cursors/event identity
are sent unchanged, the admission boundary at sequence 1 is explicit, the
payload reference is bound to the canonical event, a returned result is verified
before it is mapped, and an unconfirmed mutation never looks like a failure.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

import httpx
import pytest

from yantra.core.errors import RecordNotFoundError, StorageConflictError
from yantra.core.events import RunTransitionEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.core.states import RunState
from yantra.storage.postgres_client import PostgresServiceClient
from yantra.storage.postgres_transitions import (
    PersistenceBackendUnavailableError,
    PersistenceTransitionOutcomeUnknownError,
    PostgresTransitionPort,
    canonical_event_reference,
)
from yantra.storage.transitions import (
    IdempotencyConflictError,
    PersistenceCapabilityError,
    PersistenceSchemaError,
    PersistenceTransitionError,
    PersistenceTransitionPort,
    TransitionCheckpoint,
    TransitionRequest,
    TransitionResult,
)

BASE_URL = "https://persistence.fixture.test"
TOKEN = "fixture-workload-token-not-real"
RECORDED_AT = "2026-12-02T00:00:00+00:00"
OCCURRED_AT = datetime(2026, 12, 2, tzinfo=UTC)
CHECKPOINT_DIGEST = "c" * 64

OWNER_ID = UUID("11111111-1111-4111-8111-111111111111")
TENANT_ID = UUID("22222222-2222-4222-8222-222222222222")
INSTANCE_ID = UUID("44444444-4444-4444-8444-444444444444")
OTHER_OWNER_ID = UUID("33333333-3333-4333-8333-333333333333")
SESSION_ID = UUID("55555555-5555-4555-8555-555555555555")
RUN_ID = UUID("66666666-6666-4666-8666-666666666666")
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

OTHER_PRINCIPAL = Principal(
    owner_id=OTHER_OWNER_ID,
    tenant_id=OTHER_OWNER_ID,
    instance_id=INSTANCE_ID,
    channel="test",
    policy_ref="test:none",
    trust_level=TrustLevel.STANDARD,
)

TransitionBehavior = Callable[[dict[str, Any]], httpx.Response]


def _capabilities_payload(
    *,
    durable: bool = True,
    atomic_transitions: bool = True,
    durable_effect_journal: bool = False,
    keyword_search: bool = False,
    vector_search: bool = False,
    distributed_leases: bool = False,
    schema_version: int = 1,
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


def _checkpoint_payload(
    *,
    checkpoint_id: UUID = CHECKPOINT_ID,
    run_id: UUID = RUN_ID,
    state_version: int = 1,
    event_cursor: int = 2,
    digest: str = CHECKPOINT_DIGEST,
    state_ref: str | None = "artifact:sha256:" + "d" * 64,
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


def _transition_payload(
    *,
    state: str = "ready",
    version: int = 1,
    event_sequence: int = 2,
    checkpoint_id: UUID | None = None,
    idempotency_key: str = "transition-key-1",
    replayed: bool = False,
    committed_at: str = RECORDED_AT,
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
            "idempotencyKey": idempotency_key,
            "requestDigest": "c" * 64,
            "replayed": replayed,
            "committedAt": committed_at,
        },
    }


class _Service:
    """Minimal mock of the routes the port uses."""

    def __init__(self, *, schema_version: int = 1) -> None:
        self.schema_version = schema_version
        self.capabilities_status = 200
        self.capabilities_calls = 0
        self.capabilities_body: dict[str, Any] | None = None
        self.capabilities_authorization: list[str | None] = []
        self.transition_bodies: list[dict[str, Any]] = []
        self.checkpoint_status = 200
        self.checkpoint_body: dict[str, Any] | None = None
        self.checkpoint_paths: list[str] = []
        self.behavior: TransitionBehavior | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/capabilities":
            self.capabilities_calls += 1
            self.capabilities_authorization.append(request.headers.get("authorization"))
            if self.capabilities_status != 200:
                return httpx.Response(
                    self.capabilities_status,
                    json={"error": {"code": "persistence_unavailable"}},
                )
            return httpx.Response(
                200,
                json=self.capabilities_body
                or _capabilities_payload(schema_version=self.schema_version),
            )
        if "/checkpoints/" in path:
            self.checkpoint_paths.append(path)
            if self.checkpoint_status != 200:
                return httpx.Response(
                    self.checkpoint_status,
                    json={"error": {"code": "not_found"}},
                )
            return httpx.Response(200, json=self.checkpoint_body or _checkpoint_payload())
        if path.endswith("/transitions"):
            body = cast("dict[str, Any]", json.loads(request.content))
            self.transition_bodies.append(body)
            if self.behavior is not None:
                return self.behavior(body)
            checkpoint = body.get("checkpoint")
            return httpx.Response(
                200,
                json=_transition_payload(
                    state=str(body["nextState"]),
                    version=cast(int, body["nextVersion"]),
                    event_sequence=cast(int, body["expectedEventSequence"]),
                    checkpoint_id=(
                        None
                        if not isinstance(checkpoint, dict)
                        else UUID(cast("dict[str, Any]", checkpoint)["checkpointId"])
                    ),
                    idempotency_key=str(body["idempotencyKey"]),
                ),
            )
        return httpx.Response(404, json={"error": {"code": "not_found"}})


def _client(service: _Service) -> PostgresServiceClient:
    return PostgresServiceClient(
        BASE_URL,
        principal=PRINCIPAL,
        token_supplier=lambda: TOKEN,
        transport=httpx.MockTransport(cast(Any, service)),
    )


def _checkpoint(
    *, run_id: UUID = RUN_ID, state_version: int = 1, event_cursor: int = 2
) -> TransitionCheckpoint:
    return TransitionCheckpoint(
        checkpoint_id=CHECKPOINT_ID,
        run_id=run_id,
        state_version=state_version,
        event_cursor=event_cursor,
        digest=CHECKPOINT_DIGEST,
        state_ref="artifact:sha256:" + "d" * 64,
    )


def _request(
    *,
    principal: Principal = PRINCIPAL,
    sequence: int = 2,
    expected_version: int = 0,
    current_state: RunState = RunState.CREATED,
    next_state: RunState = RunState.READY,
    activity: str = "start",
    idempotency_key: str = "transition-key-1",
    checkpoint: TransitionCheckpoint | None = None,
) -> TransitionRequest:
    return TransitionRequest.for_principal(
        principal,
        session_id=SESSION_ID,
        run_id=RUN_ID,
        current_state=current_state,
        next_state=next_state,
        expected_version=expected_version,
        next_version=expected_version + 1,
        expected_event_sequence=sequence,
        event=RunTransitionEvent(
            event_id=EVENT_ID,
            session_id=SESSION_ID,
            run_id=RUN_ID,
            sequence=sequence,
            occurred_at=OCCURRED_AT,
            activity=activity,
            state=next_state,
        ),
        idempotency_key=idempotency_key,
        checkpoint=checkpoint,
    )


# -- capabilities -----------------------------------------------------------


async def test_capabilities_report_only_verified_transition_guarantees() -> None:
    service = _Service()
    client = _client(service)
    port = PostgresTransitionPort(client)
    try:
        assert isinstance(port, PersistenceTransitionPort)
        capabilities = await port.capabilities()
    finally:
        await client.aclose()
    # A server may expose features this adapter does not implement.
    service.capabilities_body = _capabilities_payload()
    for feature in ("durableEffectJournal", "keywordSearch", "vectorSearch", "distributedLeases"):
        service.capabilities_body["capabilities"][feature] = True

    assert capabilities.durable is True
    assert capabilities.atomic_transitions is True
    assert capabilities.transitions_supported is True
    assert capabilities.schema_version == 1
    # The port must not claim the effect journal, search or leases.
    assert capabilities.durable_effect_journal is False
    assert capabilities.keyword_search is False
    assert capabilities.vector_search is False
    assert capabilities.distributed_leases is False
    # Negotiation is authenticated: the workload token is presented, and the
    # unauthenticated readiness route is not used as a capability source.
    assert service.capabilities_calls == 1
    assert service.capabilities_authorization == [f"Bearer {TOKEN}"]


async def test_unknown_schema_is_refused_before_the_mutation() -> None:
    service = _Service(schema_version=2)
    client = _client(service)
    port = PostgresTransitionPort(client)
    try:
        with pytest.raises(PersistenceSchemaError):
            await port.capabilities()
        with pytest.raises(PersistenceSchemaError):
            await port.transition(_request())
    finally:
        await client.aclose()

    assert service.transition_bodies == []


async def test_malformed_capability_report_is_a_schema_error() -> None:
    service = _Service()
    service.capabilities_body = {"schemaVersion": "1", "capabilities": {"durable": True}}
    client = _client(service)
    port = PostgresTransitionPort(client)
    try:
        with pytest.raises(PersistenceSchemaError):
            await port.capabilities()
        with pytest.raises(PersistenceSchemaError):
            await port.transition(_request())
    finally:
        await client.aclose()

    assert service.transition_bodies == []


@pytest.mark.parametrize(
    "reported",
    [
        {"durable": False},
        {"atomic_transitions": False},
        {"durable": False, "atomic_transitions": False},
    ],
)
async def test_non_durable_or_non_atomic_reports_are_refused_before_the_write(
    reported: dict[str, Any],
) -> None:
    service = _Service()
    service.capabilities_body = _capabilities_payload(**reported)
    produced: list[Any] = []

    def producer(event: Any) -> str:
        produced.append(event)
        return "artifact:fixture"

    client = _client(service)
    port = PostgresTransitionPort(client, event_reference_producer=producer)
    try:
        with pytest.raises(PersistenceCapabilityError):
            await port.capabilities()
        with pytest.raises(PersistenceCapabilityError):
            await port.transition(_request())
    finally:
        await client.aclose()

    # Neither the mutation nor the trusted payload producer was reached: a
    # report this port cannot honour is refused before admission.
    assert service.transition_bodies == []
    assert produced == []


async def test_unavailable_capabilities_block_the_write_and_the_producer() -> None:
    service = _Service()
    service.capabilities_status = 503
    produced: list[Any] = []

    def producer(event: Any) -> str:
        produced.append(event)
        return "artifact:fixture"

    client = _client(service)
    port = PostgresTransitionPort(client, event_reference_producer=producer)
    try:
        with pytest.raises(PersistenceBackendUnavailableError):
            await port.transition(_request())
    finally:
        await client.aclose()

    assert service.transition_bodies == []
    assert produced == []


async def test_rejected_capability_scope_is_not_reported_as_unavailable() -> None:
    service = _Service()
    service.capabilities_status = 403
    client = _client(service)
    port = PostgresTransitionPort(client)
    try:
        with pytest.raises(PersistenceTransitionError) as raised:
            await port.capabilities()
    finally:
        await client.aclose()

    assert not isinstance(raised.value, PersistenceBackendUnavailableError)
    assert service.transition_bodies == []


# -- exact checkpoint reads -------------------------------------------------


async def test_read_checkpoint_maps_the_exact_committed_boundary() -> None:
    service = _Service()
    client = _client(service)
    port = PostgresTransitionPort(client)
    try:
        checkpoint = await port.read_checkpoint(RUN_ID, CHECKPOINT_ID)
    finally:
        await client.aclose()

    assert service.checkpoint_paths == [f"/v1/runs/{RUN_ID}/checkpoints/{CHECKPOINT_ID}"]
    assert checkpoint == TransitionCheckpoint(
        checkpoint_id=CHECKPOINT_ID,
        run_id=RUN_ID,
        state_version=1,
        event_cursor=2,
        digest=CHECKPOINT_DIGEST,
        state_ref="artifact:sha256:" + "d" * 64,
    )


async def test_read_checkpoint_rejects_a_boundary_outside_the_requested_scope() -> None:
    service = _Service()
    service.checkpoint_body = _checkpoint_payload(run_id=OTHER_OWNER_ID)
    client = _client(service)
    port = PostgresTransitionPort(client)
    try:
        with pytest.raises(PersistenceSchemaError):
            await port.read_checkpoint(RUN_ID, CHECKPOINT_ID)
    finally:
        await client.aclose()


async def test_read_checkpoint_preserves_typed_failures() -> None:
    service = _Service()
    client = _client(service)
    port = PostgresTransitionPort(client)
    try:
        service.checkpoint_status = 404
        with pytest.raises(RecordNotFoundError):
            await port.read_checkpoint(RUN_ID, CHECKPOINT_ID)

        service.checkpoint_status = 403
        with pytest.raises(PersistenceTransitionError) as denied:
            await port.read_checkpoint(RUN_ID, CHECKPOINT_ID)
        assert not isinstance(denied.value, PersistenceBackendUnavailableError)

        service.checkpoint_status = 503
        with pytest.raises(PersistenceBackendUnavailableError):
            await port.read_checkpoint(RUN_ID, CHECKPOINT_ID)

        service.checkpoint_status = 200
        service.checkpoint_body = {
            "schemaVersion": "1",
            "checkpoint": {"checkpointId": str(CHECKPOINT_ID), "runId": str(RUN_ID)},
        }
        with pytest.raises(PersistenceSchemaError):
            await port.read_checkpoint(RUN_ID, CHECKPOINT_ID)

        service.checkpoint_body = _checkpoint_payload(digest="not-a-digest")
        with pytest.raises(PersistenceSchemaError):
            await port.read_checkpoint(RUN_ID, CHECKPOINT_ID)
    finally:
        await client.aclose()


async def test_read_checkpoint_refuses_a_non_uuid_route_identifier() -> None:
    service = _Service()
    client = _client(service)
    port = PostgresTransitionPort(client)
    try:
        with pytest.raises(PersistenceTransitionError):
            await port.read_checkpoint(cast(Any, "../../sessions"), CHECKPOINT_ID)
    finally:
        await client.aclose()

    assert service.checkpoint_paths == []


# -- happy path -------------------------------------------------------------


async def test_transition_sends_the_exact_request_and_maps_the_result() -> None:
    service = _Service()
    client = _client(service)
    port = PostgresTransitionPort(client)
    request = _request()
    try:
        result = await port.transition(request)
    finally:
        await client.aclose()

    assert service.capabilities_calls == 1
    assert len(service.transition_bodies) == 1
    body = service.transition_bodies[0]
    assert body["ownerId"] == str(OWNER_ID)
    assert body["tenantId"] == str(TENANT_ID)
    assert body["sessionId"] == str(SESSION_ID)
    assert body["currentState"] == "created"
    assert body["nextState"] == "ready"
    assert body["expectedVersion"] == 0
    assert body["nextVersion"] == 1
    assert body["expectedEventSequence"] == 2
    assert body["idempotencyKey"] == "transition-key-1"
    assert body["event"]["eventId"] == str(EVENT_ID)
    assert body["event"]["sequence"] == 2
    assert body["event"]["type"] == "run.transition"
    assert str(body["event"]["occurredAt"]).startswith("2026-12-02T00:00:00")
    assert body["event"]["payloadRef"] == canonical_event_reference(request.event)
    assert "checkpoint" not in body

    assert isinstance(result, TransitionResult)
    assert result.owner_id == OWNER_ID
    assert result.session_id == SESSION_ID
    assert result.run_id == RUN_ID
    assert result.state is RunState.READY
    assert result.version == 1
    assert result.event_sequence == 2
    assert result.checkpoint_id is None
    assert result.idempotency_key == "transition-key-1"
    assert result.request_digest == request.request_digest
    assert result.replayed is False
    assert result.committed_at == datetime(2026, 12, 2, tzinfo=UTC)


async def test_checkpoint_reference_is_preserved() -> None:
    service = _Service()
    client = _client(service)
    port = PostgresTransitionPort(client)
    safe_point = _checkpoint()
    request = _request(checkpoint=safe_point)
    try:
        result = await port.transition(request)
    finally:
        await client.aclose()

    body = service.transition_bodies[0]
    assert body["checkpoint"] == {
        "checkpointId": str(CHECKPOINT_ID),
        "runId": str(RUN_ID),
        "stateVersion": 1,
        "eventCursor": 2,
        "digest": CHECKPOINT_DIGEST,
        "stateRef": "artifact:sha256:" + "d" * 64,
    }
    assert result.checkpoint_id == CHECKPOINT_ID


# -- principal, bounds and provisioning boundary ----------------------------


async def test_foreign_principal_is_refused_before_any_request() -> None:
    service = _Service()
    client = _client(service)
    port = PostgresTransitionPort(client)
    try:
        with pytest.raises(PersistenceTransitionError):
            await port.transition(_request(principal=OTHER_PRINCIPAL))
    finally:
        await client.aclose()

    assert service.capabilities_calls == 0
    assert service.transition_bodies == []


async def test_sequence_one_is_refused_without_shifting_the_cursor() -> None:
    service = _Service()
    client = _client(service)
    port = PostgresTransitionPort(client)
    try:
        with pytest.raises(PersistenceTransitionError) as raised:
            await port.transition(_request(sequence=1))
    finally:
        await client.aclose()

    assert "admission" in str(raised.value)
    assert service.capabilities_calls == 0
    assert service.transition_bodies == []


# -- conflicts --------------------------------------------------------------


async def test_stale_version_maps_to_a_storage_conflict() -> None:
    service = _Service()
    service.behavior = lambda body: httpx.Response(
        409, json={"error": {"code": "conflict", "message": "fixture"}}
    )
    client = _client(service)
    port = PostgresTransitionPort(client)
    request = _request(
        expected_version=1,
        current_state=RunState.READY,
        next_state=RunState.RUNNING,
        sequence=3,
    )
    try:
        with pytest.raises(StorageConflictError) as raised:
            await port.transition(request)
    finally:
        await client.aclose()

    # The remote service conflates stale state and key reuse into one 409, so
    # the port must not claim the more specific idempotency conflict.
    assert not isinstance(raised.value, IdempotencyConflictError)
    assert len(service.transition_bodies) == 1
    assert service.transition_bodies[0]["expectedVersion"] == 1
    assert service.transition_bodies[0]["expectedEventSequence"] == 3


async def test_stale_cursor_is_sent_unchanged_and_maps_to_a_conflict() -> None:
    service = _Service()
    service.behavior = lambda body: httpx.Response(
        409, json={"error": {"code": "conflict", "message": "fixture"}}
    )
    client = _client(service)
    port = PostgresTransitionPort(client)
    request = _request(
        expected_version=1,
        current_state=RunState.READY,
        next_state=RunState.RUNNING,
        sequence=4,
    )
    try:
        with pytest.raises(StorageConflictError):
            await port.transition(request)
    finally:
        await client.aclose()

    # A wrong cursor is never rewritten to the service's next sequence.
    assert service.transition_bodies[0]["expectedEventSequence"] == 4
    assert service.transition_bodies[0]["event"]["sequence"] == 4


async def test_missing_run_maps_to_not_found() -> None:
    service = _Service()
    service.behavior = lambda body: httpx.Response(
        404, json={"error": {"code": "not_found", "message": "fixture"}}
    )
    client = _client(service)
    port = PostgresTransitionPort(client)
    try:
        with pytest.raises(RecordNotFoundError):
            await port.transition(_request())
    finally:
        await client.aclose()


# -- exact replay and changed payload ---------------------------------------


async def test_exact_replay_returns_the_original_result() -> None:
    service = _Service()
    service.behavior = lambda body: httpx.Response(
        200,
        json=_transition_payload(
            state="ready",
            version=1,
            event_sequence=2,
            idempotency_key="transition-key-1",
            replayed=True,
            committed_at="2026-12-01T09:30:00+00:00",
        ),
    )
    client = _client(service)
    port = PostgresTransitionPort(client)
    request = _request()
    try:
        result = await port.transition(request)
    finally:
        await client.aclose()

    assert len(service.transition_bodies) == 1
    assert result.replayed is True
    assert result.version == 1
    assert result.committed_at == datetime(2026, 12, 1, 9, 30, tzinfo=UTC)


async def test_changed_canonical_payload_changes_the_reference_and_conflicts() -> None:
    service = _Service()
    calls = {"count": 0}

    def behavior(body: dict[str, Any]) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(
                200,
                json=_transition_payload(
                    state="ready",
                    version=1,
                    event_sequence=2,
                    idempotency_key=str(body["idempotencyKey"]),
                ),
            )
        # The service compares its own canonical digest: a reused key with a
        # changed canonical request is a conflict, never a replay.
        return httpx.Response(409, json={"error": {"code": "conflict", "message": "fixture"}})

    service.behavior = behavior
    client = _client(service)
    port = PostgresTransitionPort(client)
    first = _request(activity="start")
    second = _request(activity="resume")
    try:
        first_result = await port.transition(first)
        with pytest.raises(StorageConflictError):
            await port.transition(second)
    finally:
        await client.aclose()

    first_ref = service.transition_bodies[0]["event"]["payloadRef"]
    second_ref = service.transition_bodies[1]["event"]["payloadRef"]
    assert first_ref != second_ref
    assert first_result.replayed is False


# -- returned-result verification -------------------------------------------


async def test_remote_result_mismatch_is_an_unconfirmed_outcome() -> None:
    service = _Service()
    # The wire-visible fields match, but the service reports a checkpoint that
    # the request never asked for.
    service.behavior = lambda body: httpx.Response(
        200,
        json=_transition_payload(checkpoint_id=CHECKPOINT_ID),
    )
    client = _client(service)
    port = PostgresTransitionPort(client)
    try:
        with pytest.raises(PersistenceTransitionOutcomeUnknownError) as raised:
            await port.transition(_request())
    finally:
        await client.aclose()

    assert raised.value.operation_may_have_committed is True
    assert raised.value.retryable is False


async def test_remote_state_mismatch_is_an_unconfirmed_outcome() -> None:
    service = _Service()
    service.behavior = lambda body: httpx.Response(200, json=_transition_payload(state="running"))
    client = _client(service)
    port = PostgresTransitionPort(client)
    try:
        with pytest.raises(PersistenceTransitionOutcomeUnknownError) as raised:
            await port.transition(_request())
    finally:
        await client.aclose()

    assert raised.value.operation_may_have_committed is True


# -- availability, unknown outcomes and no downgrade ------------------------


async def test_unavailable_backend_is_typed_and_not_downgraded() -> None:
    service = _Service()
    service.capabilities_status = 503
    client = _client(service)
    port = PostgresTransitionPort(client)
    try:
        with pytest.raises(PersistenceBackendUnavailableError):
            await port.capabilities()
        with pytest.raises(PersistenceBackendUnavailableError):
            await port.transition(_request())
    finally:
        await client.aclose()

    # No mutation was attempted, and no local substitute result was produced.
    assert service.transition_bodies == []


async def test_unavailable_transition_is_not_downgraded_to_another_backend() -> None:
    service = _Service()
    service.behavior = lambda body: httpx.Response(
        503, json={"error": {"code": "persistence_unavailable", "message": "fixture"}}
    )
    client = _client(service)
    port = PostgresTransitionPort(client)
    try:
        with pytest.raises(PersistenceBackendUnavailableError):
            await port.transition(_request())
    finally:
        await client.aclose()

    assert len(service.transition_bodies) == 1


async def test_unconfirmed_outcomes_preserve_commit_ambiguity() -> None:
    def timeout_behavior(body: dict[str, Any]) -> httpx.Response:
        raise httpx.ReadTimeout("fixture read timeout")

    timed_out = _Service()
    timed_out.behavior = timeout_behavior
    client = _client(timed_out)
    port = PostgresTransitionPort(client)
    try:
        with pytest.raises(PersistenceTransitionOutcomeUnknownError) as raised:
            await port.transition(_request())
    finally:
        await client.aclose()
    assert raised.value.operation_may_have_committed is True
    assert raised.value.retryable is False

    def connect_behavior(body: dict[str, Any]) -> httpx.Response:
        raise httpx.ConnectError("fixture connect failure")

    unreachable = _Service()
    unreachable.behavior = connect_behavior
    client = _client(unreachable)
    port = PostgresTransitionPort(client)
    try:
        with pytest.raises(PersistenceTransitionOutcomeUnknownError) as raised:
            await port.transition(_request())
    finally:
        await client.aclose()
    # A connect failure cannot have committed, so a retry is safe.
    assert raised.value.operation_may_have_committed is False
    assert raised.value.retryable is True

    malformed = _Service()
    malformed.behavior = lambda body: httpx.Response(200, content=b"not-json-at-all")
    client = _client(malformed)
    port = PostgresTransitionPort(client)
    try:
        with pytest.raises(PersistenceTransitionOutcomeUnknownError) as raised:
            await port.transition(_request())
    finally:
        await client.aclose()
    assert raised.value.operation_may_have_committed is True


# -- injected event reference producer --------------------------------------


async def test_trusted_producer_reference_is_used_verbatim() -> None:
    service = _Service()
    produced: list[Any] = []
    reference = "artifact:sha256:" + "e" * 64

    async def producer(event: Any) -> str:
        produced.append(event)
        return reference

    client = _client(service)
    port = PostgresTransitionPort(client, event_reference_producer=producer)
    request = _request()
    try:
        await port.transition(request)
    finally:
        await client.aclose()

    assert produced == [request.event]
    assert service.transition_bodies[0]["event"]["payloadRef"] == (
        f"{canonical_event_reference(request.event)}:{reference}"
    )


async def test_static_locator_does_not_hide_a_changed_canonical_payload() -> None:
    service = _Service()
    client = _client(service)
    locator = "artifact:fixture"
    port = PostgresTransitionPort(client, event_reference_producer=lambda event: locator)
    try:
        await port.transition(_request(activity="start"))
        await port.transition(_request(activity="resume"))
    finally:
        await client.aclose()

    first = service.transition_bodies[0]["event"]["payloadRef"]
    second = service.transition_bodies[1]["event"]["payloadRef"]
    assert first.endswith(f":{locator}") and second.endswith(f":{locator}")
    assert first != second


@pytest.mark.parametrize(
    "reference",
    [
        "",
        "no-scheme-separator",
        "Event:sha256:" + "f" * 64,
        "event:" + "x" * 512,
        cast(Any, 42),
    ],
)
async def test_unsupported_producer_reference_is_refused_before_any_request(
    reference: Any,
) -> None:
    service = _Service()
    client = _client(service)
    port = PostgresTransitionPort(client, event_reference_producer=lambda event: reference)
    try:
        with pytest.raises(PersistenceTransitionError):
            await port.transition(_request())
    finally:
        await client.aclose()

    # Negotiation succeeded before the producer was consulted; the invalid
    # reference is then refused without any mutation.
    assert service.capabilities_calls == 1
    assert service.transition_bodies == []
