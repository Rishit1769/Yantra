"""Focused tests for route-bound reuse of pinned skill definitions (§7.3/§7.5).

The adapter is an optional composition over the existing ``ScopedDefinitionCache``
bound path. Every test is in memory: no network, filesystem, persistence or
provider call is exercised, and no Windows parity evidence is claimed.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from yantra.context.definitions import (
    DefinitionAdmission,
    DefinitionBinding,
    DefinitionCache,
    DefinitionKey,
    ScopedDefinitionCache,
)
from yantra.core.identity import Principal, TrustLevel
from yantra.runtime.supplements import SupplementPurpose, SupplementRequest
from yantra.skills.manifest import SCHEMA_VERSION, parse_skill_manifest
from yantra.skills.package import load_skill_package
from yantra.skills.registry import (
    SkillPackageHolder,
    SkillPackageIndex,
    SkillRegistry,
    SkillReviewAuthority,
    SkillScopeUnmetError,
    SkillVersionRevokedError,
)
from yantra.skills.supplements import (
    SkillResourceSelection,
    SkillSupplementAdapter,
    skill_definition_digest,
)
from yantra.tools.policy import PolicyContext

OWNER = UUID(int=1)
TENANT = UUID(int=2)
INSTANCE = UUID(int=3)
RUNTIME = "1.5.0"
NOW = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)
GRANT_DIGEST = "a" * 64


class _AllowVerifier:
    def verify(self, request: Any) -> bool:
        return True


def _principal(owner: UUID = OWNER, tenant: UUID = TENANT, instance: UUID = INSTANCE) -> Principal:
    return Principal(
        owner_id=owner,
        tenant_id=tenant,
        instance_id=instance,
        channel="local",
        policy_ref="local:skills",
        trust_level=TrustLevel.STANDARD,
    )


def _policy(*, granted: tuple[str, ...] = ()) -> PolicyContext:
    return PolicyContext(
        granted_scopes=frozenset(granted),
        denied_scopes=frozenset(),
        approval_required_scopes=frozenset(),
    )


def _resource(path: str, data: bytes, media_type: str = "text/markdown") -> dict[str, Any]:
    return {
        "path": path,
        "media_type": media_type,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
        "data": data,
    }


def _package(
    *,
    skill_id: str = "alpha",
    version: str = "1.0.0",
    scopes: tuple[str, ...] = (),
    tools: tuple[str, ...] = (),
) -> Any:
    resources = (_resource("checklist.md", b"- [ ] Read the diff\n"),)
    files: dict[str, bytes] = {"SKILL.md": b"# Alpha\n\nUse the checklist.\n"}
    for resource in resources:
        files[str(resource["path"])] = resource.pop("data")
    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "skill_id": skill_id,
        "version": version,
        "runtime_compatibility": ">=1.0,<2",
        "instructions": "SKILL.md",
        "resources": list(resources),
        "requires_tools": list(tools),
        "requested_scopes": list(scopes),
        "dependencies": [],
        "provenance": "local",
    }
    manifest = parse_skill_manifest(document)
    return load_skill_package(manifest, files, runtime_version=RUNTIME)


class _RecordingLoader:
    """Host loader that records every requested holder and path set."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self._files = files
        self.calls: list[tuple[object, frozenset[str]]] = []

    def load(
        self, holder: SkillPackageHolder, manifest: Any, paths: frozenset[str]
    ) -> dict[str, bytes]:
        self.calls.append((holder.token, frozenset(paths)))
        return {path: self._files[path] for path in paths}


def _package_files(package: Any) -> dict[str, bytes]:
    files = {package.instructions.path: package.instructions.content}
    files.update({resource.path: resource.content for resource in package.resources})
    return files


def _deferred_registry(package: Any, loader: _RecordingLoader) -> SkillRegistry:
    registry = SkillRegistry(verifier=_AllowVerifier(), package_loader=loader)
    registry.index_candidate(
        _principal(),
        SkillPackageIndex(
            manifest=package.manifest,
            package_digest=package.package_digest,
            holder=SkillPackageHolder(token=package.manifest.skill_id),
            instruction_sha256=package.instructions.sha256,
            instruction_size_bytes=package.instructions.size_bytes,
        ),
    )
    registry.approve(
        _principal(),
        SkillReviewAuthority(reviewer_ref="reviewer-1", policy_ref="policy:skills"),
        package.manifest.skill_id,
        package.manifest.version,
        expected_package_digest=package.package_digest,
    )
    return registry


