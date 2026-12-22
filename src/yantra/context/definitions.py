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

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable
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
#: Default upper bound on how far ahead a reusable admission may expire.
DEFAULT_DEFINITION_TTL_SECONDS = 900
#: Absolute ceiling for any single admission TTL.
MAX_DEFINITION_TTL_SECONDS = 3600

_IDENTIFIER_PATTERN = r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$"
_VERSION_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}$"
_DIGEST_PATTERN = r"^[0-9a-f]{64}$"
_ROUTE_VALUE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:@/+~-]{0,191}$"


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


class DefinitionBinding(BaseModel):
    """Immutable, bounded route metadata for fully bound definition reuse.

    This record supplies the provider-context dimensions not carried by the
    original :class:`DefinitionAdmission`: exact owner/account, destination,
    provider-policy revision, tokenizer revision and skill digest. Fields that
    overlap an admission or key are verified to match exactly before insertion
    or release. It is metadata, not authorization.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    owner_id: UUID
    tenant_id: UUID
    account_id: str = Field(pattern=_ROUTE_VALUE_PATTERN)
    source_revision: str = Field(pattern=_VERSION_PATTERN)
    grant_ref: str = Field(pattern=_IDENTIFIER_PATTERN)
    grant_digest: str = Field(pattern=_DIGEST_PATTERN)
    provider_policy_version: str = Field(pattern=_VERSION_PATTERN)
    skill_digest: str | None = Field(default=None, pattern=_DIGEST_PATTERN)
    model_version: str = Field(pattern=_VERSION_PATTERN)
    tokenizer_version: str = Field(pattern=_VERSION_PATTERN)
    purpose: str = Field(pattern=_IDENTIFIER_PATTERN)
    destination: str = Field(pattern=_ROUTE_VALUE_PATTERN)


def _binding_matches_route(
    key: DefinitionKey,
    admission: DefinitionAdmission,
    binding: DefinitionBinding,
) -> bool:
    return (
        binding.owner_id == key.owner_id
        and binding.tenant_id == key.tenant_id
        and binding.source_revision == admission.source_revision
        and binding.grant_ref == admission.grant_ref
        and binding.grant_digest == admission.grant_digest
        and binding.model_version == admission.model_version
        and binding.purpose == admission.purpose
    )


def _binding_matches_payload(
    key: DefinitionKey,
    payload: DefinitionPayload,
    binding: DefinitionBinding,
) -> bool:
    if payload.kind is DefinitionKind.SKILL:
        return binding.skill_digest == key.digest
    return binding.skill_digest is None or binding.skill_digest == key.digest


class DefinitionAdmission(BaseModel):
    """Trusted host binding under which one verified definition may be reused.

    This record is *not* authority. It names the exact grant, source revision,
    model/tokenizer version, purpose/destination and expiry the host attached to
    an insertion. Every served hit must present an identical admission and must
    additionally pass the host's live authorization check; the cache itself
    never stores or infers an access decision. ``binding`` is optional so older
    in-process callers remain valid; a bound fetch requires it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    grant_ref: str = Field(pattern=_IDENTIFIER_PATTERN)
    grant_digest: str = Field(pattern=_DIGEST_PATTERN)
    source_revision: str = Field(pattern=_VERSION_PATTERN)
    model_version: str = Field(pattern=_VERSION_PATTERN)
    purpose: str = Field(pattern=_IDENTIFIER_PATTERN)
    expires_at: datetime
    binding: DefinitionBinding | None = None

    @field_validator("expires_at")
    @classmethod
    def _expires_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("expires_at must be timezone-aware")
        return value


