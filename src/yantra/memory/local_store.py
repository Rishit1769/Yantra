"""Explicitly ephemeral, bounded in-memory keyword memory (§14.3-§14.4).

This adapter is the process-local baseline of §14.3: a bounded in-memory scan
for temporary records. It is deliberately not a durable backend and is never
installed by default. A caller must construct it explicitly and pass it as the
:class:`~yantra.memory.retrieval.MemoryCandidatePort`,
:class:`~yantra.memory.retrieval.MemoryHydrationPort` and, when the store's own
revocation state is sufficient, the
:class:`~yantra.memory.retrieval.HydrationAuthority`.

Retention is never silent. ``write`` runs the existing
:func:`~yantra.memory.admission.admit_memory_write` gate against the trusted
principal, live policy version and a host-bound
:class:`~yantra.memory.admission.RetentionAuthority`; a denied record is never
indexed, and a missing authority fails closed. Only admitted, in-bounds
content is tokenized.

Bounds are checked before any index or content allocation: the live record
count, the total UTF-8 content bytes and the per-snippet size are all capped.
Keyword matching is a deterministic lowercase token intersection with no
vector, embedding, network or provider call.

Search applies the query's own metadata as well as owner/tenant scope: the
record kind must be allowed, the update time must fall inside any requested
window, any requested source scope must intersect the record's source refs,
and only the keyword strategy is served. A record's frozen provenance must
still admit the caller's exact purpose and destination at hydration time, so
a caller-supplied ``RetrievalContext`` can only narrow, never widen, what is
returned. Every entry point rejects a naive ``now`` instead of comparing
mixed-awareness timestamps.

Revocation is atomic under one lock. ``delete`` removes the record and its
content together; a candidate obtained earlier then matches no stored object
and hydrates to empty text. A deleted ``memory_id`` is tombstoned and cannot be
re-added with different content, so an earlier candidate can never observe
replaced content. If the bounded tombstone set fills, the store seals itself
against further writes rather than forgetting a revocation.
"""

from __future__ import annotations

import re
from datetime import datetime
from threading import Lock
from typing import Final
from uuid import UUID

from yantra.core.errors import YantraError
from yantra.core.identity import Principal
from yantra.memory.admission import (
    MemoryDecision,
    RetentionAuthority,
    admit_memory_write,
)
from yantra.memory.contracts import (
    MAX_SNIPPET_CHARS,
    MemoryQuery,
    MemoryRecord,
    SearchStrategy,
)
from yantra.memory.retrieval import HydratedMemory, RetrievalContext

#: Hard ceilings for one ephemeral store; constructors may only narrow them.
MAX_LOCAL_RECORDS: Final = 256
MAX_LOCAL_BYTES: Final = 1_048_576
MAX_LOCAL_TEXT_BYTES: Final = MAX_SNIPPET_CHARS * 4
MAX_LOCAL_TOMBSTONES: Final = MAX_LOCAL_RECORDS

#: Unicode word tokens; underscores are separators, matching is casefolded.
_TOKEN_PATTERN: Final = re.compile(r"[^\W_]+", re.UNICODE)


class MemoryStoreError(YantraError):
    """The ephemeral store refused an operation to stay within its bounds."""

    code = "memory_store_error"


