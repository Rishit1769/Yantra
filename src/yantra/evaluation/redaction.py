"""Redaction helpers for exported evaluation evidence.

Evaluation exports must never contain tokens, message bodies or seeded secrets.
This reuses the structured-logging redaction patterns and adds explicit value
scrubbing for secrets known to the caller.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, cast

from yantra.observability.logging import redact_mapping


def _scrub(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        scrubbed = value
        for secret in secrets:
            scrubbed = scrubbed.replace(secret, "[REDACTED]")
        return scrubbed
    if isinstance(value, Mapping):
        mapping = cast(Mapping[Any, Any], value)
        return {_scrub(str(key), secrets): _scrub(item, secrets) for key, item in mapping.items()}
    if isinstance(value, (tuple, list)):
        sequence = cast("tuple[Any, ...] | list[Any]", value)
        return [_scrub(item, secrets) for item in sequence]
    return value


def redact_evaluation_payload(
    mapping: Mapping[str, Any],
    *,
    secret_values: Sequence[str] = (),
) -> dict[str, Any]:
    """Return a redacted copy of an exported evaluation payload."""
    redacted = redact_mapping(mapping)
    secrets = tuple(secret for secret in secret_values if secret)
    if not secrets:
        return redacted
    return cast(dict[str, Any], _scrub(redacted, secrets))
