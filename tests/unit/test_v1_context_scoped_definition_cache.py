"""Scoped reusable definition access with live authorization and expiry (7.3/7.5).

Covers the host accessor layered over the existing bounded definition cache:

* a served hit re-verifies the exact admission binding (grant ref/digest, source
  revision, model version, purpose) and consults the host authority every time;
* the guarded accessor exposes no underlying cache handle and accepts no
  per-call clock, so expiry cannot be defeated and authorization cannot be
  bypassed;
* listing applies the same expiry, lineage and live authorization checks as a
  fetch, so an independently revoked definition is absent from ``keys()`` before
  any fetch observes it;
* wrong scope/tenant, stale revision/grant/model/purpose bindings, a tampered
  digest, an expired admission and an authority error all behave exactly like a
  miss and remove the entry when discovered, without leaking host messages;
* entry/byte caps, digest verification and plain primitive behaviour are
  unchanged, one live admission is retained per definition identity, and mutable
  caller copies cannot alter retained state.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from yantra.context import (
    ContextContractError,
    DefinitionAccessAuthority,
    DefinitionAdmission,
    DefinitionBinding,
    DefinitionCache,
    DefinitionEntry,
    DefinitionKey,
    DefinitionKind,
    DefinitionPayload,
    ScopedDefinitionCache,
    definition_digest,
)
from yantra.context.definitions import (
    MAX_DEFINITION_TEXT_BYTES,
    MAX_DEFINITION_TTL_SECONDS,
)
from yantra.core.identity import Principal, TrustLevel

OWNER_A = UUID("11111111-1111-4111-8111-111111111111")
TENANT_A = UUID("22222222-2222-4222-8222-222222222222")
OWNER_B = UUID("33333333-3333-4333-8333-333333333333")
TENANT_B = UUID("44444444-4444-4444-8444-444444444444")

BASE = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
GRANT_DIGEST = "a" * 64


class FrozenClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class AuthoritySpy:
    """Records live checks; can be flipped to refuse or to raise."""

    def __init__(
        self,
        allow: bool = True,
        error: Exception | None = None,
        hook: Callable[[], None] | None = None,
    ) -> None:
        self.allow = allow
        self.error = error
        self.hook = hook
        self.calls: list[DefinitionKey] = []

    def is_authorized(
        self,
        *,
        principal: Principal,
        key: DefinitionKey,
        admission: DefinitionAdmission,
    ) -> bool:
        self.calls.append(key)
        if self.hook is not None:
            self.hook()
        if self.error is not None:
            raise self.error
        return self.allow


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
    version: str = "1.0.0",
    owner_id: UUID = OWNER_A,
    tenant_id: UUID = TENANT_A,
) -> DefinitionKey:
    return DefinitionKey(
        owner_id=owner_id,
        tenant_id=tenant_id,
        version=version,
        digest=definition_digest(value),
    )


def admission(
    *,
    expires_at: datetime = BASE + timedelta(minutes=10),
    grant_ref: str = "grant.alpha",
    grant_digest: str = GRANT_DIGEST,
    source_revision: str = "rev.1",
    model_version: str = "1.0.0",
    purpose: str = "agent.model-turn",
) -> DefinitionAdmission:
    return DefinitionAdmission(
        grant_ref=grant_ref,
        grant_digest=grant_digest,
        source_revision=source_revision,
        model_version=model_version,
        purpose=purpose,
        expires_at=expires_at,
    )


def route_binding(
    key: DefinitionKey,
    **overrides: Any,
) -> DefinitionBinding:
    values: dict[str, Any] = {
        "owner_id": key.owner_id,
        "tenant_id": key.tenant_id,
        "account_id": "account.primary",
        "source_revision": "rev.1",
        "grant_ref": "grant.alpha",
        "grant_digest": GRANT_DIGEST,
        "provider_policy_version": "policy.1",
        "skill_digest": key.digest,
        "model_version": "1.0.0",
        "tokenizer_version": "tok.1",
        "purpose": "agent.model-turn",
        "destination": "openrouter:openai/gpt-4o",
    }
    values.update(overrides)
    return DefinitionBinding(**values)


def admission_for_binding(
    binding: DefinitionBinding,
    *,
    expires_at: datetime | None = None,
) -> DefinitionAdmission:
    expires = expires_at or BASE + timedelta(minutes=10)
    return DefinitionAdmission(
        grant_ref=binding.grant_ref,
        grant_digest=binding.grant_digest,
        source_revision=binding.source_revision,
        model_version=binding.model_version,
        purpose=binding.purpose,
        expires_at=expires,
    )


def accessor(
    *,
    cache: DefinitionCache | None = None,
    authority: AuthoritySpy | None = None,
    clock: FrozenClock | None = None,
) -> ScopedDefinitionCache:
    return ScopedDefinitionCache(
        cache if cache is not None else DefinitionCache(principal()),
        authority if authority is not None else AuthoritySpy(),
        clock=clock if clock is not None else FrozenClock(BASE),
    )


def test_hit_repeats_authorization_and_preserves_payload() -> None:
    spy = AuthoritySpy()
    scoped = accessor(authority=spy)
    value = payload()
    key = key_for(value)
    bound = admission()
    scoped.put(key, value, admission=bound)

    first = scoped.fetch(key, admission=bound)
    second = scoped.fetch(key, admission=bound)

    assert first is not None and second is not None
    assert first.payload == value and second.payload == value
    assert first.admission == bound
    assert spy.calls == [key, key]
    assert scoped.keys() == (key,)
    # Listing repeats the live check rather than serving a cached decision.
    assert spy.calls == [key, key, key]


def test_wrong_scope_and_tenant_never_hydrate() -> None:
    spy = AuthoritySpy()
    scoped = accessor(authority=spy)
    value = payload()
    key = key_for(value)
    bound = admission()
    scoped.put(key, value, admission=bound)

    foreign_owner = key_for(value, owner_id=OWNER_B)
    foreign_tenant = key_for(value, tenant_id=TENANT_B)

    assert scoped.fetch(foreign_owner, admission=bound) is None
    assert scoped.fetch(foreign_tenant, admission=bound) is None
    assert spy.calls == []
    with pytest.raises(ContextContractError):
        scoped.put(foreign_owner, value, admission=bound)
    assert scoped.fetch(key, admission=bound) is not None


def test_stale_revision_grant_model_or_purpose_bindings_do_not_hydrate() -> None:
    spy = AuthoritySpy()
    scoped = accessor(authority=spy)
    value = payload()
    key = key_for(value)
    bound = admission()
    scoped.put(key, value, admission=bound)

    stale = (
        admission(grant_digest="b" * 64),
        admission(grant_ref="grant.beta"),
        admission(source_revision="rev.2"),
        admission(model_version="2.0.0"),
        admission(purpose="other.purpose"),
        admission(expires_at=BASE + timedelta(minutes=11)),
    )
    for candidate in stale:
        assert scoped.fetch(key, admission=candidate) is None

    assert spy.calls == []
    assert scoped.fetch(key, admission=bound) is not None
    assert spy.calls == [key]


def test_independent_revocation_is_invisible_to_listing_before_any_fetch() -> None:
    cache = DefinitionCache(principal())
    spy = AuthoritySpy()
    scoped = accessor(cache=cache, authority=spy)
    value = payload()
    key = key_for(value)
    bound = admission()
    scoped.put(key, value, admission=bound)
    assert scoped.keys() == (key,)

    spy.allow = False

    # Listing alone must observe the revocation and prune the entry first.
    assert scoped.keys() == ()
    assert cache.keys() == ()
    assert spy.calls == [key, key]
    # A later fetch cannot reach authority because the entry is already gone.
    assert scoped.fetch(key, admission=bound) is None
    assert spy.calls == [key, key]


def test_revoked_entry_cannot_be_served_or_listed() -> None:
    cache = DefinitionCache(principal())
    spy = AuthoritySpy(allow=False)
    scoped = accessor(cache=cache, authority=spy)
    value = payload()
    key = key_for(value)
    bound = admission()
    scoped.put(key, value, admission=bound)

    assert scoped.fetch(key, admission=bound) is None
    assert spy.calls == [key]
    # The refusal discarded the entry, so a later miss never reaches authority.
    assert scoped.fetch(key, admission=bound) is None
    assert spy.calls == [key]
    assert scoped.keys() == ()
    assert cache.keys() == ()


def test_explicit_invalidation_removes_matching_grant_and_listing() -> None:
    cache = DefinitionCache(principal())
    scoped = accessor(cache=cache, authority=AuthoritySpy())
    alpha_value = payload(name="alpha-skill")
    beta_value = payload(name="beta-skill")
    alpha_key = key_for(alpha_value)
    beta_key = key_for(beta_value)
    scoped.put(alpha_key, alpha_value, admission=admission(grant_ref="grant.alpha"))
    scoped.put(beta_key, beta_value, admission=admission(grant_ref="grant.beta"))

    assert scoped.invalidate(grant_ref="grant.alpha") == 1
    assert scoped.keys() == (beta_key,)
    assert alpha_key not in cache.keys()
    assert scoped.fetch(alpha_key, admission=admission(grant_ref="grant.alpha")) is None

    with pytest.raises(ContextContractError, match="explicit invalidation"):
        scoped.invalidate()
    assert scoped.invalidate(source_revision="rev.1") == 1
    assert scoped.keys() == ()
    assert cache.keys() == ()


def test_exact_invalidation_keeps_unrelated_definitions() -> None:
    scoped = accessor(authority=AuthoritySpy())
    first = payload(name="alpha-skill")
    second = payload(name="beta-skill")
    first_key, second_key = key_for(first), key_for(second)
    scoped.put(first_key, first, admission=admission(grant_ref="grant.alpha"))
    scoped.put(second_key, second, admission=admission(grant_ref="grant.beta"))

    assert scoped.invalidate(first_key, grant_ref="grant.beta") == 0
    assert scoped.invalidate(first_key) == 1
    assert scoped.keys() == (second_key,)


def test_expiration_wins_with_the_injected_host_clock() -> None:
    clock = FrozenClock(BASE)
    spy = AuthoritySpy()
    scoped = accessor(authority=spy, clock=clock)
    value = payload()
    key = key_for(value)
    bound = admission(expires_at=BASE + timedelta(seconds=60))
    scoped.put(key, value, admission=bound)

    clock.now = BASE + timedelta(seconds=59)
    assert scoped.fetch(key, admission=bound) is not None

    clock.now = BASE + timedelta(seconds=60)
    assert scoped.fetch(key, admission=bound) is None
    assert scoped.keys() == ()
    assert spy.calls == [key]
    assert scoped.prune() == 0


def test_no_public_call_accepts_a_clock_override() -> None:
    clock = FrozenClock(BASE)
    scoped = accessor(clock=clock)
    value = payload()
    key = key_for(value)
    bound = admission(expires_at=BASE + timedelta(seconds=60))
    scoped.put(key, value, admission=bound)

    # Move the host clock past expiry: the entry is dead regardless of callers.
    clock.now = BASE + timedelta(seconds=61)
    untyped = cast(Any, scoped)

    with pytest.raises(TypeError):
        untyped.fetch(key, admission=bound, now=BASE)
    with pytest.raises(TypeError):
        untyped.put(key, value, admission=admission(), now=BASE)
    with pytest.raises(TypeError):
        untyped.keys(now=BASE)
    with pytest.raises(TypeError):
        untyped.prune(now=BASE)

    # Without any override the injected clock alone governs expiry.
    assert scoped.fetch(key, admission=bound) is None


def test_expired_or_overlong_admissions_are_refused_at_insertion() -> None:
    clock = FrozenClock(BASE)
    scoped = accessor(clock=clock)
    value = payload()
    key = key_for(value)

    with pytest.raises(ContextContractError, match="already expired"):
        scoped.put(key, value, admission=admission(expires_at=BASE))

    with pytest.raises(ContextContractError, match="bounded TTL"):
        scoped.put(
            key,
            value,
            admission=admission(
                expires_at=BASE + timedelta(seconds=MAX_DEFINITION_TTL_SECONDS + 1)
            ),
        )

    with pytest.raises(ContextContractError, match="max_ttl_seconds"):
        ScopedDefinitionCache(
            DefinitionCache(principal()),
            AuthoritySpy(),
            clock=clock,
            max_ttl_seconds=MAX_DEFINITION_TTL_SECONDS + 1,
        )


def test_entry_and_byte_bounds_still_apply_through_the_accessor() -> None:
    cache = DefinitionCache(principal(), max_entries=2)
    scoped = accessor(cache=cache)
    values = [payload(name=f"skill-{index}") for index in range(3)]
    keys = [key_for(value) for value in values]
    for key, value in zip(keys, values, strict=True):
        scoped.put(key, value, admission=admission())

    assert scoped.keys() == (keys[1], keys[2])
    assert scoped.fetch(keys[0], admission=admission()) is None
    assert scoped.fetch(keys[2], admission=admission()) is not None

    with pytest.raises(ValidationError):
        payload(name="oversized", content="x" * (MAX_DEFINITION_TEXT_BYTES + 1))

    narrow = DefinitionCache(principal(), max_entry_bytes=8)
    with pytest.raises(ContextContractError, match="per-entry byte cap"):
        accessor(cache=narrow).put(key_for(payload()), payload(), admission=admission())
    assert narrow.keys() == ()


def test_mutable_caller_copies_cannot_change_retained_state() -> None:
    spy = AuthoritySpy()
    scoped = accessor(authority=spy)
    value = payload()
    key = key_for(value)
    bound = admission()
    entry = scoped.put(key, value, admission=bound)

    forged_payload = value.model_copy(update={"content": "forged replacement"})
    forged_admission = bound.model_copy(update={"expires_at": BASE + timedelta(hours=5)})
    assert forged_payload.content != value.content
    assert entry.payload.content == value.content

    assert scoped.fetch(key, admission=forged_admission) is None
    assert spy.calls == []
    served = scoped.fetch(key, admission=bound)
    assert served is not None and served.payload.content == value.content


def test_digest_lineage_is_reverified_on_every_hit() -> None:
    cache = DefinitionCache(principal())
    spy = AuthoritySpy()
    scoped = accessor(cache=cache, authority=spy)
    value = payload()
    key = key_for(value)
    bound = admission()
    entry = cache.put(key, value, admission=bound)

    tampered = DefinitionEntry(
        key=key,
        payload=payload(name="other-skill", content="different body"),
        size_bytes=entry.size_bytes,
        admission=bound,
    )
    cache._entries[key.as_tuple()] = tampered  # type: ignore[attr-defined]

    assert scoped.fetch(key, admission=bound) is None
    assert spy.calls == []
    assert cache.keys() == ()


def test_listing_reverifies_lineage_and_hides_tampered_entries() -> None:
    cache = DefinitionCache(principal())
    spy = AuthoritySpy()
    value = payload()
    key = key_for(value)
    bound = admission()
    entry = cache.put(key, value, admission=bound)

    tampered = DefinitionEntry(
        key=key,
        payload=payload(name="other-skill", content="different body"),
        size_bytes=entry.size_bytes,
        admission=bound,
    )
    cache._entries[key.as_tuple()] = tampered  # type: ignore[attr-defined]

    scoped = accessor(cache=cache, authority=spy)
    assert scoped.keys() == ()
    assert spy.calls == []
    assert cache.keys() == ()


def test_plain_primitive_entries_are_not_served_by_the_accessor() -> None:
    cache = DefinitionCache(principal())
    scoped = accessor(cache=cache, authority=AuthoritySpy())
    value = payload()
    key = key_for(value)
    cache.put(key, value)

    assert scoped.fetch(key, admission=admission()) is None
    assert scoped.keys() == ()
    assert cache.keys() == (key,)


def test_authority_error_is_a_silent_miss_and_never_leaks_messages() -> None:
    cache = DefinitionCache(principal())
    spy = AuthoritySpy(error=RuntimeError("authorization store unavailable"))
    scoped = accessor(cache=cache, authority=spy)
    value = payload()
    key = key_for(value)
    bound = admission()
    scoped.put(key, value, admission=bound)

    # No exception text reaches the caller; it is indistinguishable from a miss.
    assert scoped.fetch(key, admission=bound) is None
    assert cache.keys() == ()

    scoped.put(key, value, admission=bound)
    assert scoped.keys() == ()
    assert cache.keys() == ()
    assert spy.calls == [key, key]


def test_one_live_admission_per_definition_identity() -> None:
    cache = DefinitionCache(principal())
    scoped = accessor(cache=cache)
    value = payload()
    key = key_for(value)
    first = admission(grant_ref="grant.alpha")
    second = admission(grant_ref="grant.beta")

    scoped.put(key, value, admission=first)
    scoped.put(key, value, admission=second)

    assert len(cache) == 1
    assert scoped.keys() == (key,)
    assert scoped.fetch(key, admission=first) is None
    assert scoped.fetch(key, admission=second) is not None


def test_authority_port_is_runtime_checkable() -> None:
    assert isinstance(AuthoritySpy(), DefinitionAccessAuthority)
    with pytest.raises(ContextContractError):
        ScopedDefinitionCache(DefinitionCache(principal()), object())


def test_fetch_discards_expired_entry_when_clock_advances_during_authorization() -> None:
    cache = DefinitionCache(principal())
    clock = FrozenClock(BASE)
    value = payload()
    key = key_for(value)
    bound = admission(expires_at=BASE + timedelta(seconds=60))

    def expire() -> None:
        clock.now = BASE + timedelta(seconds=60)

    spy = AuthoritySpy(hook=expire)
    scoped = accessor(cache=cache, authority=spy, clock=clock)
    scoped.put(key, value, admission=bound)

    assert scoped.fetch(key, admission=bound) is None
    assert spy.calls == [key]
    assert cache.keys() == ()
    assert scoped.keys() == ()


def test_fetch_regression_during_authorization_fails_closed_for_only_that_key() -> None:
    cache = DefinitionCache(principal())
    clock = FrozenClock(BASE)
    value = payload()
    other = payload(name="other-skill")
    key = key_for(value)
    other_key = key_for(other)
    bound = admission(expires_at=BASE + timedelta(seconds=60))

    def regress() -> None:
        clock.now = BASE - timedelta(seconds=1)

    spy = AuthoritySpy(hook=regress)
    scoped = accessor(cache=cache, authority=spy, clock=clock)
    scoped.put(key, value, admission=bound)
    scoped.put(other_key, other, admission=admission(grant_ref="grant.beta"))

    with pytest.raises(ContextContractError, match="regressed"):
        scoped.fetch(key, admission=bound)
    assert spy.calls == [key]
    assert cache.keys() == (other_key,)


@pytest.mark.parametrize("allow", [True, False])
def test_fetch_deletion_during_authorization_is_a_miss(allow: bool) -> None:
    cache = DefinitionCache(principal())
    value = payload()
    key = key_for(value)
    bound = admission()

    def remove() -> None:
        assert cache.discard(key)

    spy = AuthoritySpy(allow=allow, hook=remove)
    scoped = accessor(cache=cache, authority=spy)
    scoped.put(key, value, admission=bound)

    assert scoped.fetch(key, admission=bound) is None
    assert spy.calls == [key]
    assert cache.keys() == ()


@pytest.mark.parametrize("allow", [True, False])
def test_fetch_replacement_during_authorization_is_preserved(allow: bool) -> None:
    cache = DefinitionCache(principal())
    clock = FrozenClock(BASE)
    value = payload()
    key = key_for(value)
    old_bound = admission(expires_at=BASE + timedelta(seconds=60))
    new_bound = admission(grant_ref="grant.beta", expires_at=BASE + timedelta(minutes=10))
    scoped: ScopedDefinitionCache

    def replace() -> None:
        clock.now = BASE + timedelta(seconds=60)
        scoped.put(key, value, admission=new_bound)

    spy = AuthoritySpy(allow=allow, hook=replace)
    scoped = accessor(cache=cache, authority=spy, clock=clock)
    scoped.put(key, value, admission=old_bound)

    assert scoped.fetch(key, admission=old_bound) is None
    assert cache.keys() == (key,)
    assert spy.calls == [key]

    spy.allow = True
    spy.hook = None
    served = scoped.fetch(key, admission=new_bound)
    assert served is not None and served.admission == new_bound
    assert spy.calls == [key, key]


def test_listing_rechecks_expiry_after_authorization() -> None:
    cache = DefinitionCache(principal())
    clock = FrozenClock(BASE)
    value = payload()
    key = key_for(value)
    bound = admission(expires_at=BASE + timedelta(seconds=60))

    def expire() -> None:
        clock.now = BASE + timedelta(seconds=60)

    spy = AuthoritySpy(hook=expire)
    scoped = accessor(cache=cache, authority=spy, clock=clock)
    scoped.put(key, value, admission=bound)

    assert scoped.keys() == ()
    assert spy.calls == [key]
    assert cache.keys() == ()


@pytest.mark.parametrize("remove", [False, True])
def test_later_listing_callback_cannot_leave_earlier_key_stale(remove: bool) -> None:
    cache = DefinitionCache(principal())
    clock = FrozenClock(BASE)
    first, second = payload(), payload(name="other-skill")
    first_key, second_key = key_for(first), key_for(second)
    first_expiry = BASE + timedelta(seconds=60)

    def change_first() -> None:
        if spy.calls[-1] == second_key:
            if remove:
                assert cache.discard(first_key)
            else:
                clock.now = first_expiry

    spy = AuthoritySpy(hook=change_first)
    scoped = accessor(cache=cache, authority=spy, clock=clock)
    scoped.put(first_key, first, admission=admission(expires_at=first_expiry))
    scoped.put(second_key, second, admission=admission(grant_ref="grant.beta"))

    assert scoped.keys() == (second_key,)
    assert spy.calls == [first_key, second_key]
    assert cache.keys() == (second_key,)


def test_listing_regression_during_authorization_fails_closed_for_only_that_key() -> None:
    cache = DefinitionCache(principal())
    clock = FrozenClock(BASE)
    value = payload()
    other = payload(name="other-skill")
    key = key_for(value)
    other_key = key_for(other)
    bound = admission(expires_at=BASE + timedelta(seconds=60))

    def regress() -> None:
        clock.now = BASE - timedelta(seconds=1)

    spy = AuthoritySpy(hook=regress)
    scoped = accessor(cache=cache, authority=spy, clock=clock)
    scoped.put(key, value, admission=bound)
    scoped.put(other_key, other, admission=admission(grant_ref="grant.beta"))

    with pytest.raises(ContextContractError, match="regressed"):
        scoped.keys()
    assert spy.calls == [key]
    assert cache.keys() == (other_key,)


@pytest.mark.parametrize("allow", [True, False])
def test_listing_deletion_during_authorization_omits_entry(allow: bool) -> None:
    cache = DefinitionCache(principal())
    value = payload()
    key = key_for(value)
    bound = admission()

    def remove() -> None:
        assert cache.discard(key)

    spy = AuthoritySpy(allow=allow, hook=remove)
    scoped = accessor(cache=cache, authority=spy)
    scoped.put(key, value, admission=bound)

    assert scoped.keys() == ()
    assert spy.calls == [key]
    assert cache.keys() == ()


@pytest.mark.parametrize("allow", [True, False])
def test_listing_replacement_during_authorization_is_preserved(allow: bool) -> None:
    cache = DefinitionCache(principal())
    clock = FrozenClock(BASE)
    value = payload()
    key = key_for(value)
    old_bound = admission(expires_at=BASE + timedelta(seconds=60))
    new_bound = admission(grant_ref="grant.beta", expires_at=BASE + timedelta(minutes=10))
    scoped: ScopedDefinitionCache

    def replace() -> None:
        clock.now = BASE + timedelta(seconds=60)
        scoped.put(key, value, admission=new_bound)

    spy = AuthoritySpy(allow=allow, hook=replace)
    scoped = accessor(cache=cache, authority=spy, clock=clock)
    scoped.put(key, value, admission=old_bound)

    assert scoped.keys() == ()
    assert spy.calls == [key]
    assert cache.keys() == (key,)

    spy.allow = True
    spy.hook = None
    assert scoped.keys() == (key,)
    assert spy.calls == [key, key]


def test_lru_order_parity_with_primitive_cache() -> None:
    cache = DefinitionCache(principal(), max_entries=2)
    scoped = accessor(cache=cache)
    values = [payload(name=f"skill-{index}") for index in range(3)]
    keys = [key_for(value) for value in values]
    for key, value in zip(keys, values, strict=True):
        scoped.put(key, value, admission=admission())

    assert scoped.keys() == (keys[1], keys[2])
    assert scoped.fetch(keys[1], admission=admission()) is not None
    assert cache.keys() == (keys[2], keys[1])
    assert scoped.keys() == (keys[2], keys[1])

    scoped.put(keys[0], values[0], admission=admission())
    assert cache.keys() == (keys[1], keys[0])
    assert scoped.fetch(keys[2], admission=admission()) is None


def test_bound_route_round_trip_uses_same_entry_and_reauthorizes() -> None:
    cache = DefinitionCache(principal())
    spy = AuthoritySpy()
    scoped = accessor(cache=cache, authority=spy)
    value = payload()
    key = key_for(value)
    route = route_binding(key)
    bound = admission_for_binding(route)

    stored = scoped.put_bound(key, value, admission=bound, binding=route)
    assert stored.admission is not None
    assert stored.admission.binding == route
    assert len(cache) == 1
    assert scoped.keys() == (key,)
    assert spy.calls == [key]

    # A legacy admission alone cannot enter or satisfy the bound route path.
    assert scoped.fetch_bound(key, admission=bound) is None
    assert scoped.fetch(key, admission=bound) is None
    assert spy.calls == [key]

    attached = bound.model_copy(update={"binding": route})
    assert scoped.fetch_bound(key, admission=attached) is stored
    assert scoped.fetch_bound(key, admission=bound, binding=route) is stored
    assert spy.calls == [key, key, key]


def test_legacy_entry_cannot_satisfy_bound_fetch() -> None:
    cache = DefinitionCache(principal())
    spy = AuthoritySpy()
    scoped = accessor(cache=cache, authority=spy)
    value = payload()
    key = key_for(value)
    legacy = admission()
    scoped.put(key, value, admission=legacy)
    assert scoped.fetch(key, admission=legacy) is not None

    route = route_binding(key)
    assert scoped.fetch_bound(key, admission=legacy) is None
    assert scoped.fetch_bound(key, admission=legacy, binding=route) is None
    assert spy.calls == [key]
    with pytest.raises(ContextContractError, match="route binding"):
        scoped.put_bound(key, value, admission=legacy)


@pytest.mark.parametrize(
    "changes",
    [
        {"owner_id": OWNER_B},
        {"tenant_id": TENANT_B},
        {"account_id": "account.secondary"},
        {"source_revision": "rev.2"},
        {"grant_ref": "grant.beta"},
        {"grant_digest": "b" * 64},
        {"provider_policy_version": "policy.2"},
        {"skill_digest": "b" * 64},
        {"model_version": "2.0.0"},
        {"tokenizer_version": "tok.2"},
        {"purpose": "other.purpose"},
        {"destination": "openrouter:openai/gpt-5"},
    ],
)
def test_each_changed_binding_dimension_cannot_satisfy_bound_fetch(
    changes: dict[str, Any],
) -> None:
    cache = DefinitionCache(principal())
    spy = AuthoritySpy()
    scoped = accessor(cache=cache, authority=spy)
    value = payload()
    key = key_for(value)
    route = route_binding(key)
    bound = admission_for_binding(route)
    stored = scoped.put_bound(key, value, admission=bound, binding=route)

    changed = route.model_copy(update=changes)
    assert scoped.fetch_bound(key, admission=bound, binding=changed) is None
    assert spy.calls == []
    assert cache.keys() == (key,)
    assert scoped.fetch_bound(key, admission=bound, binding=route) is stored
    assert spy.calls == [key]


@pytest.mark.parametrize(
    "changes",
    [
        {"grant_ref": "grant.beta"},
        {"grant_digest": "b" * 64},
        {"source_revision": "rev.2"},
        {"model_version": "2.0.0"},
        {"purpose": "other.purpose"},
        {"expires_at": BASE + timedelta(minutes=11)},
    ],
)
def test_changed_admission_dimension_cannot_satisfy_bound_fetch(
    changes: dict[str, Any],
) -> None:
    cache = DefinitionCache(principal())
    spy = AuthoritySpy()
    scoped = accessor(cache=cache, authority=spy)
    value = payload()
    key = key_for(value)
    route = route_binding(key)
    bound = admission_for_binding(route)
    stored = scoped.put_bound(key, value, admission=bound, binding=route)

    changed = bound.model_copy(update=changes)
    assert scoped.fetch_bound(key, admission=changed, binding=route) is None
    assert spy.calls == []
    assert scoped.fetch_bound(key, admission=bound, binding=route) is stored
    assert spy.calls == [key]


def test_skill_route_binding_requires_exact_skill_digest() -> None:
    cache = DefinitionCache(principal())
    scoped = accessor(cache=cache)
    value = payload()
    key = key_for(value)

    missing = route_binding(key, skill_digest=None)
    with pytest.raises(ContextContractError, match="binding"):
        scoped.put_bound(key, value, admission=admission_for_binding(missing), binding=missing)

    wrong = route_binding(key, skill_digest="b" * 64)
    with pytest.raises(ContextContractError, match="binding"):
        scoped.put_bound(key, value, admission=admission_for_binding(wrong), binding=wrong)

    agent_value = payload(kind=DefinitionKind.AGENT, name="planner-agent")
    agent_key = key_for(agent_value)
    agent_route = route_binding(agent_key, skill_digest=None)
    agent_bound = admission_for_binding(agent_route)
    entry = scoped.put_bound(agent_key, agent_value, admission=agent_bound, binding=agent_route)
    assert scoped.fetch_bound(agent_key, admission=agent_bound, binding=agent_route) is entry


def test_bound_fetch_live_denial_wins_and_discards() -> None:
    cache = DefinitionCache(principal())
    spy = AuthoritySpy(allow=False)
    scoped = accessor(cache=cache, authority=spy)
    value = payload()
    key = key_for(value)
    route = route_binding(key)
    bound = admission_for_binding(route)
    scoped.put_bound(key, value, admission=bound, binding=route)

    assert scoped.fetch_bound(key, admission=bound, binding=route) is None
    assert spy.calls == [key]
    assert cache.keys() == ()


@pytest.mark.parametrize(
    "selector",
    [
        "grant_ref",
        "source_revision",
        "model_version",
        "purpose",
        "destination",
        "account_id",
        "provider_policy_version",
        "skill_digest",
        "tokenizer_version",
        "binding",
    ],
)
def test_bound_route_invalidation_isolates_unrelated_entries(selector: str) -> None:
    cache = DefinitionCache(principal())
    scoped = accessor(cache=cache)
    alpha_value = payload(name="alpha-skill")
    beta_value = payload(name="beta-skill")
    legacy_value = payload(name="legacy-skill")
    alpha_key = key_for(alpha_value)
    beta_key = key_for(beta_value)
    legacy_key = key_for(legacy_value)

    alpha_route = route_binding(alpha_key)
    alpha_bound = admission_for_binding(alpha_route)
    beta_route = route_binding(
        beta_key,
        account_id="account.secondary",
        source_revision="rev.2",
        grant_ref="grant.beta",
        grant_digest="b" * 64,
        provider_policy_version="policy.2",
        skill_digest=beta_key.digest,
        model_version="2.0.0",
        tokenizer_version="tok.2",
        purpose="other.purpose",
        destination="openrouter:openai/gpt-5",
    )
    beta_bound = admission_for_binding(beta_route)
    legacy_admission = admission(
        grant_ref="grant.legacy",
        grant_digest="c" * 64,
        source_revision="rev.legacy",
        model_version="0.9.0",
        purpose="legacy.purpose",
    )

    scoped.put_bound(alpha_key, alpha_value, admission=alpha_bound, binding=alpha_route)
    scoped.put_bound(beta_key, beta_value, admission=beta_bound, binding=beta_route)
    scoped.put(legacy_key, legacy_value, admission=legacy_admission)

    selectors: dict[str, Any] = (
        {"binding": alpha_route}
        if selector == "binding"
        else {selector: getattr(alpha_route, selector)}
    )
    assert cast(Any, scoped).invalidate(**selectors) == 1
    assert cache.keys() == (beta_key, legacy_key)
    assert scoped.fetch_bound(beta_key, admission=beta_bound, binding=beta_route) is not None


@pytest.mark.parametrize("selector", ["owner_id", "tenant_id"])
def test_owner_and_tenant_invalidation_skip_plain_primitive_entries(selector: str) -> None:
    cache = DefinitionCache(principal())
    scoped = accessor(cache=cache)
    bound_value = payload(name="bound-skill")
    plain_value = payload(name="plain-skill")
    bound_key = key_for(bound_value)
    plain_key = key_for(plain_value)
    route = route_binding(bound_key)
    bound = admission_for_binding(route)
    scoped.put_bound(bound_key, bound_value, admission=bound, binding=route)
    cache.put(plain_key, plain_value)

    expected = OWNER_A if selector == "owner_id" else TENANT_A
    assert cast(Any, scoped).invalidate(**{selector: expected}) == 1
    assert cache.keys() == (plain_key,)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("account_id", ""),
        ("account_id", "x" * 193),
        ("destination", "destination with space"),
        ("destination", "x" * 193),
        ("provider_policy_version", "x" * 129),
        ("tokenizer_version", "bad tokenizer"),
        ("skill_digest", "z" * 64),
        ("purpose", "1invalid"),
    ],
)
def test_binding_metadata_is_typed_immutable_and_bounded(field: str, value: str) -> None:
    key = key_for(payload())
    with pytest.raises(ValidationError):
        route_binding(key, **{field: value})

    route = route_binding(key)
    with pytest.raises(ValidationError):
        cast(Any, route).account_id = "changed"
    with pytest.raises(ValidationError):
        DefinitionBinding(**cast(Any, {**route.model_dump(), "unexpected": "value"}))


def test_bound_fetch_uses_same_bounded_lru_cache() -> None:
    cache = DefinitionCache(principal(), max_entries=2)
    scoped = accessor(cache=cache)
    values = [payload(name=f"bound-skill-{index}") for index in range(3)]
    keys = [key_for(value) for value in values]
    routes = [route_binding(key) for key in keys]
    bounds = [admission_for_binding(route) for route in routes]
    stored = [
        scoped.put_bound(key, value, admission=bound, binding=route)
        for key, value, bound, route in zip(keys, values, bounds, routes, strict=True)
    ]

    # The first insertion was evicted by the existing entry bound.
    assert len(cache) == 2
    assert scoped.fetch_bound(keys[0], admission=bounds[0], binding=routes[0]) is None
    served = scoped.fetch_bound(keys[1], admission=bounds[1], binding=routes[1])
    assert served is stored[1]
    assert cache.keys() == (keys[2], keys[1])
