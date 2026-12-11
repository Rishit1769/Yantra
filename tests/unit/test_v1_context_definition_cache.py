"""T-F04 bounded definition reuse: scope binding, isolation, digest and LRU.

Covers the cache line of dream_build 7.3 and the "cached results cannot cross
owner boundaries" acceptance condition (7.4.1):

* a cache is bound to one authenticated host ``Principal``; a key outside that
  owner/tenant scope looks exactly like a missing key on read and discard and is
  refused on insertion, so no cross-scope lookup/insertion/enumeration exists;
* within scope only the exact version/digest identity is retrievable;
* a caller-supplied digest must match the canonical payload or insertion is
  refused without substituting anything;
* only reusable host definitions are admitted;
* entry and byte capacities are enforced with deterministic LRU eviction;
* oversized definitions are refused before an entry is allocated.
"""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from yantra.context import (
    ContextContractError,
    DefinitionCache,
    DefinitionKey,
    DefinitionKind,
    DefinitionPayload,
    definition_digest,
)
from yantra.context.definitions import (
    MAX_DEFINITION_TEXT_BYTES,
    DefinitionEntry,
)
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import ProvenanceSource

OWNER_A = UUID("11111111-1111-4111-8111-111111111111")
TENANT_A = UUID("22222222-2222-4222-8222-222222222222")
OWNER_B = UUID("33333333-3333-4333-8333-333333333333")
TENANT_B = UUID("44444444-4444-4444-8444-444444444444")

ZERO_DIGEST = "0" * 64