def _require_aware_now(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now


def _require_positive(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _utf8_size(text: str) -> int:
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise MemoryStoreError("memory text must be valid UTF-8") from exc


def _tokenize(text: str) -> frozenset[str]:
    """Return the deterministic casefolded word-token set for ``text``."""
    return frozenset(_TOKEN_PATTERN.findall(text.casefold()))


class _Entry:
    """One live record with its bounded content and token index."""

    __slots__ = ("tokens", "text", "record")

    def __init__(self, record: MemoryRecord, text: str, tokens: frozenset[str]) -> None:
        self.record = record
        self.text = text
        self.tokens = tokens


class LocalMemoryStore:
    """Ephemeral owner-scoped keyword candidates and hydration.

    The store is not thread-shared beyond an internal lock; every read and
    revocation observes a single consistent state. It never persists content,
    writes a log or performs a network call.
    """

    #: This adapter is never a durable memory backend.
    durable: Final = False

    def __init__(
        self,
        *,
        max_records: int = MAX_LOCAL_RECORDS,
        max_bytes: int = MAX_LOCAL_BYTES,
        max_tombstones: int = MAX_LOCAL_TOMBSTONES,
    ) -> None:
        self._max_records = min(_require_positive(max_records, "max_records"), MAX_LOCAL_RECORDS)
        self._max_bytes = min(_require_positive(max_bytes, "max_bytes"), MAX_LOCAL_BYTES)
        self._max_tombstones = min(
            _require_positive(max_tombstones, "max_tombstones"), MAX_LOCAL_TOMBSTONES
        )
        self._lock = Lock()
        self._entries: dict[UUID, _Entry] = {}
        self._tombstones: set[UUID] = set()
        self._total_bytes = 0
        self._sealed = False

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def total_bytes(self) -> int:
        """Return the exact UTF-8 content bytes currently retained."""
        with self._lock:
            return self._total_bytes

    @property
    def sealed(self) -> bool:
        """Return whether revocation history has closed the store to writes."""
        with self._lock:
            return self._sealed

    def write(
        self,
        record: MemoryRecord,
        text: str,
        *,
        principal: Principal,
        current_policy_version: int,
        now: datetime,
        authority: RetentionAuthority | None = None,
    ) -> MemoryDecision:
        """Admit, bound and index one record's content.

        Returns the admission decision. Content is stored only when the
        decision is allowed; a denial leaves the store untouched. Structural
        limits raise :class:`MemoryStoreError` rather than silently evicting.
        """
        decision = admit_memory_write(
            record,
            principal=principal,
            current_policy_version=current_policy_version,
            now=now,
            authority=authority,
        )
        if not decision.allowed:
            return decision

        if not text:
            raise MemoryStoreError("content must be non-empty")
        if len(text) > MAX_SNIPPET_CHARS:
            raise MemoryStoreError("content exceeds the snippet character bound")
        size = _utf8_size(text)
        if size > MAX_LOCAL_TEXT_BYTES:
            raise MemoryStoreError("content exceeds the snippet byte bound")

        with self._lock:
            if self._sealed:
                raise MemoryStoreError("store is sealed by its revocation history")
            memory_id = record.memory_id
            if memory_id in self._tombstones:
                raise MemoryStoreError("memory_id was revoked and cannot be reused")
            if memory_id in self._entries:
                raise MemoryStoreError("memory_id is already retained")
            if len(self._entries) >= self._max_records:
                raise MemoryStoreError("store record bound reached")
            if self._total_bytes + size > self._max_bytes:
                raise MemoryStoreError("store content byte bound reached")
            self._entries[memory_id] = _Entry(record, text, _tokenize(text))
            self._total_bytes += size
        return decision

    def delete(self, memory_id: UUID, *, principal: Principal) -> bool:
        """Atomically revoke one owner's record and its content.

        Returns ``True`` only when a live record owned by ``principal`` was
        removed. The id is tombstoned so the same id cannot be re-added with
        different content and observed through an earlier candidate.
        """
        with self._lock:
            entry = self._entries.get(memory_id)
            if entry is None:
                return False
            record = entry.record
            if record.owner_id != principal.owner_id or record.tenant_id != principal.tenant_id:
                return False
            self._total_bytes -= _utf8_size(entry.text)
            del self._entries[memory_id]
            if memory_id not in self._tombstones:
                if len(self._tombstones) >= self._max_tombstones:
                    # Refuse to forget a revocation: stop accepting writes.
                    self._sealed = True
                else:
                    self._tombstones.add(memory_id)
            return True

    def candidates(
        self,
        query: MemoryQuery,
        *,
        principal: Principal,
        now: datetime,
        limit: int,
    ) -> tuple[MemoryRecord, ...]:
        """Return at most ``limit`` live, owner-scoped lexical matches."""
        _require_aware_now(now)
        if query.search_strategy is not SearchStrategy.KEYWORD:
            return ()
        if limit < 1:
            return ()
        query_tokens = _tokenize(query.query)
        if not query_tokens:
            return ()
        requested_scope = set(query.scope_refs)
        time_filter = query.time_filter
        bound = min(limit, self._max_records)

        with self._lock:
            matches: list[tuple[int, MemoryRecord]] = []
            for entry in self._entries.values():
                record = entry.record
                if record.owner_id != principal.owner_id:
                    continue
                if record.tenant_id != principal.tenant_id:
                    continue
                if record.kind not in query.allowed_kinds:
                    continue
                if record.expiry is None or now >= record.expiry:
                    continue
                if time_filter is not None:
                    if time_filter.start is not None and record.updated_at < time_filter.start:
                        continue
                    if time_filter.end is not None and record.updated_at > time_filter.end:
                        continue
                if requested_scope and not requested_scope.intersection(record.source_refs):
                    continue
                hits = len(query_tokens.intersection(entry.tokens))
                if hits == 0:
                    continue
                matches.append((hits, record))

        matches.sort(
            key=lambda item: (
                -item[0],
                -item[1].updated_at.timestamp(),
                str(item[1].memory_id),
            )
        )
        return tuple(record for _, record in matches[:bound])

    def hydrate(
        self,
        record: MemoryRecord,
        *,
        principal: Principal,
        now: datetime,
        max_chars: int,
    ) -> HydratedMemory:
        """Return content only for the exact live record the store issued.

        A stale, copied, deleted, expired or foreign record yields empty text;
        retrieval turns that into a typed denial and never returns a hit.
        """
        _require_aware_now(now)
        if max_chars < 1:
            return HydratedMemory(text="")
        with self._lock:
            entry = self._entries.get(record.memory_id)
            if entry is None or entry.record is not record:
                return HydratedMemory(text="")
            if record.owner_id != principal.owner_id or record.tenant_id != principal.tenant_id:
                return HydratedMemory(text="")
            if record.expiry is None or now >= record.expiry:
                return HydratedMemory(text="")
            return HydratedMemory(text=entry.text[: min(max_chars, MAX_SNIPPET_CHARS)])

    def authorize_hydration(
        self,
        record: MemoryRecord,
        query: MemoryQuery,
        context: RetrievalContext,
        *,
        principal: Principal,
        now: datetime,
    ) -> bool:
        """Approve hydration only while this exact candidate is still live.

        The record's frozen provenance must still permit the caller's exact
        purpose and destination, and this exact object must still be the live
        stored record. Nothing the caller asserts can widen either check.
        """
        _require_aware_now(now)
        with self._lock:
            entry = self._entries.get(record.memory_id)
            if entry is None or entry.record is not record:
                return False
            if record.owner_id != principal.owner_id or record.tenant_id != principal.tenant_id:
                return False
            if record.expiry is None or now >= record.expiry:
                return False
            provenance = record.provenance
            if context.purpose not in provenance.purposes:
                return False
            return context.destination in provenance.destinations


__all__ = [
    "MAX_LOCAL_BYTES",
    "MAX_LOCAL_RECORDS",
    "MAX_LOCAL_TEXT_BYTES",
    "MAX_LOCAL_TOMBSTONES",
    "LocalMemoryStore",
    "MemoryStoreError",
]