class _Host:
    """Fixed trusted clock plus live policy/tools."""

    def __init__(
        self,
        policy: PolicyContext | None = None,
        tools: frozenset[str] = frozenset(),
    ) -> None:
        self.policy = policy or _policy()
        self.tools = tools

    def clock(self) -> datetime:
        return NOW


class _Authority:
    """Host live authority for the scoped cache."""

    def __init__(self, allow: bool = True) -> None:
        self.allow = allow
        self.calls: list[DefinitionKey] = []

    def is_authorized(
        self,
        *,
        principal: Principal,
        key: DefinitionKey,
        admission: DefinitionAdmission,
    ) -> bool:
        self.calls.append(key)
        return self.allow


class _Bindings:
    """Mutable host route binding provider for one test sequence."""

    def __init__(self, binding: DefinitionBinding) -> None:
        self.binding: DefinitionBinding | None = binding

    def __call__(self, request: SupplementRequest) -> DefinitionBinding | None:
        return self.binding


class _WrongType:
    def __call__(self, request: SupplementRequest) -> Any:
        return "not-a-binding"


def _pin(
    registry: SkillRegistry,
    package: Any,
    host: _Host,
    *paths: str,
) -> SkillResourceSelection:
    manifest = package.manifest
    resolution = registry.resolve_metadata(
        _principal(),
        host.policy,
        manifest.skill_id,
        manifest.version,
        runtime_version=RUNTIME,
        available_tools=host.tools,
    )
    return SkillResourceSelection(
        skill_id=manifest.skill_id,
        version=manifest.version,
        package_digest=package.package_digest,
        manifest_digest=manifest.digest,
        resolution_digest=resolution.resolution_digest,
        paths=tuple(paths),
    )


def _fragments(package: Any, *paths: str) -> tuple[tuple[str, str], ...]:
    files = _package_files(package)
    return tuple((path, files[path].decode("utf-8")) for path in paths)


def _binding(package: Any, *paths: str, **overrides: Any) -> DefinitionBinding:
    manifest = package.manifest
    values: dict[str, Any] = {
        "owner_id": OWNER,
        "tenant_id": TENANT,
        "account_id": "account.primary",
        "source_revision": "rev.1",
        "grant_ref": "grant.alpha",
        "grant_digest": GRANT_DIGEST,
        "provider_policy_version": "policy.1",
        "skill_digest": skill_definition_digest(
            manifest.skill_id, manifest.version, _fragments(package, *paths)
        ),
        "model_version": "1.0.0",
        "tokenizer_version": "tok.1",
        "purpose": "agent.model-turn",
        "destination": "local:test-model",
    }
    values.update(overrides)
    return DefinitionBinding(**values)


def _scoped_cache(
    authority: _Authority | None = None,
) -> tuple[ScopedDefinitionCache, _Authority]:
    spy = authority or _Authority()
    cache = DefinitionCache(_principal())
    scoped = ScopedDefinitionCache(cache, spy, clock=lambda: NOW)
    return scoped, spy


def _request(*, authorized_tool_names: tuple[str, ...] = ()) -> SupplementRequest:
    return SupplementRequest(
        purpose=SupplementPurpose.AGENT_MODEL_TURN,
        owner_id=OWNER,
        tenant_id=TENANT,
        instance_id=INSTANCE,
        model="test-model",
        step_index=0,
        authorized_tool_names=authorized_tool_names,
        remaining_input_tokens=1024,
    )


