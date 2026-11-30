"""YANTRA-001 bounded versioned canonical JSON and observational event reading."""

import json
from datetime import UTC, datetime
from uuid import UUID

import pytest
from pydantic import TypeAdapter, ValidationError

from yantra.core.events import (
    EventEnvelope,
    ExecutionEvent,
    ObservedEvent,
    RunCreatedEvent,
    deserialize_event,
    read_event_observation,
    serialize_event,
)
from yantra.core.serialization import (
    MAX_CANONICAL_BYTES,
    CanonicalJSONError,
    CanonicalJSONLimitError,
    canonical_json_digest,
    canonical_json_dumps,
    canonical_json_loads,
)


def run_created_document() -> dict[str, object]:
    event = RunCreatedEvent(
        event_id=UUID("00000000-0000-4000-8000-000000000001"),
        session_id=UUID("00000000-0000-4000-8000-000000000002"),
        run_id=UUID("00000000-0000-4000-8000-000000000003"),
        sequence=1,
        occurred_at=datetime(2025, 1, 1, tzinfo=UTC),
        agent_id="example.reader",
    )
    decoded: dict[str, object] = json.loads(serialize_event(event))
    return decoded


def encode(document: dict[str, object]) -> str:
    return json.dumps(document, ensure_ascii=False)


def test_canonical_digest_is_stable_across_key_order_and_utf8() -> None:
    left = canonical_json_loads(b'{"z":"caf\\u00e9","a":[1,2],"n":{"y":1,"x":2}}')
    right = canonical_json_loads('{"n":{"x":2,"y":1},"a":[1,2],"z":"café"}')
    assert isinstance(left, dict) and isinstance(right, dict)
    assert canonical_json_digest(left, schema_version="1") == canonical_json_digest(
        right, schema_version="1"
    )
    encoded = canonical_json_dumps(left, schema_version="1")
    assert encoded == '{"a":[1,2],"n":{"x":2,"y":1},"schema_version":"1","z":"café"}'
    assert "\\u00e9" not in encoded


def test_canonical_digest_changes_with_schema_version_and_array_order() -> None:
    document = canonical_json_loads('{"items":[1,2]}')
    assert isinstance(document, dict)
    version_one = canonical_json_digest(document, schema_version="1")
    assert version_one != canonical_json_digest(document, schema_version="2")
    reversed_document = canonical_json_loads('{"items":[2,1]}')
    assert isinstance(reversed_document, dict)
    assert version_one != canonical_json_digest(reversed_document, schema_version="1")


def test_canonical_encoding_rejects_conflicting_schema_version() -> None:
    with pytest.raises(CanonicalJSONError):
        canonical_json_dumps({"schema_version": "2"}, schema_version="1")


def test_canonical_encoding_rejects_over_limit_bytes() -> None:
    with pytest.raises(CanonicalJSONLimitError):
        canonical_json_dumps({"payload": "é" * 32}, schema_version="1", max_bytes=64)


def test_canonical_encoding_rejects_over_limit_depth() -> None:
    assert canonical_json_dumps({"a": {"b": 1}}, schema_version="1", max_depth=2)
    with pytest.raises(CanonicalJSONLimitError):
        canonical_json_dumps({"a": {"b": [1]}}, schema_version="1", max_depth=2)


def test_canonical_encoding_rejects_over_limit_collections() -> None:
    assert canonical_json_dumps({"items": [1, 2]}, schema_version="1", max_collection_items=2)
    with pytest.raises(CanonicalJSONLimitError):
        canonical_json_dumps({"items": [1, 2, 3]}, schema_version="1", max_collection_items=2)
    with pytest.raises(CanonicalJSONLimitError):
        canonical_json_dumps({"a": 1, "b": 2, "c": 3}, schema_version="1", max_collection_items=2)


def test_canonical_encoding_rejects_non_json_values() -> None:
    with pytest.raises(CanonicalJSONError):
        canonical_json_dumps({"value": {1, 2}}, schema_version="1")  # type: ignore[dict-item]
    with pytest.raises(CanonicalJSONError):
        canonical_json_dumps({"value": float("nan")}, schema_version="1")


def test_canonical_decoding_rejects_malformed_input() -> None:
    with pytest.raises(CanonicalJSONError):
        canonical_json_loads(b'{"a":"\xff"}')
    with pytest.raises(CanonicalJSONError):
        canonical_json_loads('{"a":1,"a":2}')
    with pytest.raises(CanonicalJSONError):
        canonical_json_loads('{"a":NaN}')
    with pytest.raises(CanonicalJSONError):
        canonical_json_loads('{"a":1e999}')
    with pytest.raises(CanonicalJSONError):
        canonical_json_loads("{not json")


def test_canonical_decoding_rejects_escaped_unpaired_surrogates() -> None:
    with pytest.raises(CanonicalJSONError):
        canonical_json_loads('{"value":"\\ud800"}')
    with pytest.raises(CanonicalJSONError):
        canonical_json_loads('{"value":"\\udc00"}')
    with pytest.raises(CanonicalJSONError):
        canonical_json_loads('{"value":"\\ude00\\ud83d"}')
    with pytest.raises(CanonicalJSONError):
        canonical_json_loads('{"\\ud800":1}')
    with pytest.raises(CanonicalJSONError):
        canonical_json_loads('{"\\udfff":1}')


