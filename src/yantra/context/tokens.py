"""Pre-tokenization size caps and a conservative default token estimator.

Provider tokenizers differ, so the compiler never assumes an exact count. The
default estimator deliberately over-estimates: one token per UTF-8 byte, which
is never below the real count for normal text. Every estimate is labelled by
the strategy version recorded in the compiled context. A provider-specific
estimator can be injected later; it must implement :class:`TokenEstimator`.

Sizes are capped here, before any estimator runs, so hostile or accidental
multi-megabyte payloads are rejected instead of being walked character by
character.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Protocol, runtime_checkable

from yantra.context.errors import ContextContractError

MAX_SEGMENT_CONTENT_BYTES: Final = 65_536
MAX_TOOL_SCHEMA_BYTES: Final = 32_768
MAX_SEGMENTS: Final = 256
DEFAULT_BYTES_PER_TOKEN: Final = 1


def utf8_length(text: str) -> int:
    """Return the UTF-8 byte length, rejecting lone surrogates as invalid text."""
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ContextContractError("context text must be valid UTF-8") from exc


def conservative_token_estimate(
    text: str, *, bytes_per_token: int = DEFAULT_BYTES_PER_TOKEN
) -> int:
    """Return a deliberately pessimistic token count for ``text``."""
    if bytes_per_token < 1:
        raise ValueError("bytes_per_token must be a positive integer")
    if not text:
        return 0
    return max(1, (utf8_length(text) + bytes_per_token - 1) // bytes_per_token)


@runtime_checkable
class TokenEstimator(Protocol):
    """Minimal estimator seam for a future provider-aware tokenizer."""

    def estimate(self, text: str) -> int:
        """Return a non-negative token estimate for ``text``."""
        ...


@dataclass(frozen=True, slots=True)
class ConservativeTokenEstimator:
    """Default estimator; over-estimates so a full budget stays achievable."""

    bytes_per_token: int = DEFAULT_BYTES_PER_TOKEN

    def __post_init__(self) -> None:
        if self.bytes_per_token < 1:
            raise ValueError("bytes_per_token must be a positive integer")

    def estimate(self, text: str) -> int:
        return conservative_token_estimate(text, bytes_per_token=self.bytes_per_token)
