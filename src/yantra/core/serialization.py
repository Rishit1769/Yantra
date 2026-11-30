"""Bounded, versioned canonical JSON encoding for YANTRA contracts.

Canonical form: UTF-8 without ASCII escaping, compact separators, object keys
sorted by code point, arrays preserved in source order. The schema version is
part of every encoded object so a digest covers both payload and contract
version.

Scope: values are assumed to be normalized by their schema validator. The
encoder enforces JSON primitives (``None``, booleans, finite numbers, UTF-8
strings, string-keyed objects) and bounded size/depth/collections; it does not
normalize application values (for example ``1`` and ``1.0`` stay distinct, as
do Unicode strings that differ only in normalization form).

Decoding additionally rejects duplicate object keys, malformed UTF-8, escaped
lone surrogates, and the non-standard ``NaN``/``Infinity`` constants before
callers see a value.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from typing import Final, NoReturn, cast

from pydantic import JsonValue

MAX_CANONICAL_BYTES: Final = 1_048_576
MAX_CANONICAL_DEPTH: Final = 32
MAX_CANONICAL_COLLECTION_ITEMS: Final = 10_000

_MAX_SUPPORTED_DEPTH: Final = 128
_MAX_SCHEMA_VERSION_LENGTH: Final = 64
_SCHEMA_VERSION_PATTERN: Final = re.compile(r"^[\x21-\x7e]{1,64}$")


class CanonicalJSONError(ValueError):
    """Rejected canonical JSON input; messages are bounded and payload-free."""


class CanonicalJSONLimitError(CanonicalJSONError):
    """Canonical JSON input exceeded a byte, depth, or collection limit."""


def _check_limits(*, max_bytes: int, max_depth: int, max_collection_items: int) -> None:
    if max_bytes < 1:
        raise CanonicalJSONError("max_bytes must be a positive integer")
    if max_collection_items < 1:
        raise CanonicalJSONError("max_collection_items must be a positive integer")
    if max_depth < 1 or max_depth > _MAX_SUPPORTED_DEPTH:
        raise CanonicalJSONError(
            f"max_depth must be between 1 and {_MAX_SUPPORTED_DEPTH} inclusive"
        )


def _check_schema_version(schema_version: str) -> None:
    if not _SCHEMA_VERSION_PATTERN.fullmatch(schema_version):
        raise CanonicalJSONError("schema_version must be 1-64 printable ASCII characters")


def _is_unicode_scalar_string(value: str) -> bool:
    """Return whether every code point is a Unicode scalar (no lone surrogates)."""
    return not any("\ud800" <= char <= "\udfff" for char in value)


def _validate_value(
    value: object,
    *,
    depth: int,
    max_depth: int,
    max_collection_items: int,
) -> None:
    if isinstance(value, Mapping):
        mapping = cast("Mapping[object, object]", value)
        next_depth = depth + 1
        if next_depth > max_depth:
            raise CanonicalJSONLimitError(f"JSON nesting exceeds the depth limit of {max_depth}")
        if len(mapping) > max_collection_items:
            raise CanonicalJSONLimitError(
                f"JSON object exceeds the collection limit of {max_collection_items} items"
            )
        for key, child in mapping.items():
            if not isinstance(key, str):
                raise CanonicalJSONError("canonical JSON object keys must be strings")
            if not _is_unicode_scalar_string(key):
                raise CanonicalJSONError(
                    "canonical JSON object keys must be Unicode scalar strings"
                )
            _validate_value(
                child,
                depth=next_depth,
                max_depth=max_depth,
                max_collection_items=max_collection_items,
            )
        return
    if isinstance(value, (list, tuple)):
        items = cast("list[object] | tuple[object, ...]", value)
        next_depth = depth + 1
        if next_depth > max_depth:
            raise CanonicalJSONLimitError(f"JSON nesting exceeds the depth limit of {max_depth}")
        if len(items) > max_collection_items:
            raise CanonicalJSONLimitError(
                f"JSON array exceeds the collection limit of {max_collection_items} items"
            )
        for child in items:
            _validate_value(
                child,
                depth=next_depth,
                max_depth=max_depth,
                max_collection_items=max_collection_items,
            )
        return
    if value is None or isinstance(value, (bool, int)):
        return
    if isinstance(value, str):
        if not _is_unicode_scalar_string(value):
            raise CanonicalJSONError("canonical JSON requires Unicode scalar strings")
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CanonicalJSONError("canonical JSON forbids non-finite numbers")
        return
    raise CanonicalJSONError(f"canonical JSON forbids {type(value).__name__} values")


def canonical_json_dumps(
    document: Mapping[str, JsonValue],
    *,
    schema_version: str,
    max_bytes: int = MAX_CANONICAL_BYTES,
    max_depth: int = MAX_CANONICAL_DEPTH,
    max_collection_items: int = MAX_CANONICAL_COLLECTION_ITEMS,
) -> str:
    """Encode a versioned object as deterministic canonical JSON text."""
    _check_limits(
        max_bytes=max_bytes,
        max_depth=max_depth,
        max_collection_items=max_collection_items,
    )
    _check_schema_version(schema_version)
    if "schema_version" in document and document["schema_version"] != schema_version:
        raise CanonicalJSONError("document schema_version conflicts with the encoded version")
    merged: dict[str, JsonValue] = dict(document)
    merged["schema_version"] = schema_version
    _validate_value(
        merged,
        depth=0,
        max_depth=max_depth,
        max_collection_items=max_collection_items,
    )
    try:
        encoded = json.dumps(
            merged,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        raw = encoded.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise CanonicalJSONError("canonical JSON requires valid UTF-8") from exc
    except (TypeError, ValueError) as exc:
        raise CanonicalJSONError("value is not canonical-JSON compatible") from exc
    if len(raw) > max_bytes:
        raise CanonicalJSONLimitError(f"canonical JSON exceeds the byte limit of {max_bytes}")
    return encoded


def canonical_json_digest(
    document: Mapping[str, JsonValue],
    *,
    schema_version: str,
    max_bytes: int = MAX_CANONICAL_BYTES,
    max_depth: int = MAX_CANONICAL_DEPTH,
    max_collection_items: int = MAX_CANONICAL_COLLECTION_ITEMS,
) -> str:
    """Return a SHA-256 digest over the canonical encoding of a versioned object."""
    encoded = canonical_json_dumps(
        document,
        schema_version=schema_version,
        max_bytes=max_bytes,
        max_depth=max_depth,
        max_collection_items=max_collection_items,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _reject_duplicate_keys(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    seen: set[str] = set()
    for key, _value in pairs:
        if key in seen:
            raise CanonicalJSONError("duplicate JSON object key")
        seen.add(key)
    return dict(pairs)


def _reject_constant(token: str) -> NoReturn:
    raise CanonicalJSONError(f"canonical JSON forbids the {token!r} constant")


def canonical_json_loads(
    data: str | bytes,
    *,
    max_bytes: int = MAX_CANONICAL_BYTES,
    max_depth: int = MAX_CANONICAL_DEPTH,
    max_collection_items: int = MAX_CANONICAL_COLLECTION_ITEMS,
) -> JsonValue:
    """Decode bounded canonical JSON, rejecting malformed or ambiguous input."""
    _check_limits(
        max_bytes=max_bytes,
        max_depth=max_depth,
        max_collection_items=max_collection_items,
    )
    raw: bytes
    text: str
    if isinstance(data, bytes):
        raw = data
        if len(raw) > max_bytes:
            raise CanonicalJSONLimitError(f"canonical JSON exceeds the byte limit of {max_bytes}")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CanonicalJSONError("canonical JSON requires valid UTF-8") from exc
    else:
        text = data
        try:
            raw = text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise CanonicalJSONError("canonical JSON requires valid UTF-8") from exc
        if len(raw) > max_bytes:
            raise CanonicalJSONLimitError(f"canonical JSON exceeds the byte limit of {max_bytes}")
    try:
        value: JsonValue = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except CanonicalJSONError:
        raise
    except RecursionError as exc:
        raise CanonicalJSONLimitError(
            f"JSON nesting exceeds the depth limit of {max_depth}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise CanonicalJSONError(f"malformed JSON at character {exc.pos}") from exc
    except ValueError as exc:
        raise CanonicalJSONError("canonical JSON contains an out-of-range number") from exc
    _validate_value(
        value,
        depth=0,
        max_depth=max_depth,
        max_collection_items=max_collection_items,
    )
    return value