def test_canonical_decoding_retains_escaped_surrogate_pairs() -> None:
    assert canonical_json_loads('{"value":"\\ud83d\\ude00"}') == {"value": "\U0001f600"}
    assert canonical_json_loads('{"\\ud83d\\ude00":"\\ud83d\\ude00"}') == {
        "\U0001f600": "\U0001f600"
    }


def test_duplicate_key_diagnostics_exclude_the_key() -> None:
    sensitive_key = "sk-live-0123456789abcdef"
    payload = '{"' + sensitive_key + '":1,"' + sensitive_key + '":2}'
    with pytest.raises(CanonicalJSONError) as excinfo:
        canonical_json_loads(payload)
    message = str(excinfo.value)
    assert sensitive_key not in message
    assert sensitive_key[:8] not in message


def test_canonical_decoding_rejects_oversized_bytes_before_utf8_decode() -> None:
    with pytest.raises(CanonicalJSONLimitError):
        canonical_json_loads(b"\xff" * 128, max_bytes=64)


def test_canonical_decoding_rejects_integer_conversion_bounds() -> None:
    with pytest.raises(CanonicalJSONError):
        canonical_json_loads('{"value":' + "9" * 5000 + "}")


def test_canonical_decoding_rejects_over_limit_input() -> None:
    with pytest.raises(CanonicalJSONLimitError):
        canonical_json_loads("[1,2,3]", max_collection_items=2)
    with pytest.raises(CanonicalJSONLimitError):
        canonical_json_loads("[[[1]]]", max_depth=2)
    with pytest.raises(CanonicalJSONLimitError):
        canonical_json_loads('{"a":"' + "x" * 128 + '"}', max_bytes=64)


def test_known_event_round_trip_is_unchanged() -> None:
    document = run_created_document()
    event = deserialize_event(encode(document))
    assert isinstance(event, RunCreatedEvent)
    assert event.agent_id == "example.reader"
    assert deserialize_event(serialize_event(event)) == event


def test_strict_deserializer_rejects_unknown_event_type_and_version() -> None:
    unknown_type = run_created_document()
    unknown_type["event_type"] = "run.teleported"
    with pytest.raises(ValidationError):
        deserialize_event(encode(unknown_type))

    unknown_version = run_created_document()
    unknown_version["schema_version"] = "2"
    with pytest.raises(ValidationError):
        deserialize_event(encode(unknown_version))


def test_strict_deserializer_preserves_legacy_missing_version() -> None:
    document = run_created_document()
    document.pop("schema_version")
    event = deserialize_event(encode(document))
    assert event.schema_version == "1"


def test_strict_deserializer_rejects_duplicate_keys_and_oversized_input() -> None:
    serialized = encode(run_created_document())
    with pytest.raises(CanonicalJSONError):
        deserialize_event('{"sequence":1,' + serialized[1:])
    with pytest.raises(CanonicalJSONLimitError):
        deserialize_event('{"a":"' + "x" * (MAX_CANONICAL_BYTES + 1) + '"}')


def test_observation_preserves_unknown_event_type_without_authority() -> None:
    document = run_created_document()
    document["event_type"] = "future.event"
    document["future_payload"] = {"nested": [1, 2]}

    observed = read_event_observation(encode(document))
    assert isinstance(observed, ObservedEvent)
    assert not isinstance(observed, EventEnvelope)
    assert observed.known is False
    assert observed.event_type == "future.event"
    assert observed.schema_version == "1"
    assert observed.document["future_payload"] == {"nested": [1, 2]}
    with pytest.raises(ValidationError):
        TypeAdapter(ExecutionEvent).validate_python(observed)


def test_observation_fails_closed_for_unknown_version() -> None:
    document = run_created_document()
    document["event_type"] = "future.event"
    document["schema_version"] = "2"
    with pytest.raises(CanonicalJSONError):
        read_event_observation(encode(document))


def test_observation_still_rejects_malformed_known_events() -> None:
    document = run_created_document()
    document.pop("agent_id")
    with pytest.raises(ValidationError):
        read_event_observation(encode(document))


def test_observation_of_known_event_matches_round_trip() -> None:
    document = run_created_document()
    observed = read_event_observation(encode(document))
    event = deserialize_event(encode(document))
    assert observed.known is True
    assert observed.event_id == event.event_id
    assert observed.sequence == 1
    assert observed.document["agent_id"] == "example.reader"


def test_observation_requires_object_document() -> None:
    with pytest.raises(CanonicalJSONError):
        read_event_observation("[]")


def test_observation_rejects_unbounded_event_type() -> None:
    document = run_created_document()
    document["event_type"] = "X" * 200
    with pytest.raises(CanonicalJSONError):
        read_event_observation(encode(document))