class DefinitionEntry(BaseModel):
    """One retained definition, frozen and tied to its verified identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: DefinitionKey
    payload: DefinitionPayload
    size_bytes: int = Field(ge=1)
    #: Present only for entries admitted through :class:`ScopedDefinitionCache`;
    #: plain primitive insertions stay reusable by the direct cache API alone.
    admission: DefinitionAdmission | None = None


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

    def entries(self) -> tuple[DefinitionEntry, ...]:
        """Return retained entries from least to most recently used.

        Read-only view for a host accessor that must inspect admission metadata.
        It does not change access order and cannot span the bound scope.
        """
        return tuple(self._entries.values())

    def _peek(self, key: DefinitionKey) -> DefinitionEntry | None:
        """Return the exact retained entry without changing access order."""
        if not key.belongs_to(self._principal):
            return None
        return self._entries.get(key.as_tuple())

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

    def put(
        self,
        key: DefinitionKey,
        payload: DefinitionPayload,
        *,
        admission: DefinitionAdmission | None = None,
    ) -> DefinitionEntry:
        """Verify and retain a definition, evicting least recently used entries.

        The key must be inside the bound principal's owner/tenant scope; a
        foreign key is refused before any digest work or storage. The digest is
        recomputed from the canonical payload. On any mismatch the cache is left
        untouched: the supplied key is never rewritten and no substitute entry is
        stored. ``admission`` is opaque host metadata; the primitive cache never
        evaluates it.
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

        entry = DefinitionEntry(
            key=key, payload=payload, size_bytes=size_bytes, admission=admission
        )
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


@runtime_checkable
class DefinitionAccessAuthority(Protocol):
    """Host-owned live authorization and lineage check for one reuse.

    Implementations must consult current host state (grant status, source
    revision, provider/model policy) and return whether this exact principal,
    identity and admission may still be served. They are called on every hit,
    never cached, and must not trust caller-supplied booleans.
    """

    def is_authorized(
        self,
        *,
        principal: Principal,
        key: DefinitionKey,
        admission: DefinitionAdmission,
    ) -> bool:
        """Return whether this exact reuse is currently authorized."""
        ...


def _utc_now() -> datetime:
    return datetime.now(UTC)