def principal(owner_id: UUID = OWNER_A, tenant_id: UUID = TENANT_A) -> Principal:
    return Principal(
        owner_id=owner_id,
        tenant_id=tenant_id,
        instance_id=uuid4(),
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def payload(
    *,
    name: str = "helper-skill",
    content: str = "Use the calculator tool for arithmetic.",
    kind: DefinitionKind = DefinitionKind.SKILL,
) -> DefinitionPayload:
    return DefinitionPayload(kind=kind, name=name, content=content)


def key_for(
    value: DefinitionPayload,
    *,
    owner_id: UUID = OWNER_A,
    tenant_id: UUID = TENANT_A,
    version: str = "1.0.0",
) -> DefinitionKey:
    return DefinitionKey(
        owner_id=owner_id,
        tenant_id=tenant_id,
        version=version,
        digest=definition_digest(value),
    )


def test_cache_requires_a_principal() -> None:
    with pytest.raises(ContextContractError):
        DefinitionCache("not-a-principal")  # type: ignore[arg-type]


def test_store_and_retrieve_exact_definition() -> None:
    scope = principal()
    cache = DefinitionCache(scope)
    value = payload()
    key = key_for(value)

    entry = cache.put(key, value)

    assert isinstance(entry, DefinitionEntry)
    assert entry.key == key
    assert entry.payload == value
    assert entry.size_bytes > 0
    assert cache.get(key) == entry
    assert len(cache) == 1
    assert cache.total_bytes == entry.size_bytes
    assert cache.principal is scope


def test_definition_digest_is_deterministic_and_content_bound() -> None:
    first = payload(content="alpha")
    second = payload(content="beta")

    assert definition_digest(first) == definition_digest(first)
    assert definition_digest(first) != definition_digest(second)


def test_cross_owner_lookup_is_indistinguishable_from_missing() -> None:
    cache = DefinitionCache(principal())
    value = payload()
    own = key_for(value)
    cache.put(own, value)

    foreign = key_for(value, owner_id=OWNER_B)

    assert cache.get(foreign) is None
    assert cache.get(own) is not None


def test_cross_tenant_lookup_is_refused() -> None:
    cache = DefinitionCache(principal())
    value = payload()
    own = key_for(value)
    cache.put(own, value)

    foreign = key_for(value, tenant_id=TENANT_B)

    assert cache.get(foreign) is None
    assert cache.get(own) is not None


def test_cross_scope_insertion_is_refused_without_storage() -> None:
    cache = DefinitionCache(principal())
    value = payload()
    foreign = key_for(value, owner_id=OWNER_B, tenant_id=TENANT_B)

    with pytest.raises(ContextContractError):
        cache.put(foreign, value)

    assert len(cache) == 0
    assert cache.total_bytes == 0
    assert cache.get(foreign) is None


def test_cross_scope_discard_is_refused() -> None:
    cache = DefinitionCache(principal())
    value = payload()
    own = key_for(value)
    cache.put(own, value)

    foreign = key_for(value, owner_id=OWNER_B)

    assert cache.discard(foreign) is False
    assert cache.get(own) is not None


def test_enumeration_only_contains_the_bound_scope() -> None:
    cache = DefinitionCache(principal())
    values = [payload(name=name) for name in ("a", "b")]
    for value in values:
        cache.put(key_for(value), value)

    assert {key.owner_id for key in cache.keys()} == {OWNER_A}
    assert {key.tenant_id for key in cache.keys()} == {TENANT_A}


def test_second_cache_for_foreign_principal_cannot_see_entries() -> None:
    value = payload()
    key = key_for(value)

    owner_cache = DefinitionCache(principal())
    owner_cache.put(key, value)

    foreign_cache = DefinitionCache(principal(owner_id=OWNER_B, tenant_id=TENANT_B))
    assert foreign_cache.get(key) is None
    assert len(foreign_cache) == 0


def test_cross_version_retrieval_is_refused() -> None:
    cache = DefinitionCache(principal())
    value = payload()
    version_one = key_for(value, version="1.0.0")
    cache.put(version_one, value)

    version_two = key_for(value, version="2.0.0")

    assert cache.get(version_two) is None
    assert cache.get(version_one) is not None


def test_invalid_digest_is_refused_without_substitution() -> None:
    cache = DefinitionCache(principal())
    value = payload()
    wrong = key_for(value).model_copy(update={"digest": ZERO_DIGEST})

    with pytest.raises(ContextContractError):
        cache.put(wrong, value)

    assert len(cache) == 0
    assert cache.total_bytes == 0
    assert cache.get(wrong) is None
    assert cache.get(key_for(value)) is None


def test_invalid_digest_never_replaces_a_verified_entry() -> None:
    cache = DefinitionCache(principal())
    value = payload()
    good = key_for(value)
    cache.put(good, value)

    tampered_payload = payload(content="different body")
    # Reuse the verified digest but pair it with a different payload body.
    tampered = good.model_copy()
    with pytest.raises(ContextContractError):
        cache.put(tampered, tampered_payload)

    assert len(cache) == 1
    stored = cache.get(good)
    assert stored is not None
    assert stored.payload == value


def test_eviction_by_entries_respects_access_order() -> None:
    cache = DefinitionCache(principal(), max_entries=2)
    first, second, third = payload(name="a"), payload(name="b"), payload(name="c")
    key_a, key_b, key_c = key_for(first), key_for(second), key_for(third)

    cache.put(key_a, first)
    cache.put(key_b, second)
    # Accessing A makes B the least recently used entry.
    assert cache.get(key_a) is not None
    cache.put(key_c, third)

    assert len(cache) == 2
    assert cache.keys() == (key_a, key_c)
    assert cache.get(key_b) is None


def test_eviction_without_access_is_deterministic_fifo_order() -> None:
    cache = DefinitionCache(principal(), max_entries=2)
    values = [payload(name=name) for name in ("a", "b", "c")]
    keys = [key_for(value) for value in values]

    for key, value in zip(keys, values, strict=True):
        cache.put(key, value)

    assert cache.keys() == (keys[1], keys[2])


def test_byte_capacity_evicts_oldest_until_within_bound() -> None:
    values = [payload(name=name) for name in ("a", "b", "c")]
    keys = [key_for(value) for value in values]
    probe = DefinitionCache(principal(), max_entries=10)
    sizes = [probe.put(key, value).size_bytes for key, value in zip(keys, values, strict=True)]

    cache = DefinitionCache(principal(), max_entries=10, max_bytes=sizes[0] + sizes[1])
    assert cache.put(keys[0], values[0]) is not None
    assert cache.put(keys[1], values[1]) is not None
    assert cache.total_bytes == sizes[0] + sizes[1]
    cache.put(keys[2], values[2])

    assert cache.total_bytes <= cache.max_bytes
    assert cache.total_bytes == sizes[1] + sizes[2]
    assert cache.keys() == (keys[1], keys[2])


def test_oversized_definition_is_refused_before_allocation() -> None:
    value = payload()
    key = key_for(value)
    probe = DefinitionCache(principal())
    size = probe.put(key, value).size_bytes
    cache = DefinitionCache(
        principal(), max_entries=10, max_bytes=size * 4, max_entry_bytes=size - 1
    )

    with pytest.raises(ContextContractError):
        cache.put(key, value)

    assert len(cache) == 0
    assert cache.total_bytes == 0


def test_replacing_a_retained_key_does_not_double_count_bytes() -> None:
    cache = DefinitionCache(principal())
    value = payload()
    key = key_for(value)

    first = cache.put(key, value)
    second = cache.put(key, value)

    assert first == second
    assert len(cache) == 1
    assert cache.total_bytes == second.size_bytes


def test_only_host_definitions_are_admitted() -> None:
    for provenance in (
        ProvenanceSource.USER,
        ProvenanceSource.MODEL,
        ProvenanceSource.TOOL,
        ProvenanceSource.EXTERNAL,
    ):
        with pytest.raises(ValidationError):
            DefinitionPayload(
                kind=DefinitionKind.SKILL,
                name="helper-skill",
                content="body",
                provenance=provenance,
            )


def test_oversized_definition_content_is_rejected_before_caching() -> None:
    with pytest.raises(ValidationError):
        payload(content="x" * (MAX_DEFINITION_TEXT_BYTES + 1))


def test_discard_and_clear_release_bytes() -> None:
    cache = DefinitionCache(principal())
    first, second = payload(name="a"), payload(name="b")
    key_a, key_b = key_for(first), key_for(second)
    cache.put(key_a, first)
    cache.put(key_b, second)

    assert cache.discard(key_a) is True
    assert cache.discard(key_a) is False
    assert len(cache) == 1

    cache.clear()
    assert len(cache) == 0
    assert cache.total_bytes == 0


def test_capacity_configuration_must_be_positive() -> None:
    with pytest.raises(ContextContractError):
        DefinitionCache(principal(), max_entries=0)
    with pytest.raises(ContextContractError):
        DefinitionCache(principal(), max_bytes=0)
    with pytest.raises(ContextContractError):
        DefinitionCache(principal(), max_entry_bytes=0)