def _adapter(
    registry: SkillRegistry,
    pin: SkillResourceSelection,
    host: _Host,
    *,
    cache: ScopedDefinitionCache | None = None,
    provider: Any = None,
) -> SkillSupplementAdapter:
    kwargs: dict[str, Any] = {}
    if cache is not None:
        kwargs["definition_cache"] = cache
    if provider is not None:
        kwargs["route_binding_provider"] = provider
    return SkillSupplementAdapter(
        registry=registry,
        principal=_principal(),
        selections=(pin,),
        runtime_version=RUNTIME,
        policy_provider=lambda: host.policy,
        available_tools_provider=lambda: host.tools,
        clock=host.clock,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Reuse, route dimensions and live authorization.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_identical_turns_load_once_and_serve_the_second_from_cache() -> None:
    package = _package()
    loader = _RecordingLoader(_package_files(package))
    registry = _deferred_registry(package, loader)
    host = _Host()
    pin = _pin(registry, package, host, "checklist.md")
    cache, authority = _scoped_cache()
    route = _binding(package, "checklist.md")
    bindings = _Bindings(route)
    adapter = _adapter(registry, pin, host, cache=cache, provider=bindings)

    first = await adapter.supplements_for_turn(_request())
    second = await adapter.supplements_for_turn(_request())

    assert [item.text for item in first] == ["- [ ] Read the diff\n"]
    assert [item.text for item in second] == ["- [ ] Read the diff\n"]
    assert second == first
    assert loader.calls == [("alpha", frozenset({"checklist.md"}))]
    # The cached hit repeats live authorization against the bound key.
    assert authority.calls == [
        DefinitionKey(
            owner_id=OWNER,
            tenant_id=TENANT,
            version="1.0.0",
            digest=route.skill_digest or "",
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"account_id": "account.secondary"},
        {"provider_policy_version": "policy.2"},
        {"tokenizer_version": "tok.2"},
        {"destination": "local:other-model"},
        {"skill_digest": "b" * 64},
    ],
)
async def test_changed_binding_dimension_forces_a_reload(change: dict[str, Any]) -> None:
    package = _package()
    loader = _RecordingLoader(_package_files(package))
    registry = _deferred_registry(package, loader)
    host = _Host()
    pin = _pin(registry, package, host, "checklist.md")
    cache, _ = _scoped_cache()
    bindings = _Bindings(_binding(package, "checklist.md"))
    adapter = _adapter(registry, pin, host, cache=cache, provider=bindings)

    first = await adapter.supplements_for_turn(_request())
    bindings.binding = _binding(package, "checklist.md", **change)
    second = await adapter.supplements_for_turn(_request())

    assert [item.text for item in first] == [item.text for item in second]
    assert loader.calls == [
        ("alpha", frozenset({"checklist.md"})),
        ("alpha", frozenset({"checklist.md"})),
    ]


@pytest.mark.asyncio
async def test_live_revocation_on_the_second_turn_returns_no_content() -> None:
    package = _package()
    loader = _RecordingLoader(_package_files(package))
    registry = _deferred_registry(package, loader)
    host = _Host()
    pin = _pin(registry, package, host, "checklist.md")
    cache, _ = _scoped_cache()
    adapter = _adapter(
        registry, pin, host, cache=cache, provider=_Bindings(_binding(package, "checklist.md"))
    )

    assert len(await adapter.supplements_for_turn(_request())) == 1
    registry.revoke(
        _principal(),
        SkillReviewAuthority(reviewer_ref="reviewer-1", policy_ref="policy:skills"),
        "alpha",
        "1.0.0",
        expected_package_digest=package.package_digest,
    )
    with pytest.raises(SkillVersionRevokedError):
        await adapter.supplements_for_turn(_request())
    assert loader.calls == [("alpha", frozenset({"checklist.md"}))]


@pytest.mark.asyncio
async def test_live_scope_denial_on_the_second_turn_returns_no_content() -> None:
    package = _package(scopes=("workspace.read",))
    loader = _RecordingLoader(_package_files(package))
    registry = _deferred_registry(package, loader)
    host = _Host(policy=_policy(granted=("workspace.read",)))
    pin = _pin(registry, package, host, "checklist.md")
    cache, _ = _scoped_cache()
    adapter = _adapter(
        registry, pin, host, cache=cache, provider=_Bindings(_binding(package, "checklist.md"))
    )

    assert len(await adapter.supplements_for_turn(_request())) == 1
    host.policy = _policy(granted=())
    with pytest.raises(SkillScopeUnmetError):
        await adapter.supplements_for_turn(_request())
    assert loader.calls == [("alpha", frozenset({"checklist.md"}))]


@pytest.mark.asyncio
async def test_cache_authority_denial_is_a_miss_and_never_serves_stale() -> None:
    package = _package()
    loader = _RecordingLoader(_package_files(package))
    registry = _deferred_registry(package, loader)
    host = _Host()
    pin = _pin(registry, package, host, "checklist.md")
    cache, authority = _scoped_cache()
    adapter = _adapter(
        registry, pin, host, cache=cache, provider=_Bindings(_binding(package, "checklist.md"))
    )

    assert len(await adapter.supplements_for_turn(_request())) == 1
    authority.allow = False
    second = await adapter.supplements_for_turn(_request())
    assert [item.text for item in second] == ["- [ ] Read the diff\n"]
    assert loader.calls == [
        ("alpha", frozenset({"checklist.md"})),
        ("alpha", frozenset({"checklist.md"})),
    ]


