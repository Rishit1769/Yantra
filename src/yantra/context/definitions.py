"""Bounded immutable reuse of verified host definitions (dream_build 7.3).

Implements only the cache line of the approved specification: immutable
agent/skill definitions are keyed by owner, tenant, version and digest and held
in a size-bounded LRU with deterministic eviction.

Guarantees:

* authenticated scope binding -- one cache instance is bound to the host
  ``Principal`` supplied at construction. Every operation is checked against
  that principal's owner/tenant, so a caller cannot read, insert, discard or
  enumerate a definition belonging to another owner or tenant. A foreign key
  looks exactly like a missing one, so its existence is never disclosed;
* exact identity isolation -- within that scope a definition is only retrievable
  with the same version, digest it was stored under;
* the caller-supplied digest must equal the digest recomputed from the
  canonical payload before insertion; a mismatch is refused and nothing is
  substituted or stored;
* only reusable host definitions are admitted -- user, model, tool and external
  provenance is rejected, and no caller text or current authorization decision
  is ever accepted or cached here;
* entry and byte capacities are enforced before storage, with least-recently
  used entries evicted first in a deterministic access order;
* oversized payloads are refused before any entry is allocated.

The module is pure: no I/O, retrieval, persistence, provider call or secret
access.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from yantra.context.errors import ContextContractError
from yantra.core.identity import Principal
from yantra.core.messages import ProvenanceSource
from yantra.core.serialization import (
    CanonicalJSONError,
    canonical_json_digest,
    canonical_json_dumps,
)

DEFINITION_SCHEMA_VERSION = "yantra.context.definition.v1"

#: Hard per-entry canonical payload cap, checked before an entry is stored.
MAX_DEFINITION_BYTES = 32_768
#: Default number of retained definitions.
MAX_DEFINITION_ENTRIES = 128
#: Default total retained canonical payload bytes.
MAX_DEFINITION_CACHE_BYTES = 1_048_576
#: Inline definition body cap, applied before canonical encoding.
MAX_DEFINITION_TEXT_BYTES = 16_384

_IDENTIFIER_PATTERN = r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$"
_VERSION_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}$"
_DIGEST_PATTERN = r"^[0-9a-f]{64}$"


class DefinitionKind(StrEnum):
    """The two reusable definition families named by the specification."""

    AGENT = "agent"
    SKILL = "skill"


class DefinitionPayload(BaseModel):
    """A host definition body; content is opaque to the cache."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: DefinitionKind
    name: str = Field(pattern=_IDENTIFIER_PATTERN)
    content: str
    provenance: ProvenanceSource = ProvenanceSource.HOST

    @field_validator("content")
    @classmethod
    def _content_is_bounded(cls, value: str) -> str:
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ValueError("definition content must be valid UTF-8") from exc
        if size > MAX_DEFINITION_TEXT_BYTES:
            raise ValueError(f"definition content exceeds the {MAX_DEFINITION_TEXT_BYTES}-byte cap")
        return value

    @field_validator("provenance")
    @classmethod
    def _only_host_definitions_are_reusable(cls, value: ProvenanceSource) -> ProvenanceSource:
        if value is not ProvenanceSource.HOST:
            raise ValueError("only host-authored definitions are reusable")
        return value

    def canonical_document(self) -> dict[str, Any]:
        """Return the exact versioned document whose digest is verified."""
        return {
            "kind": self.kind.value,
            "name": self.name,
            "content": self.content,
            "provenance": self.provenance.value,
        }


def definition_digest(payload: DefinitionPayload) -> str:
    """Return the canonical SHA-256 digest that binds one definition payload."""
    try:
        return canonical_json_digest(
            payload.canonical_document(),
            schema_version=DEFINITION_SCHEMA_VERSION,
            max_bytes=MAX_DEFINITION_BYTES,
        )
    except CanonicalJSONError as exc:
        raise ContextContractError("definition payload is not bounded canonical JSON") from exc


def _encoded_size(payload: DefinitionPayload) -> int:
    try:
        encoded = canonical_json_dumps(
            payload.canonical_document(),
            schema_version=DEFINITION_SCHEMA_VERSION,
            max_bytes=MAX_DEFINITION_BYTES,
        )
    except CanonicalJSONError as exc:
        raise ContextContractError("definition payload is not bounded canonical JSON") from exc
    return len(encoded.encode("utf-8"))


class DefinitionKey(BaseModel):
    """Exact isolation identity: owner, tenant, version and verified digest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_id: UUID
    tenant_id: UUID
    version: str = Field(pattern=_VERSION_PATTERN)
    digest: str = Field(pattern=_DIGEST_PATTERN)

    def as_tuple(self) -> tuple[UUID, UUID, str, str]:
        """Return a plain hashable identity tuple for internal indexing."""
        return (self.owner_id, self.tenant_id, self.version, self.digest)

    def belongs_to(self, principal: Principal) -> bool:
        """Report whether this key is inside the principal's owner/tenant scope.

        Only owner and tenant authorize storage use, matching
        :class:`yantra.core.identity.Principal`. A key outside the scope must be
        treated exactly like a missing one.
        """
        return self.owner_id == principal.owner_id and self.tenant_id == principal.tenant_id


class DefinitionEntry(BaseModel):
    """One retained definition, frozen and tied to its verified identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: DefinitionKey
    payload: DefinitionPayload
    size_bytes: int = Field(ge=1)


