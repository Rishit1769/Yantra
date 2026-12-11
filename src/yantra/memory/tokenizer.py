"""Pure, deterministic keyword tokenization shared by memory adapters (§14.3).

The tokenizer is deliberately free of I/O, policy and storage access. It is the
single portable definition of the keyword baseline: a Unicode word split after
``casefold`` with underscores treated as separators. Both the ephemeral store
and the durable SQLite writer use it so their candidate membership cannot drift.
"""

from __future__ import annotations

import re
from typing import Final

#: Unicode word tokens; underscores are separators and matching is casefolded.
TOKEN_PATTERN: Final = re.compile(r"[^\W_]+", re.UNICODE)


def utf8_size(text: str) -> int:
    """Return the exact UTF-8 byte length, raising on unencodable text."""
    return len(text.encode("utf-8"))


def keyword_tokens(text: str) -> frozenset[str]:
    """Return the deterministic casefolded word-token set for ``text``."""
    return frozenset(TOKEN_PATTERN.findall(text.casefold()))


def bounded_keyword_tokens(
    text: str,
    *,
    max_tokens: int,
    max_token_chars: int,
) -> tuple[str, ...]:
    """Return at most ``max_tokens`` deterministic, length-bounded tokens.

    Tokens longer than ``max_token_chars`` cannot satisfy the durable keyword
    column check, so they are dropped rather than truncated (truncation could
    collide unrelated words). When a document yields more than ``max_tokens``
    distinct tokens, the lexicographically first tokens are kept so the stored
    index is a pure, retry-stable function of the admitted content.
    """
    if isinstance(max_tokens, bool) or max_tokens < 1:
        raise ValueError("max_tokens must be a positive integer")
    if isinstance(max_token_chars, bool) or max_token_chars < 1:
        raise ValueError("max_token_chars must be a positive integer")
    tokens = {token for token in keyword_tokens(text) if len(token) <= max_token_chars}
    if len(tokens) <= max_tokens:
        return tuple(sorted(tokens))
    return tuple(sorted(tokens)[:max_tokens])


__all__ = [
    "TOKEN_PATTERN",
    "bounded_keyword_tokens",
    "keyword_tokens",
    "utf8_size",
]
