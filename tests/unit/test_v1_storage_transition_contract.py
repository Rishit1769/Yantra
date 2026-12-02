"""Contract tests for the typed persistence transition and checkpoint boundary.

Every case is a local fixture: no database, network, credential or backend is
opened. The tests pin dream_build sections 12.1, 12.3-12.4 and 13.1 as a pure
contract; actual compare-and-set, unique event ordering, idempotent receipt
replay and rollback remain obligations of each durable adapter.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from yantra.core.errors import (
    InvalidStateTransitionError,
    StorageConflictError,
)
from yantra.core.events import RunStartedEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.core.serialization import CanonicalJSONError, CanonicalJSONLimitError
from yantra.core.states import RunState
from yantra.storage.transitions import (
    TRANSITION_REQUEST_SCHEMA_VERSION,
    IdempotencyConflictError,
    PersistenceCapabilities,
    PersistenceCapabilityError,
    PersistenceSchemaError,
    PersistenceTransitionError,
    PersistenceTransitionPort,
    TransitionCheckpoint,
    TransitionRequest,
    TransitionResult,
    decode_transition_request,
    encode_transition_request,
    resolve_idempotent_replay,
    transition_request_digest,
)

OCCURRED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
CHECKPOINT_DIGEST = "a" * 64


def principal(*, owner_id: UUID | None = None, tenant_id: UUID | None = None) -> Principal:
    owner = owner_id or uuid4()
    return Principal(
        owner_id=owner,
        tenant_id=tenant_id or owner,
        instance_id=uuid4(),
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def started_event(
    *,
    session_id: UUID,
    run_id: UUID,
    sequence: int = 1,
    occurred_at: datetime = OCCURRED_AT,
    metadata: dict[str, Any] | None = None,
    event_id: UUID | None = None,
) -> RunStartedEvent:
    return RunStartedEvent(
        event_id=event_id or uuid4(),
        session_id=session_id,
        run_id=run_id,
        sequence=sequence,
        occurred_at=occurred_at,
        metadata=metadata or {},
    )


def checkpoint(
    *, run_id: UUID, state_version: int = 1, event_cursor: int = 1
) -> TransitionCheckpoint:
    return TransitionCheckpoint(
        checkpoint_id=uuid4(),
        run_id=run_id,
        state_version=state_version,
        event_cursor=event_cursor,
        digest=CHECKPOINT_DIGEST,
        state_ref=f"artifact:sha256:{'b' * 64}",
    )


def request_fields(**overrides: Any) -> dict[str, Any]:
    owner = uuid4()
    session_id = uuid4()
    run_id = uuid4()
    fields: dict[str, Any] = {
        "owner_id": owner,
        "tenant_id": owner,
        "session_id": session_id,
        "run_id": run_id,
        "current_state": RunState.CREATED,
        "next_state": RunState.READY,
        "expected_version": 0,
        "next_version": 1,
        "expected_event_sequence": 1,
        "event": started_event(session_id=session_id, run_id=run_id),
        "idempotency_key": "transition:run:1",
    }
    fields.update(overrides)
    return fields


def transition_request(**overrides: Any) -> TransitionRequest:
    return TransitionRequest.model_validate(request_fields(**overrides))


def from_fields(fields: dict[str, Any], **overrides: Any) -> TransitionRequest:
    """Build a request that stays coherent with one fixed set of identifiers."""
    return TransitionRequest.model_validate({**fields, **overrides})


def test_request_binds_owner_session_run_versions_event_and_key() -> None:
    request = transition_request()

    assert request.schema_version == TRANSITION_REQUEST_SCHEMA_VERSION
    assert request.expected_version + 1 == request.next_version
    assert request.event.sequence == request.expected_event_sequence
    assert request.checkpoint is None
    assert request.idempotency_key == "transition:run:1"


def test_request_for_principal_binds_authenticated_identity() -> None:
    authenticated = principal()
    fields = request_fields(owner_id=authenticated.owner_id, tenant_id=authenticated.tenant_id)

    request = TransitionRequest.for_principal(
        authenticated,
        session_id=fields["session_id"],
        run_id=fields["run_id"],
        current_state=RunState.CREATED,
        next_state=RunState.READY,
        expected_version=0,
        next_version=1,
        expected_event_sequence=1,
        event=fields["event"],
        idempotency_key=fields["idempotency_key"],
    )

    assert request.owner_id == authenticated.owner_id
    assert request.tenant_id == authenticated.tenant_id
    request.require_principal(authenticated)


def test_foreign_principal_is_rejected() -> None:
    request = transition_request()

    with pytest.raises(PersistenceTransitionError):
        request.require_principal(principal())


def test_request_is_frozen_and_forbids_extra_fields() -> None:
    request = transition_request()

    with pytest.raises(ValidationError):
        request.next_version = 2  # type: ignore[misc]
    with pytest.raises(ValidationError):
        TransitionRequest.model_validate({**request_fields(), "authorized": True})


@pytest.mark.parametrize(
    "override",
    [
        {"event": started_event(session_id=uuid4(), run_id=uuid4())},
        {"checkpoint": checkpoint(run_id=uuid4())},
    ],
)
def test_inconsistent_run_or_session_is_rejected(override: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        transition_request(**override)


def test_event_session_must_match_request_session() -> None:
    fields = request_fields()
    foreign = started_event(session_id=uuid4(), run_id=fields["run_id"])

    with pytest.raises(ValidationError):
        from_fields(fields, event=foreign)


@pytest.mark.parametrize("next_version", [0, 2, 3])
def test_version_increment_must_be_exactly_one(next_version: int) -> None:
    with pytest.raises(ValidationError):
        transition_request(next_version=next_version)


def test_version_zero_requires_created_state() -> None:
    with pytest.raises(ValidationError):
        transition_request(current_state=RunState.READY)


@pytest.mark.parametrize(
    "terminal",
    [
        RunState.COMPLETED,
        RunState.FAILED,
        RunState.CANCELLED,
        RunState.BUDGET_EXHAUSTED,
        RunState.DEADLINE_EXCEEDED,
        RunState.OUTCOME_UNKNOWN,
    ],
)
def test_terminal_state_never_transitions(terminal: RunState) -> None:
    fields = request_fields()

    with pytest.raises(InvalidStateTransitionError):
        from_fields(
            fields,
            current_state=terminal,
            next_state=RunState.READY,
            expected_version=5,
            next_version=6,
            expected_event_sequence=6,
            event=started_event(
                session_id=fields["session_id"], run_id=fields["run_id"], sequence=6
            ),
        )


def test_illegal_nonterminal_transition_is_rejected() -> None:
    fields = request_fields()

    with pytest.raises(InvalidStateTransitionError):
        from_fields(
            fields,
            current_state=RunState.WAITING_FOR_MODEL,
            next_state=RunState.WAITING_FOR_TOOL,
            expected_version=2,
            next_version=3,
            expected_event_sequence=3,
            event=started_event(
                session_id=fields["session_id"], run_id=fields["run_id"], sequence=3
            ),
        )


def test_documented_nonterminal_transition_is_accepted() -> None:
    fields = request_fields()
    request = from_fields(
        fields,
        current_state=RunState.RUNNING,
        next_state=RunState.WAITING_FOR_MODEL,
        expected_version=2,
        next_version=3,
        expected_event_sequence=3,
        event=started_event(session_id=fields["session_id"], run_id=fields["run_id"], sequence=3),
    )

    assert request.next_state is RunState.WAITING_FOR_MODEL


@pytest.mark.parametrize("expected_event_sequence", [2, 5])
def test_event_sequence_must_match_expected_cursor(expected_event_sequence: int) -> None:
    with pytest.raises(ValidationError):
        transition_request(expected_event_sequence=expected_event_sequence)


def test_checkpoint_describes_the_committed_boundary() -> None:
    fields = request_fields()

    with_checkpoint = from_fields(
        fields, checkpoint=checkpoint(run_id=fields["run_id"], state_version=1, event_cursor=1)
    )
    assert with_checkpoint.checkpoint is not None

    with pytest.raises(ValidationError):
        from_fields(fields, checkpoint=checkpoint(run_id=fields["run_id"], state_version=0))
    with pytest.raises(ValidationError):
        from_fields(fields, checkpoint=checkpoint(run_id=fields["run_id"], event_cursor=2))


@pytest.mark.parametrize(
    "digest",
    ["a" * 63, "A" * 64, "sha256:" + "a" * 64, ""],
)
def test_checkpoint_digest_must_be_lowercase_sha256(digest: str) -> None:
    fields = request_fields()
    with pytest.raises(ValidationError):
        TransitionCheckpoint(
            checkpoint_id=uuid4(),
            run_id=fields["run_id"],
            state_version=1,
            event_cursor=1,
            digest=digest,
        )


@pytest.mark.parametrize(
    "state_ref",
    ["/var/lib/yantra/checkpoint.json", "artifact:", "artifact:two words", "9bad:ref"],
)
def test_checkpoint_state_reference_stays_opaque_and_bounded(state_ref: str) -> None:
    fields = request_fields()
    with pytest.raises(ValidationError):
        TransitionCheckpoint(
            checkpoint_id=uuid4(),
            run_id=fields["run_id"],
            state_version=1,
            event_cursor=1,
            digest=CHECKPOINT_DIGEST,
            state_ref=state_ref,
        )


def test_unknown_request_schema_version_is_rejected() -> None:
    with pytest.raises(ValidationError):
        transition_request(schema_version="yantra.persistence-transition.v2")


def test_decoding_rejects_unknown_schema_and_extra_fields() -> None:
    encoded = encode_transition_request(transition_request())

    with pytest.raises(ValidationError):
        decode_transition_request(encoded.replace(".v1", ".v2"))
    with pytest.raises(ValidationError):
        decode_transition_request(encoded[:-1] + ',"authorized":true}')
    with pytest.raises(CanonicalJSONError):
        decode_transition_request("[1, 2, 3]")


def test_digest_is_deterministic_for_equivalent_requests() -> None:
    fields = request_fields()
    session_id, run_id = fields["session_id"], fields["run_id"]
    event_id = uuid4()

    first = from_fields(
        fields,
        event=started_event(
            event_id=event_id,
            session_id=session_id,
            run_id=run_id,
            metadata={"a": 1, "b": {"c": 2}},
        ),
    )
    second = from_fields(
        fields,
        event=started_event(
            event_id=event_id,
            session_id=session_id,
            run_id=run_id,
            metadata={"b": {"c": 2}, "a": 1},
        ),
    )

    assert first.request_digest == second.request_digest == transition_request_digest(first)
    assert encode_transition_request(first) == encode_transition_request(second)


def test_digest_normalizes_timestamp_offset_to_the_same_instant() -> None:
    fields = request_fields()
    session_id, run_id = fields["session_id"], fields["run_id"]
    event_id = uuid4()
    ist = timezone(timedelta(hours=5, minutes=30))

    utc_request = from_fields(
        fields,
        event=started_event(
            event_id=event_id, session_id=session_id, run_id=run_id, occurred_at=OCCURRED_AT
        ),
    )
    same_instant = OCCURRED_AT.astimezone(ist)
    offset_request = from_fields(
        fields,
        event=started_event(
            event_id=event_id, session_id=session_id, run_id=run_id, occurred_at=same_instant
        ),
    )

    assert offset_request.event.occurred_at.utcoffset() == timedelta(hours=5, minutes=30)
    assert utc_request.request_digest == offset_request.request_digest


def test_changed_payload_changes_the_digest() -> None:
    fields = request_fields()
    baseline = TransitionRequest.model_validate(fields)

    changed_metadata = TransitionRequest.model_validate(
        {
            **fields,
            "event": started_event(
                session_id=fields["session_id"],
                run_id=fields["run_id"],
                metadata={"a": 1},
            ),
        }
    )
    changed_cursor = TransitionRequest.model_validate(
        {
            **fields,
            "expected_version": 1,
            "next_version": 2,
            "expected_event_sequence": 2,
            "event": started_event(
                session_id=fields["session_id"], run_id=fields["run_id"], sequence=2
            ),
        }
    )

    assert changed_metadata.request_digest != baseline.request_digest
    assert changed_cursor.request_digest != baseline.request_digest


def test_encoding_round_trips_and_preserves_digest() -> None:
    fields = request_fields()
    original = from_fields(fields, checkpoint=checkpoint(run_id=fields["run_id"]))

    encoded = encode_transition_request(original)
    decoded = decode_transition_request(encoded)

    assert decoded == original
    assert decoded.request_digest == original.request_digest


def test_canonical_encoding_is_bounded() -> None:
    fields = request_fields()
    deep: dict[str, Any] = {}
    cursor = deep
    for _ in range(40):
        child: dict[str, Any] = {}
        cursor["nested"] = child
        cursor = child
    too_deep = from_fields(
        fields,
        event=started_event(
            session_id=fields["session_id"], run_id=fields["run_id"], metadata=deep
        ),
    )
    with pytest.raises(CanonicalJSONLimitError):
        encode_transition_request(too_deep)
    with pytest.raises(CanonicalJSONLimitError):
        _ = too_deep.request_digest

    oversized = from_fields(
        fields,
        event=started_event(
            session_id=fields["session_id"],
            run_id=fields["run_id"],
            metadata={"blob": "x" * 1_100_000},
        ),
    )
    with pytest.raises(CanonicalJSONLimitError):
        encode_transition_request(oversized)


def test_result_from_request_reports_the_committed_boundary() -> None:
    fields = request_fields()
    request = from_fields(fields, checkpoint=checkpoint(run_id=fields["run_id"]))

    result = TransitionResult.from_request(request)

    assert result.state is RunState.READY
    assert result.version == request.next_version
    assert result.event_sequence == request.event.sequence
    assert result.checkpoint_id == request.checkpoint.checkpoint_id  # type: ignore[union-attr]
    assert result.request_digest == request.request_digest
    assert result.replayed is False


def test_result_requires_timezone_aware_commit_time() -> None:
    request = transition_request()

    with pytest.raises(ValidationError):
        TransitionResult.from_request(request, committed_at=datetime(2026, 1, 1, 12, 0))


def test_idempotent_replay_returns_the_original_result() -> None:
    request = transition_request()
    committed = TransitionResult.from_request(request, committed_at=OCCURRED_AT)

    replayed = resolve_idempotent_replay(request, committed)

    assert replayed.replayed is True
    assert replayed.version == committed.version
    assert replayed.request_digest == request.request_digest


def test_changed_payload_under_the_same_key_conflicts() -> None:
    fields = request_fields()
    request = from_fields(fields)
    committed = TransitionResult.from_request(request)
    changed = from_fields(
        fields,
        event=started_event(
            session_id=fields["session_id"], run_id=fields["run_id"], metadata={"a": 1}
        ),
    )

    with pytest.raises(IdempotencyConflictError):
        resolve_idempotent_replay(changed, committed)


def test_result_of_another_key_or_version_conflicts() -> None:
    request = transition_request()
    committed = TransitionResult.from_request(request)

    other_key = request.model_copy(update={"idempotency_key": "transition:other"})
    with pytest.raises(StorageConflictError):
        resolve_idempotent_replay(other_key, committed)


def test_capabilities_default_to_no_guarantee() -> None:
    capabilities = PersistenceCapabilities(schema_version=1)

    assert capabilities.durable is False
    assert capabilities.atomic_transitions is False
    assert capabilities.transitions_supported is False
    with pytest.raises(PersistenceCapabilityError):
        capabilities.require_transition_support()


@pytest.mark.parametrize(
    ("schema_version", "expected"),
    [(0, PersistenceSchemaError), (2, PersistenceSchemaError)],
)
def test_expired_or_unknown_backend_schema_is_rejected(
    schema_version: int, expected: type[Exception]
) -> None:
    capabilities = PersistenceCapabilities(atomic_transitions=True, schema_version=schema_version)

    assert capabilities.transitions_supported is False
    with pytest.raises(expected):
        capabilities.require_transition_support()


def test_memory_style_capabilities_support_atomic_but_not_durable_transitions() -> None:
    capabilities = PersistenceCapabilities(atomic_transitions=True, schema_version=1)

    capabilities.require_transition_support()
    assert capabilities.durable is False
    assert capabilities.transitions_supported is True


class FixtureTransitionStore:
    """Minimal fixture store; proves the port shape without persistence."""

    def __init__(self, capabilities: PersistenceCapabilities) -> None:
        self._capabilities = capabilities
        self.requests: list[TransitionRequest] = []

    async def capabilities(self) -> PersistenceCapabilities:
        return self._capabilities

    async def transition(self, request: TransitionRequest) -> TransitionResult:
        self.requests.append(request)
        return TransitionResult.from_request(request)


async def test_port_is_implementable_without_a_backend() -> None:
    store = FixtureTransitionStore(
        PersistenceCapabilities(atomic_transitions=True, schema_version=1)
    )

    assert isinstance(store, PersistenceTransitionPort)
    capabilities = await store.capabilities()
    capabilities.require_transition_support()
    result = await store.transition(transition_request())
    assert result.version == 1


def test_plain_capabilities_object_is_not_a_transition_port() -> None:
    assert not isinstance(PersistenceCapabilities(schema_version=1), PersistenceTransitionPort)


def test_wire_transition_requires_explicit_schema_version() -> None:
    request = from_fields(request_fields())
    encoded = encode_transition_request(request)
    prefix = f'"schema_version":"{TRANSITION_REQUEST_SCHEMA_VERSION}",'
    assert prefix in encoded
    with pytest.raises(CanonicalJSONError, match="missing its schema version"):
        decode_transition_request(encoded.replace(prefix, "", 1))