@pytest.mark.asyncio
async def test_no_cache_injected_preserves_exact_output() -> None:
    package = _package()
    loader = _RecordingLoader(_package_files(package))
    registry = _deferred_registry(package, loader)
    host = _Host()
    pin = _pin(registry, package, host, "checklist.md")
    cache, _ = _scoped_cache()

    uncached = _adapter(registry, pin, host)
    cached = _adapter(
        registry, pin, host, cache=cache, provider=_Bindings(_binding(package, "checklist.md"))
    )

    first_uncached = await uncached.supplements_for_turn(_request())
    second_uncached = await uncached.supplements_for_turn(_request())
    first_cached = await cached.supplements_for_turn(_request())
    second_cached = await cached.supplements_for_turn(_request())

    assert first_uncached == second_uncached == first_cached == second_cached
    # Without the cache the loader runs every turn; with it only once.
    assert len(loader.calls) == 3


# ---------------------------------------------------------------------------
# Fallback and binding validation.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["none", "wrong-type", "raises", "foreign-scope"])
async def test_missing_or_bad_binding_falls_back_uncached(mode: str) -> None:
    package = _package()
    loader = _RecordingLoader(_package_files(package))
    registry = _deferred_registry(package, loader)
    host = _Host()
    pin = _pin(registry, package, host, "checklist.md")
    cache, _ = _scoped_cache()
    good = _binding(package, "checklist.md")

    def _raises(request: SupplementRequest) -> Any:
        raise RuntimeError("host secret detail")

    if mode == "none":
        provider: Any = _Bindings(good)
        provider.binding = None
    elif mode == "wrong-type":
        provider = _WrongType()
    elif mode == "raises":
        provider = _raises
    else:
        provider = _Bindings(good.model_copy(update={"owner_id": UUID(int=99)}))
    adapter = _adapter(registry, pin, host, cache=cache, provider=provider)

    first = await adapter.supplements_for_turn(_request())
    second = await adapter.supplements_for_turn(_request())

    assert [item.text for item in first] == ["- [ ] Read the diff\n"]
    assert second == first
    assert len(loader.calls) == 2
    assert cache.keys() == ()


@pytest.mark.asyncio
async def test_mismatched_skill_digest_is_not_cached_until_it_matches() -> None:
    package = _package()
    loader = _RecordingLoader(_package_files(package))
    registry = _deferred_registry(package, loader)
    host = _Host()
    pin = _pin(registry, package, host, "checklist.md")
    cache, _ = _scoped_cache()
    bindings = _Bindings(_binding(package, "checklist.md", skill_digest="b" * 64))
    adapter = _adapter(registry, pin, host, cache=cache, provider=bindings)

    assert len(await adapter.supplements_for_turn(_request())) == 1
    assert cache.keys() == ()

    bindings.binding = _binding(package, "checklist.md")
    assert len(await adapter.supplements_for_turn(_request())) == 1
    assert len(cache.keys()) == 1
    assert len(await adapter.supplements_for_turn(_request())) == 1
    # Only the two requests before the valid admission called the loader.
    assert len(loader.calls) == 2


@pytest.mark.asyncio
async def test_cache_errors_fall_back_without_leaking_messages() -> None:
    package = _package()
    loader = _RecordingLoader(_package_files(package))
    registry = _deferred_registry(package, loader)
    host = _Host()
    pin = _pin(registry, package, host, "checklist.md")

    # A cache bound to a foreign principal refuses every key as a miss/error.
    foreign = DefinitionCache(_principal(owner=UUID(int=99)))
    broken = ScopedDefinitionCache(foreign, _Authority(), clock=lambda: NOW)
    adapter = _adapter(
        registry, pin, host, cache=broken, provider=_Bindings(_binding(package, "checklist.md"))
    )

    supplied = await adapter.supplements_for_turn(_request())
    assert [item.text for item in supplied] == ["- [ ] Read the diff\n"]
    assert [item.provenance.value for item in supplied] == ["external"]