class ScopedDefinitionCache:
    """Host accessor adding live authorization, scoping and expiry to reuse.

    It wraps one :class:`DefinitionCache` instead of introducing a second store,
    so entry/byte caps, digest verification, owner/tenant scope binding and LRU
    eviction keep their existing semantics. On top of that it enforces:

    * every served hit presents an admission identical to the one stored at
      insertion (grant ref/digest, source revision, model version, purpose and
      expiry), and re-verifies the canonical payload digest;
    * the host :class:`DefinitionAccessAuthority` is asked on every hit, even a
      repeat hit; a refusal discards the entry immediately;
    * listing (:meth:`keys`) applies the same expiry, digest lineage and live
      authority checks as a fetch, so a revoked or tampered definition is
      invisible to enumeration even before any fetch observes it;
    * expiry is evaluated against the injected host clock alone; the guarded API
      never accepts a caller-supplied ``now`` that could defeat expiry;
    * TTL is bounded by ``max_ttl_seconds`` at insertion time;
    * explicit invalidation by exact key or by grant/source/model/purpose
      dimensions removes matching entries, so revoked items also disappear from
      listing.

    The accessor never stores an authorization decision, credential material or
    protected retrieved payload: only host-authored immutable definitions can be
    admitted, exactly as the underlying cache already requires. The underlying
    :class:`DefinitionCache` is an implementation detail, not a public handle:
    callers cannot reach around expiry or authorization through it.

    The committed primitive keys entries by exact definition identity (owner,
    tenant, version, digest) only, so at most one live admission is retained per
    identity. ``put`` under a different admission replaces the previous admission
    for that identity (deterministic replacement rather than a second store);
    fetching with the replaced admission then looks like a miss.
    """

    def __init__(
        self,
        cache: object,
        authority: object,
        *,
        clock: Callable[[], datetime] | None = None,
        max_ttl_seconds: int = DEFAULT_DEFINITION_TTL_SECONDS,
    ) -> None:
        if not isinstance(cache, DefinitionCache):
            raise ContextContractError("a DefinitionCache is required for scoped reuse")
        if not isinstance(authority, DefinitionAccessAuthority):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ContextContractError("a host DefinitionAccessAuthority is required")
        if not 1 <= max_ttl_seconds <= MAX_DEFINITION_TTL_SECONDS:
            raise ContextContractError(
                f"max_ttl_seconds must be between 1 and {MAX_DEFINITION_TTL_SECONDS}"
            )
        self._cache = cache
        self._authority = authority
        self._clock = clock or _utc_now
        self._max_ttl_seconds = max_ttl_seconds

    @property
    def principal(self) -> Principal:
        return self._cache.principal

    @property
    def max_ttl_seconds(self) -> int:
        return self._max_ttl_seconds

    def put(
        self,
        key: DefinitionKey,
        payload: DefinitionPayload,
        *,
        admission: DefinitionAdmission,
    ) -> DefinitionEntry:
        """Admit a verified definition for reuse under one bounded admission."""
        current = self._current_time()
        if admission.expires_at <= current:
            raise ContextContractError("definition admission is already expired")
        if admission.expires_at - current > timedelta(seconds=self._max_ttl_seconds):
            raise ContextContractError("definition admission exceeds the bounded TTL")
        if admission.binding is not None and not (
            _binding_matches_route(key, admission, admission.binding)
            and _binding_matches_payload(key, payload, admission.binding)
        ):
            raise ContextContractError(
                "definition binding does not match its key, admission or payload"
            )
        return self._cache.put(key, payload, admission=admission)

    def put_bound(
        self,
        key: DefinitionKey,
        payload: DefinitionPayload,
        *,
        admission: DefinitionAdmission,
        binding: DefinitionBinding | None = None,
    ) -> DefinitionEntry:
        """Admit a definition on the opt-in fully bound route path.

        The binding may be supplied directly or already attached to the
        admission. Legacy admissions without binding metadata are refused, and
        every overlapping route dimension is checked for exact equality.
        """
        effective = binding if binding is not None else admission.binding
        if effective is None:
            raise ContextContractError("a fully bound admission requires route binding metadata")
        if admission.binding is not None and admission.binding != effective:
            raise ContextContractError("definition admission binding does not match the binding")
        if not (
            _binding_matches_route(key, admission, effective)
            and _binding_matches_payload(key, payload, effective)
        ):
            raise ContextContractError(
                "definition binding does not match its key, admission or payload"
            )
        bound_admission = (
            admission
            if admission.binding == effective
            else admission.model_copy(update={"binding": effective})
        )
        return self.put(key, payload, admission=bound_admission)

    def fetch(
        self,
        key: DefinitionKey,
        *,
        admission: DefinitionAdmission,
    ) -> DefinitionEntry | None:
        """Serve one admitted definition or return ``None`` exactly like a miss.

        A wrong scope, a stale revision/grant/model/purpose binding, an expired
        admission, a digest mismatch, an authority refusal or an authority error
        all look identical to a missing entry. Refused, expired, tampered or
        undeclinable entries are removed, so they cannot be served or listed
        later. No authority message or exception text reaches the caller.
        """
        return self._fetch_matching(key, admission, require_binding=False)

    def fetch_bound(
        self,
        key: DefinitionKey,
        *,
        admission: DefinitionAdmission,
        binding: DefinitionBinding | None = None,
    ) -> DefinitionEntry | None:
        """Serve one exact-route definition or return ``None`` like a miss.

        A legacy admission without binding metadata never satisfies this path.
        The binding may be supplied directly or already attached to the
        admission. Exact route equality, current expiry and live authority all
        remain required, and the same stored entry is used.
        """
        effective = binding if binding is not None else admission.binding
        if effective is None:
            return None
        if admission.binding is not None and admission.binding != effective:
            return None
        if not _binding_matches_route(key, admission, effective):
            return None
        expected = (
            admission
            if admission.binding == effective
            else admission.model_copy(update={"binding": effective})
        )
        return self._fetch_matching(key, expected, require_binding=True)

    def _fetch_matching(
        self,
        key: DefinitionKey,
        admission: DefinitionAdmission,
        *,
        require_binding: bool,
    ) -> DefinitionEntry | None:
        if not key.belongs_to(self._cache.principal):
            return None
        entry = self._cache.get(key)
        if entry is None:
            return None
        stored = entry.admission
        if stored is None or stored != admission:
            return None
        if require_binding and stored.binding is None:
            return None
        now = self._current_time()
        if stored.expires_at <= now:
            self._discard_if_retained(key, entry)
            return None
        if definition_digest(entry.payload) != key.digest:
            self._discard_if_retained(key, entry)
            return None
        if stored.binding is not None and not (
            _binding_matches_route(key, stored, stored.binding)
            and _binding_matches_payload(key, entry.payload, stored.binding)
        ):
            self._discard_if_retained(key, entry)
            return None
        if not self._is_live(key, stored):
            self._discard_if_retained(key, entry)
            return None
        if not self._is_retained(key, entry):
            return None
        release_time = self._current_time()
        if release_time < now:
            self._discard_if_retained(key, entry)
            raise ContextContractError("the definition cache clock regressed during authorization")
        if stored.expires_at <= release_time:
            self._discard_if_retained(key, entry)
            return None
        if not self._is_retained(key, entry):
            return None
        self._cache.get(key)
        return entry

    def keys(self) -> tuple[DefinitionKey, ...]:
        """Return live admitted identities from least to most recently used.

        Every listed entry passes the same expiry, canonical digest and live
        authority checks as a fetch, in that order, so an independently revoked
        grant is absent from listing before any fetch observes it. Expired,
        tampered, refused or undeclinable entries are pruned. Entries inserted
        through the plain primitive API (no admission) are not exposed here.
        """
        retained: list[tuple[DefinitionEntry, datetime]] = []
        latest_check: datetime | None = None
        for entry in self._cache.entries():
            stored = entry.admission
            if stored is None:
                continue
            if not self._is_retained(entry.key, entry):
                continue
            now = self._current_time()
            if stored.expires_at <= now:
                self._discard_if_retained(entry.key, entry)
                continue
            if definition_digest(entry.payload) != entry.key.digest:
                self._discard_if_retained(entry.key, entry)
                continue
            if stored.binding is not None and not (
                _binding_matches_route(entry.key, stored, stored.binding)
                and _binding_matches_payload(entry.key, entry.payload, stored.binding)
            ):
                self._discard_if_retained(entry.key, entry)
                continue
            if not self._is_live(entry.key, stored):
                self._discard_if_retained(entry.key, entry)
                continue
            if not self._is_retained(entry.key, entry):
                continue
            release_time = self._current_time()
            if release_time < now:
                self._discard_if_retained(entry.key, entry)
                raise ContextContractError(
                    "the definition cache clock regressed during authorization"
                )
            if latest_check is not None and release_time < latest_check:
                raise ContextContractError(
                    "the definition cache clock regressed during authorization"
                )
            latest_check = release_time
            if stored.expires_at <= release_time:
                self._discard_if_retained(entry.key, entry)
                continue
            if not self._is_retained(entry.key, entry):
                continue
            retained.append((entry, stored.expires_at))
        if not retained:
            return ()

        # A later authorization callback can invalidate an earlier key or
        # advance the clock. Inspect the approved entries again after all
        # callbacks, without invoking authority for a second time.
        now = self._current_time()
        if latest_check is not None and now < latest_check:
            raise ContextContractError("the definition cache clock regressed during authorization")
        result: list[DefinitionKey] = []
        for entry, expires_at in retained:
            if expires_at <= now:
                self._discard_if_retained(entry.key, entry)
            elif self._is_retained(entry.key, entry):
                result.append(entry.key)
        return tuple(result)

    def invalidate(
        self,
        key: DefinitionKey | None = None,
        *,
        grant_ref: str | None = None,
        source_revision: str | None = None,
        model_version: str | None = None,
        purpose: str | None = None,
        destination: str | None = None,
        account_id: str | None = None,
        owner_id: UUID | None = None,
        tenant_id: UUID | None = None,
        provider_policy_version: str | None = None,
        skill_digest: str | None = None,
        tokenizer_version: str | None = None,
        binding: DefinitionBinding | None = None,
    ) -> int:
        """Discard admitted entries matching every provided selector.

        At least one selector is required, so a mistaken empty call cannot drop
        the whole cache. Plain primitive entries are never touched. Route
        selectors match only entries carrying exactly matching binding metadata.
        """
        filters = (
            grant_ref,
            source_revision,
            model_version,
            purpose,
            destination,
            account_id,
            owner_id,
            tenant_id,
            provider_policy_version,
            skill_digest,
            tokenizer_version,
            binding,
        )
        if key is None and all(value is None for value in filters):
            raise ContextContractError("explicit invalidation requires a key or scope filter")
        removed = 0
        for entry in self._cache.entries():
            stored = entry.admission
            if stored is None:
                continue
            if key is not None and entry.key != key:
                continue
            if owner_id is not None and entry.key.owner_id != owner_id:
                continue
            if tenant_id is not None and entry.key.tenant_id != tenant_id:
                continue
            if grant_ref is not None and stored.grant_ref != grant_ref:
                continue
            if source_revision is not None and stored.source_revision != source_revision:
                continue
            if model_version is not None and stored.model_version != model_version:
                continue
            if purpose is not None and stored.purpose != purpose:
                continue
            route = stored.binding
            if binding is not None and route != binding:
                continue
            if destination is not None and (route is None or route.destination != destination):
                continue
            if account_id is not None and (route is None or route.account_id != account_id):
                continue
            if provider_policy_version is not None and (
                route is None or route.provider_policy_version != provider_policy_version
            ):
                continue
            if skill_digest is not None and (route is None or route.skill_digest != skill_digest):
                continue
            if tokenizer_version is not None and (
                route is None or route.tokenizer_version != tokenizer_version
            ):
                continue
            if self._cache.discard(entry.key):
                removed += 1
        return removed

    def prune(self) -> int:
        """Discard every expired admitted entry; return how many were removed."""
        return self._prune()

    def _prune(self) -> int:
        current = self._current_time()
        removed = 0
        for entry in self._cache.entries():
            stored = entry.admission
            if stored is None or stored.expires_at > current:
                continue
            if self._cache.discard(entry.key):
                removed += 1
        return removed

    def _is_retained(self, key: DefinitionKey, entry: DefinitionEntry) -> bool:
        """Report whether the exact entry observed before a callback is still stored."""
        return self._cache._peek(key) is entry  # pyright: ignore[reportPrivateUsage]

    def _discard_if_retained(self, key: DefinitionKey, entry: DefinitionEntry) -> None:
        """Remove only the exact entry observed before a host callback."""
        if self._is_retained(key, entry):
            self._cache.discard(key)

    def _is_live(self, key: DefinitionKey, admission: DefinitionAdmission) -> bool:
        """Ask the host authority once; any denial or error means no content.

        A raising authority is treated as a refusal rather than propagated, so a
        host message, stack detail or authorization reason never reaches the
        caller. The caller then behaves exactly as for a missing entry.
        """
        try:
            return (
                self._authority.is_authorized(
                    principal=self._cache.principal, key=key, admission=admission
                )
                is True
            )
        except Exception:  # noqa: BLE001 - failures must fail closed, not leak
            return False

    def _current_time(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ContextContractError("the definition cache clock must be timezone-aware")
        return value


__all__ = [
    "DEFAULT_DEFINITION_TTL_SECONDS",
    "DEFINITION_SCHEMA_VERSION",
    "MAX_DEFINITION_BYTES",
    "MAX_DEFINITION_CACHE_BYTES",
    "MAX_DEFINITION_ENTRIES",
    "MAX_DEFINITION_TEXT_BYTES",
    "MAX_DEFINITION_TTL_SECONDS",
    "DefinitionAccessAuthority",
    "DefinitionAdmission",
    "DefinitionBinding",
    "DefinitionCache",
    "DefinitionEntry",
    "DefinitionKey",
    "DefinitionKind",
    "DefinitionPayload",
    "ScopedDefinitionCache",
    "definition_digest",
]