class DefinitionCache:
    """Pure, capacity-bounded, principal-bound LRU cache of verified definitions."""

    def __init__(
        self,
        principal: object,
        *,
        max_entries: int = MAX_DEFINITION_ENTRIES,
        max_bytes: int = MAX_DEFINITION_CACHE_BYTES,
        max_entry_bytes: int = MAX_DEFINITION_BYTES,
    ) -> None:
        if not isinstance(principal, Principal):
            raise ContextContractError("a Principal is required to scope the definition cache")
        if max_entries < 1:
            raise ContextContractError("definition cache max_entries must be positive")
        if max_bytes < 1:
            raise ContextContractError("definition cache max_bytes must be positive")
        if max_entry_bytes < 1:
            raise ContextContractError("definition cache max_entry_bytes must be positive")
        self._principal = principal
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._max_entry_bytes = min(max_entry_bytes, max_bytes)
        # Access-ordered mapping: iteration starts at the least recently used.
        self._entries: dict[tuple[UUID, UUID, str, str], DefinitionEntry] = {}
        self._total_bytes = 0

    @property
    def principal(self) -> Principal:
        """The authenticated scope every operation is checked against."""
        return self._principal

    @property
    def max_entries(self) -> int:
        return self._max_entries

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def max_entry_bytes(self) -> int:
        return self._max_entry_bytes

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def keys(self) -> tuple[DefinitionKey, ...]:
        """Return retained identities from least to most recently used.

        Every retained key is inside the bound principal's scope because
        insertion refuses foreign keys, so enumeration cannot span scopes.
        """
        return tuple(entry.key for entry in self._entries.values())

    def get(self, key: DefinitionKey) -> DefinitionEntry | None:
        """Return the exact verified definition, marking it most recently used.

        A key outside the bound principal's scope returns ``None`` exactly like a
        missing key, so a foreign caller cannot probe for existence.
        """
        if not key.belongs_to(self._principal):
            return None
        identity = key.as_tuple()
        entry = self._entries.get(identity)
        if entry is None:
            return None
        # Re-insert at the end to record the access order deterministically.
        del self._entries[identity]
        self._entries[identity] = entry
        return entry

    def put(self, key: DefinitionKey, payload: DefinitionPayload) -> DefinitionEntry:
        """Verify and retain a definition, evicting least recently used entries.

        The key must be inside the bound principal's owner/tenant scope; a
        foreign key is refused before any digest work or storage. The digest is
        recomputed from the canonical payload. On any mismatch the cache is left
        untouched: the supplied key is never rewritten and no substitute entry is
        stored.
        """
        if not key.belongs_to(self._principal):
            raise ContextContractError("definition key is outside the bound principal scope")
        verified = definition_digest(payload)
        if verified != key.digest:
            raise ContextContractError("definition digest does not match its canonical payload")
        size_bytes = _encoded_size(payload)
        if size_bytes > self._max_entry_bytes:
            raise ContextContractError("definition exceeds the per-entry byte cap")
        if size_bytes > self._max_bytes:
            raise ContextContractError("definition exceeds the cache byte capacity")

        entry = DefinitionEntry(key=key, payload=payload, size_bytes=size_bytes)
        identity = key.as_tuple()
        existing = self._entries.pop(identity, None)
        if existing is not None:
            self._total_bytes -= existing.size_bytes
        self._entries[identity] = entry
        self._total_bytes += size_bytes
        self._evict()
        return entry

    def discard(self, key: DefinitionKey) -> bool:
        """Remove one exact definition inside the bound scope; return whether retained."""
        if not key.belongs_to(self._principal):
            return False
        existing = self._entries.pop(key.as_tuple(), None)
        if existing is None:
            return False
        self._total_bytes -= existing.size_bytes
        return True

    def clear(self) -> None:
        """Drop every retained definition."""
        self._entries.clear()
        self._total_bytes = 0

    def _evict(self) -> None:
        while self._entries and (
            len(self._entries) > self._max_entries or self._total_bytes > self._max_bytes
        ):
            identity = next(iter(self._entries))
            evicted = self._entries.pop(identity)
            self._total_bytes -= evicted.size_bytes


__all__ = [
    "DEFINITION_SCHEMA_VERSION",
    "MAX_DEFINITION_BYTES",
    "MAX_DEFINITION_CACHE_BYTES",
    "MAX_DEFINITION_ENTRIES",
    "MAX_DEFINITION_TEXT_BYTES",
    "DefinitionCache",
    "DefinitionEntry",
    "DefinitionKey",
    "DefinitionKind",
    "DefinitionPayload",
    "definition_digest",
]
