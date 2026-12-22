"""Explicitly selected approved skill resources as host context supplements.

This module is a host-owned adapter for the verified local supplement port in
:mod:`yantra.runtime.supplements`. It is never composed automatically: a host
must construct it with one authenticated principal, exact trusted run pins and
its own live policy/tool providers, then install it as the run's
``HostSupplementPort``.

Each turn the adapter:

* accepts only the predefined agent-turn purpose and the exact bound
  owner/tenant/instance scope; any other request fails closed;
* reads the host's *current* policy and available-tool set through callables,
  so scope loss, policy denial or tool loss is observed on the next turn; the
  host catalogue is intersected with the tool names authorized for this exact
  engine turn, so a globally present tool excluded from this turn cannot
  satisfy a skill requirement;
* re-resolves every selected skill root from stored metadata through
  :meth:`~yantra.skills.registry.SkillRegistry.resolve_metadata` at the pinned
  exact version, which re-checks approval, revocation, runtime compatibility and
  the approved dependency graph without requesting any package bytes;
* compares the resolved rule/package and manifest digests plus the immutable
  resolution digest of the entire dependency graph and effective capability
  set with the pins captured by the host at run start; a reversioned, revoked,
  foreign or mutated pin fails closed before any loader callback;
* then loads only the explicitly selected declared paths of that exact
  immutable package through
  :meth:`~yantra.skills.registry.SkillRegistry.load_selected_resources`, decodes
  bounded UTF-8 text and rejects non-text media, invalid UTF-8, control-laden
  or oversized fragments.

Rendered fragments are lower-trust ``External`` provenance user data of kind
``skill``. They are never host instructions, never create a system/developer
message, never register a tool, never execute code and never add a scope or
permission. Unselected and binary resources are not hydrated, and nothing is
cached across turns, so a revocation takes effect on the next model turn.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Protocol, cast, runtime_checkable

from yantra.context.assembly import (
    MAX_HOST_SUPPLEMENTS,
    MAX_SUPPLEMENT_TEXT_BYTES,
    MAX_SUPPLEMENT_TOTAL_TEXT_BYTES,
    HostSupplement,
)
from yantra.context.definitions import (
    MAX_DEFINITION_TEXT_BYTES,
    DefinitionAdmission,
    DefinitionBinding,
    DefinitionEntry,
    DefinitionKey,
    DefinitionKind,
    DefinitionPayload,
    ScopedDefinitionCache,
    definition_digest,
)
from yantra.context.segments import SegmentKind
from yantra.core.identity import Principal
from yantra.core.lineage import Classification
from yantra.core.messages import ProvenanceSource
from yantra.core.serialization import canonical_json_dumps
from yantra.runtime.supplements import (
    MAX_REQUEST_TOOL_NAMES,
    SupplementPurpose,
    SupplementRequest,
)
from yantra.skills.manifest import (
    SkillError,
    SkillManifest,
    SkillManifestInvalidError,
    parse_runtime_version,
    require_safe_skill_path,
)
from yantra.skills.package import SkillFile
from yantra.skills.registry import (
    MAX_AVAILABLE_TOOLS,
    SkillMetadataResolution,
    SkillRegistry,
    SkillResolutionPinMismatchError,
    SkillResourceLoad,
)
from yantra.tools.policy import PolicyContext, PolicyDecision, PolicyEffect, PolicyReason

# ---------------------------------------------------------------------------
# Public constants.
# ---------------------------------------------------------------------------

#: Bounds for one adapter configuration.
MAX_SELECTIONS_CEILING: Final = 16
MAX_PATHS_PER_SELECTION_CEILING: Final = 8
MAX_SOURCE_REF_LENGTH: Final = 128

_SKILL_ID_PATTERN: Final = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?$")
_VERSION_PATTERN: Final = re.compile(
    r"^(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})$"
)
_SHA256_PATTERN: Final = re.compile(r"^[0-9a-f]{64}$")
_PATH_TOKEN_PATTERN: Final = re.compile(r"[^A-Za-z0-9_.:-]+")
_TURN_TOOL_NAME_PATTERN: Final = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$")

#: Media types that may be decoded as bounded skill text.
_TEXT_MEDIA_TYPES: Final = frozenset({"text/markdown", "text/plain", "application/json"})
_TEXT_MEDIA_PREFIX: Final = "text/"

#: Schema of the bounded body retained for one immutable skill definition.
SKILL_DEFINITION_BODY_SCHEMA: Final = "yantra.skill.definition-body.v1"


# ---------------------------------------------------------------------------
# Immutable skill definition payloads for bounded route reuse.
# ---------------------------------------------------------------------------


def skill_definition_payload(
    skill_id: str,
    version: str,
    fragments: Sequence[tuple[str, str]],
) -> DefinitionPayload:
    """Build the immutable host definition payload for one pinned skill selection.

    The body is a bounded canonical encoding of the exact selected paths and
    their text in declared order, so its canonical digest pins the complete
    rendered definition. A selection whose combined body exceeds the definition
    text bound is not reusable through the cache and is refused by validation.
    """
    document: dict[str, Any] = {
        "skill_id": skill_id,
        "version": version,
        "files": [{"path": path, "text": text} for path, text in fragments],
    }
    content = canonical_json_dumps(
        document,
        schema_version=SKILL_DEFINITION_BODY_SCHEMA,
        max_bytes=MAX_DEFINITION_TEXT_BYTES,
    )
    return DefinitionPayload(kind=DefinitionKind.SKILL, name=skill_id, content=content)


def skill_definition_digest(
    skill_id: str,
    version: str,
    fragments: Sequence[tuple[str, str]],
) -> str:
    """Return the canonical digest of one pinned skill definition payload."""
    return definition_digest(skill_definition_payload(skill_id, version, fragments))


@runtime_checkable
class SkillRouteBindingProvider(Protocol):
    """Trusted host provider of the exact route binding for the current turn.

    It receives the authenticated minimal turn request and returns the immutable
    ``DefinitionBinding`` for this route, or ``None`` when no bound reuse is
    available. It is metadata only: authorization is still checked live on
    every turn and by the cache authority on every retrieval.
    """

    def __call__(self, request: SupplementRequest) -> DefinitionBinding | None:
        """Return the exact route binding for this turn, or ``None``."""
        ...


# ---------------------------------------------------------------------------
# Errors. Messages never echo caller-controlled content.
# ---------------------------------------------------------------------------


class SkillSupplementError(SkillError):
    """Base class for host-composed skill supplement failures."""

    code = "skill_supplement_error"


class SkillSupplementInvalidError(SkillSupplementError):
    """A configuration, request or selected fragment is invalid or out of bounds."""

    code = "skill_supplement_invalid"


class SkillSupplementPinMismatchError(SkillSupplementError):
    """A resolved exact version no longer matches the host's captured run pins."""

    code = "skill_supplement_pin_mismatch"


# ---------------------------------------------------------------------------
# Exact host pins.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SkillResourceSelection:
    """One exact skill version and the declared paths the host selected.

    ``package_digest``, ``manifest_digest`` and ``resolution_digest`` are
    captured by the host when it decides the run configuration. They are
    re-checked against every fresh resolution; a different digest at the same
    version fails closed rather than silently loading newer content. The
    resolution digest additionally binds the immutable dependency graph and
    the effective capability set, so a changed closure is detected even when
    the root package itself is unchanged.
    """

    skill_id: str
    version: str
    package_digest: str
    manifest_digest: str
    resolution_digest: str
    paths: tuple[str, ...]

    def __post_init__(self) -> None:
        _require_selection_identifier(self.skill_id, "skill_id", _SKILL_ID_PATTERN)
        _require_selection_identifier(self.version, "version", _VERSION_PATTERN)
        _require_selection_digest(self.package_digest, "package_digest")
        _require_selection_digest(self.manifest_digest, "manifest_digest")
        _require_selection_digest(self.resolution_digest, "resolution_digest")
        paths = _require_selection_paths(self.paths)
        seen: set[str] = set()
        for path in paths:
            if path in seen:
                raise SkillSupplementInvalidError("a selection declares a duplicate path")
            seen.add(path)


# ---------------------------------------------------------------------------
# Adapter.
# ---------------------------------------------------------------------------


class SkillSupplementAdapter:
    """Host-owned, per-turn loader for explicitly selected approved skill text.

    Construction captures the authenticated principal, exact run pins, the
    runtime version and the *providers* of current policy and available tools.
    Nothing is loaded at construction and nothing is cached between turns.
    """

    def __init__(
        self,
        *,
        registry: object,
        principal: object,
        selections: object,
        runtime_version: object,
        policy_provider: Callable[[], PolicyContext],
        available_tools_provider: Callable[[], set[str] | frozenset[str]],
        clock: Callable[[], datetime],
        max_text_bytes: int = MAX_SUPPLEMENT_TEXT_BYTES,
        max_total_bytes: int = MAX_SUPPLEMENT_TOTAL_TEXT_BYTES,
        definition_cache: object | None = None,
        route_binding_provider: object | None = None,
    ) -> None:
        if not isinstance(registry, SkillRegistry):
            raise SkillSupplementInvalidError("a SkillRegistry is required")
        if not isinstance(principal, Principal):
            raise SkillSupplementInvalidError("an authenticated Principal is required")
        self._principal = principal
        self._registry = registry
        self._selections = _configured_selections(selections)
        self._runtime_version = _require_runtime_version(runtime_version)
        if not callable(policy_provider):
            raise SkillSupplementInvalidError("policy_provider must be callable")
        if not callable(available_tools_provider):
            raise SkillSupplementInvalidError("available_tools_provider must be callable")
        if not callable(clock):
            raise SkillSupplementInvalidError("clock must be callable")
        self._policy_provider = policy_provider
        self._available_tools_provider = available_tools_provider
        self._clock = clock
        if definition_cache is not None and not isinstance(definition_cache, ScopedDefinitionCache):
            raise SkillSupplementInvalidError("a ScopedDefinitionCache is required")
        if route_binding_provider is not None and not callable(route_binding_provider):
            raise SkillSupplementInvalidError("route_binding_provider must be callable")
        self._definition_cache: ScopedDefinitionCache | None = definition_cache
        self._route_binding_provider = cast(
            "SkillRouteBindingProvider | None", route_binding_provider
        )
        self._max_text_bytes = _require_bytes_bound(
            "max_text_bytes", max_text_bytes, MAX_SUPPLEMENT_TEXT_BYTES
        )
        self._max_total_bytes = _require_bytes_bound(
            "max_total_bytes", max_total_bytes, MAX_SUPPLEMENT_TOTAL_TEXT_BYTES
        )
        total_paths = sum(len(selection.paths) for selection in self._selections)
        if total_paths > MAX_HOST_SUPPLEMENTS:
            raise SkillSupplementInvalidError(
                "the selected path set exceeds the assembled supplement bound"
            )

    @property
    def selections(self) -> tuple[SkillResourceSelection, ...]:
        """The exact host pins, in declared order."""
        return self._selections

    async def supplements_for_turn(self, request: SupplementRequest) -> tuple[HostSupplement, ...]:
        """Re-resolve and return bounded text for exactly this turn, or raise.

        Raises a typed skill or context error on any mismatch. Returning a
        partial selection is never attempted: the first failure aborts the
        turn before any provider call.
        """
        _require_request_scope(request, self._principal)
        policy = _require_policy(self._policy_provider())
        host_tools = _require_available_tools(self._available_tools_provider())
        # A tool present in the host catalogue but not authorized for this
        # exact engine turn can never satisfy a skill requirement.
        available_tools = host_tools & _authorized_turn_tools(request)
        retrieved_at = _require_clock_reading(self._clock())
        binding = self._current_binding(request)

        rendered: list[HostSupplement] = []
        total_bytes = 0
        for selection in self._selections:
            metadata = self._resolve_exact(selection, policy, available_tools)
            _validate_selected_text(metadata.root_manifest, selection.paths, self._max_text_bytes)
            fragments = (
                self._cached_fragments(selection, binding, retrieved_at)
                if binding is not None
                else None
            )
            if fragments is None:
                fragments = self._load_fragments(
                    selection, policy, available_tools, binding, retrieved_at
                )
            for path, text in fragments:
                total_bytes += len(text.encode("utf-8"))
                if total_bytes > self._max_total_bytes:
                    raise SkillSupplementInvalidError(
                        "selected skill text exceeds the per-turn byte bound"
                    )
                rendered.append(
                    HostSupplement(
                        kind=SegmentKind.SKILL,
                        owner_id=self._principal.owner_id,
                        tenant_id=self._principal.tenant_id,
                        source_ref=_source_ref(selection, path),
                        source_version=selection.version,
                        retrieved_at=retrieved_at,
                        sensitivity=Classification.USER_PRIVATE,
                        provenance=ProvenanceSource.EXTERNAL,
                        text=text,
                    )
                )
        return tuple(rendered)

    # -- internals ---------------------------------------------------------

    def _resolve_exact(
        self,
        selection: SkillResourceSelection,
        policy: PolicyContext,
        available_tools: frozenset[str],
    ) -> SkillMetadataResolution:
        """Re-resolve one pinned root metadata and require every digest."""
        return _resolve_pinned_metadata(
            self._registry,
            self._principal,
            selection,
            policy,
            available_tools,
            self._runtime_version,
        )

    # -- bounded definition reuse (optional) -------------------------------

    def _current_binding(self, request: SupplementRequest) -> DefinitionBinding | None:
        """Return the trusted route binding for this turn, or fall back."""
        if self._definition_cache is None or self._route_binding_provider is None:
            return None
        try:
            candidate = self._route_binding_provider(request)
        except Exception:  # noqa: BLE001 - binding failures fall back, never leak
            return None
        if not isinstance(candidate, DefinitionBinding):
            return None
        if (
            candidate.owner_id != self._principal.owner_id
            or candidate.tenant_id != self._principal.tenant_id
        ):
            return None
        return candidate

    def _load_fragments(
        self,
        selection: SkillResourceSelection,
        policy: PolicyContext,
        available_tools: frozenset[str],
        binding: DefinitionBinding | None,
        retrieved_at: datetime,
    ) -> tuple[tuple[str, str], ...]:
        """Load the exact selected resources, optionally admitting reuse."""
        # The captured root and whole-graph digest are already verified above;
        # only now may the host loader be asked for exact bytes, and the
        # registry re-checks the captured digest under its own lock immediately
        # before calling that loader.
        try:
            loaded = self._registry.load_selected_resources(
                self._principal,
                policy,
                selection.skill_id,
                selection.version,
                runtime_version=self._runtime_version,
                paths=selection.paths,
                available_tools=available_tools,
                expected_resolution_digest=selection.resolution_digest,
            )
        except SkillResolutionPinMismatchError:
            raise SkillSupplementPinMismatchError(
                "the resolved dependency graph or capability set changed under the run pin"
            ) from None
        _require_loaded_pin(loaded, selection)
        fragments = tuple(
            (file.path, _bounded_text(file, self._max_text_bytes)) for file in loaded.files
        )
        if binding is not None:
            self._store_cached_fragments(selection, fragments, binding, retrieved_at)
        return fragments

    def _cached_fragments(
        self,
        selection: SkillResourceSelection,
        binding: DefinitionBinding,
        retrieved_at: datetime,
    ) -> tuple[tuple[str, str], ...] | None:
        """Return a live cached definition, or ``None`` on any miss or error."""
        try:
            keyed = self._cache_key_and_admission(selection, binding, retrieved_at)
            if keyed is None:
                return None
            key, admission = keyed
            cache = self._definition_cache
            if cache is None:
                return None
            entry = cache.fetch_bound(key, admission=admission, binding=binding)
            if entry is None:
                return None
            return _decode_definition_entry(entry, key, selection, self._max_text_bytes)
        except Exception:  # noqa: BLE001 - any cache error is a miss, never leaked
            return None

    def _store_cached_fragments(
        self,
        selection: SkillResourceSelection,
        fragments: tuple[tuple[str, str], ...],
        binding: DefinitionBinding,
        retrieved_at: datetime,
    ) -> None:
        """Admit the pinned definition for reuse; every error falls back."""
        try:
            if binding.skill_digest is None:
                return
            payload = skill_definition_payload(selection.skill_id, selection.version, fragments)
            digest = definition_digest(payload)
            if not hmac.compare_digest(digest, binding.skill_digest):
                # The route binding does not name this pinned definition.
                return
            keyed = self._cache_key_and_admission(selection, binding, retrieved_at, digest=digest)
            if keyed is None:
                return
            key, admission = keyed
            cache = self._definition_cache
            if cache is None:
                return
            cache.put_bound(key, payload, admission=admission, binding=binding)
        except Exception:  # noqa: BLE001 - cache failures never alter the turn
            return

    def _cache_key_and_admission(
        self,
        selection: SkillResourceSelection,
        binding: DefinitionBinding,
        retrieved_at: datetime,
        *,
        digest: str | None = None,
    ) -> tuple[DefinitionKey, DefinitionAdmission] | None:
        cache = self._definition_cache
        if cache is None or binding.skill_digest is None:
            return None
        key = DefinitionKey(
            owner_id=self._principal.owner_id,
            tenant_id=self._principal.tenant_id,
            version=selection.version,
            digest=digest if digest is not None else binding.skill_digest,
        )
        admission = DefinitionAdmission(
            grant_ref=binding.grant_ref,
            grant_digest=binding.grant_digest,
            source_revision=binding.source_revision,
            model_version=binding.model_version,
            purpose=binding.purpose,
            expires_at=_admission_expiry(retrieved_at, cache.max_ttl_seconds),
            binding=binding,
        )
        return key, admission


class PinnedSkillDispatchGuard:
    """Explicit host guard that narrows dispatch for pinned skill contributions.

    Construction resolves every pinned root under the live policy and host
    catalogue to capture exactly which tools the contribution requires. Each
    authorization re-resolves the same exact pins; if any root no longer
    resolves (revoked, unapproved, incompatible, or lost scope/tool authority)
    the contributed tools are denied. Tools outside the contribution yield no
    opinion, so base run permissions are preserved and no package text or
    declaration can widen access.
    """

    def __init__(
        self,
        *,
        registry: object,
        principal: object,
        selections: object,
        runtime_version: object,
        policy_provider: Callable[[], PolicyContext],
        available_tools_provider: Callable[[], set[str] | frozenset[str]],
    ) -> None:
        if not isinstance(registry, SkillRegistry):
            raise SkillSupplementInvalidError("a SkillRegistry is required")
        if not isinstance(principal, Principal):
            raise SkillSupplementInvalidError("an authenticated Principal is required")
        self._registry = registry
        self._principal = principal
        self._selections = _configured_selections(selections)
        self._runtime_version = _require_runtime_version(runtime_version)
        if not callable(policy_provider):
            raise SkillSupplementInvalidError("policy_provider must be callable")
        if not callable(available_tools_provider):
            raise SkillSupplementInvalidError("available_tools_provider must be callable")
        self._policy_provider = policy_provider
        self._available_tools_provider = available_tools_provider
        # Fail composition early if the pins cannot resolve under current
        # authority; the host must not install a guard it cannot justify.
        self._contributed_tools = self._required_tools_now()

    @property
    def contributed_tools(self) -> frozenset[str]:
        """The tools the pinned contribution required when it was captured."""
        return self._contributed_tools

    def authorize_dispatch(self, *, principal: Principal, tool_name: str) -> PolicyDecision | None:
        """Return a denial only when this exact pinned contribution has lapsed.

        ``None`` means the guard has no opinion; the engine's own run authority
        and policy still decide. A denial is never an approval and never widens
        anything.
        """
        if tool_name not in self._contributed_tools:
            return None
        if (
            principal.owner_id != self._principal.owner_id
            or principal.tenant_id != self._principal.tenant_id
            or principal.instance_id != self._principal.instance_id
        ):
            return _dispatch_denied(PolicyReason.MISSING_BINDING)
        try:
            required = self._required_tools_now()
        except Exception:
            # Missing, malformed or failing live authority fails closed.
            return _dispatch_denied(PolicyReason.POLICY_RESTRICTED)
        if tool_name not in required:
            return _dispatch_denied(PolicyReason.POLICY_RESTRICTED)
        return None

    def _required_tools_now(self) -> frozenset[str]:
        policy = _require_policy(self._policy_provider())
        available = _require_available_tools(self._available_tools_provider())
        required: set[str] = set()
        for selection in self._selections:
            resolution = _resolve_pinned_metadata(
                self._registry,
                self._principal,
                selection,
                policy,
                available,
                self._runtime_version,
            )
            required.update(resolution.effective_tools)
        return frozenset(required)


def _resolve_pinned_metadata(
    registry: SkillRegistry,
    principal: Principal,
    selection: SkillResourceSelection,
    policy: PolicyContext,
    available_tools: frozenset[str],
    runtime_version: str,
) -> SkillMetadataResolution:
    """Resolve one pinned root from metadata and require every captured digest."""
    resolution = registry.resolve_metadata(
        principal,
        policy,
        selection.skill_id,
        selection.version,
        runtime_version=runtime_version,
        available_tools=available_tools,
    )
    root = resolution.root
    if root.skill_id != selection.skill_id or root.version != selection.version:
        raise SkillSupplementPinMismatchError("the resolved root identity is not the pinned one")
    if not hmac.compare_digest(root.package_digest, selection.package_digest):
        raise SkillSupplementPinMismatchError(
            "the resolved package digest does not match the captured run pin"
        )
    if not hmac.compare_digest(root.manifest_digest, selection.manifest_digest):
        raise SkillSupplementPinMismatchError(
            "the resolved manifest digest does not match the captured run pin"
        )
    if not hmac.compare_digest(resolution.resolution_digest, selection.resolution_digest):
        raise SkillSupplementPinMismatchError(
            "the resolved dependency graph or capability set changed under the run pin"
        )
    return resolution


def _require_loaded_pin(loaded: SkillResourceLoad, selection: SkillResourceSelection) -> None:
    """Re-check the exact pins on the graph returned by the selective load."""
    root = loaded.root
    if root.skill_id != selection.skill_id or root.version != selection.version:
        raise SkillSupplementPinMismatchError("the loaded root identity is not the pinned one")
    if not hmac.compare_digest(root.package_digest, selection.package_digest):
        raise SkillSupplementPinMismatchError(
            "the loaded package digest does not match the captured run pin"
        )
    if not hmac.compare_digest(root.manifest_digest, selection.manifest_digest):
        raise SkillSupplementPinMismatchError(
            "the loaded manifest digest does not match the captured run pin"
        )
    if not hmac.compare_digest(loaded.resolution_digest, selection.resolution_digest):
        raise SkillSupplementPinMismatchError(
            "the loaded dependency graph or capability set changed under the run pin"
        )
    if tuple(file.path for file in loaded.files) != selection.paths:
        raise SkillSupplementInvalidError("the loaded files do not match the selected paths")


def _dispatch_denied(reason: PolicyReason) -> PolicyDecision:
    return PolicyDecision(effect=PolicyEffect.DENY, reason=reason)


def _admission_expiry(retrieved_at: datetime, ttl_seconds: int) -> datetime:
    """Return the exact next bounded TTL boundary for one admission.

    Exact admission equality requires every repeated turn in the same window to
    present the identical expiry; anchoring to a deterministic boundary of the
    bounded TTL keeps that identity while never extending beyond the ceiling.
    """
    epoch = int(retrieved_at.timestamp())
    boundary = ((epoch // ttl_seconds) + 1) * ttl_seconds
    return datetime.fromtimestamp(boundary, tz=UTC)


def _decode_definition_entry(
    entry: DefinitionEntry,
    key: DefinitionKey,
    selection: SkillResourceSelection,
    maximum: int,
) -> tuple[tuple[str, str], ...] | None:
    """Decode a cached skill definition only if it exactly matches the pin."""
    if entry.key != key:
        return None
    payload = entry.payload
    if payload.kind is not DefinitionKind.SKILL or payload.name != selection.skill_id:
        return None
    if definition_digest(payload) != key.digest:
        return None
    try:
        document: object = json.loads(payload.content)
    except (ValueError, TypeError):
        return None
    if not isinstance(document, dict):
        return None
    body = cast("dict[str, object]", document)
    if body.get("schema_version") != SKILL_DEFINITION_BODY_SCHEMA:
        return None
    if body.get("skill_id") != selection.skill_id:
        return None
    if body.get("version") != selection.version:
        return None
    files = body.get("files")
    if not isinstance(files, list):
        return None
    file_items = cast("list[object]", files)
    if len(file_items) != len(selection.paths):
        return None
    fragments: list[tuple[str, str]] = []
    for expected_path, item in zip(selection.paths, file_items, strict=True):
        if not isinstance(item, dict):
            return None
        record = cast("dict[str, object]", item)
        path = record.get("path")
        text = record.get("text")
        if not isinstance(path, str) or path != expected_path or not isinstance(text, str):
            return None
        if not text or "\x00" in text or len(text.encode("utf-8")) > maximum:
            return None
        fragments.append((path, text))
    return tuple(fragments)


# ---------------------------------------------------------------------------
# Validation helpers.
# ---------------------------------------------------------------------------


def _require_selection_identifier(value: object, name: str, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise SkillSupplementInvalidError(f"a selected {name} is malformed")
    return value


def _require_runtime_version(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise SkillSupplementInvalidError("runtime_version must be a dotted version")
    try:
        parse_runtime_version(value)
    except SkillManifestInvalidError:
        raise SkillSupplementInvalidError("runtime_version must be a dotted version") from None
    return value


def _require_selection_digest(value: object, name: str) -> str:
    if not isinstance(value, str) or _SHA256_PATTERN.fullmatch(value) is None:
        raise SkillSupplementInvalidError(f"a selected {name} is malformed")
    return value


def _require_selection_paths(value: object) -> tuple[str, ...]:
    if not isinstance(value, tuple) or not value:
        raise SkillSupplementInvalidError("a selection requires a non-empty path tuple")
    items = cast("tuple[object, ...]", value)
    if len(items) > MAX_PATHS_PER_SELECTION_CEILING:
        raise SkillSupplementInvalidError("a selection declares too many paths")
    paths: list[str] = []
    for path in items:
        if not isinstance(path, str):
            raise SkillSupplementInvalidError("a selected path must be text")
        try:
            require_safe_skill_path(path)
        except SkillManifestInvalidError:
            raise SkillSupplementInvalidError("a selected path is not a safe skill path") from None
        paths.append(path)
    return tuple(paths)


def _configured_selections(value: object) -> tuple[SkillResourceSelection, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise SkillSupplementInvalidError("selections must be a sequence of selections")
    items = cast("Sequence[object]", value)
    if len(items) > MAX_SELECTIONS_CEILING:
        raise SkillSupplementInvalidError("the configured selection set exceeds its bound")
    checked: list[SkillResourceSelection] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        if not isinstance(item, SkillResourceSelection):
            raise SkillSupplementInvalidError(
                "a configured selection is not a SkillResourceSelection"
            )
        key = (item.skill_id, item.version)
        if key in seen:
            raise SkillSupplementInvalidError("the selection set repeats a skill version")
        seen.add(key)
        checked.append(item)
    return tuple(checked)


def _require_request_scope(request: object, principal: Principal) -> None:
    if not isinstance(request, SupplementRequest):
        raise SkillSupplementInvalidError("a SupplementRequest is required")
    if request.purpose is not SupplementPurpose.AGENT_MODEL_TURN:
        raise SkillSupplementInvalidError("only the predefined agent-turn purpose is accepted")
    if (
        request.owner_id != principal.owner_id
        or request.tenant_id != principal.tenant_id
        or request.instance_id != principal.instance_id
    ):
        raise SkillSupplementInvalidError("the supplement request is outside the bound principal")


def _require_policy(value: object) -> PolicyContext:
    if not isinstance(value, PolicyContext):
        raise SkillSupplementInvalidError("a current PolicyContext is required")
    return value


def _require_available_tools(value: object) -> frozenset[str]:
    if not isinstance(value, (set, frozenset)):
        raise SkillSupplementInvalidError("available tools must be a set of tool names")
    candidates = cast("set[object] | frozenset[object]", value)
    if len(candidates) > MAX_AVAILABLE_TOOLS:
        raise SkillSupplementInvalidError("the host tool set exceeds the supported ceiling")
    tools: set[str] = set()
    for tool in candidates:
        if not isinstance(tool, str) or not tool:
            raise SkillSupplementInvalidError("an available tool name is malformed")
        tools.add(tool)
    return frozenset(tools)


def _authorized_turn_tools(request: SupplementRequest) -> frozenset[str]:
    """The tool names this authenticated engine turn authorized, revalidated."""
    if len(request.authorized_tool_names) > MAX_REQUEST_TOOL_NAMES:
        raise SkillSupplementInvalidError("the turn tool set exceeds the supported ceiling")
    tools: set[str] = set()
    for tool in request.authorized_tool_names:
        if _TURN_TOOL_NAME_PATTERN.fullmatch(tool) is None:
            raise SkillSupplementInvalidError("a turn-authorized tool name is malformed")
        tools.add(tool)
    return frozenset(tools)


def _require_clock_reading(value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise SkillSupplementInvalidError("the trusted clock must return an aware datetime")
    return value


def _require_bytes_bound(name: str, value: object, ceiling: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SkillSupplementInvalidError(f"{name} must be a positive integer")
    if not 0 < value <= ceiling:
        raise SkillSupplementInvalidError(f"{name} exceeds the supported ceiling")
    return value


def _validate_selected_text(manifest: SkillManifest, paths: tuple[str, ...], maximum: int) -> None:
    """Reject ineligible declared resources before requesting any bytes."""
    resources = {resource.path: resource for resource in manifest.resources}
    for path in paths:
        if path == manifest.instructions:
            continue
        resource = resources.get(path)
        if resource is None:
            raise SkillSupplementInvalidError("a selected path is not declared by the package")
        _require_text_media_type(resource.media_type)
        if resource.size_bytes is not None and resource.size_bytes > maximum:
            raise SkillSupplementInvalidError("a selected skill resource exceeds the text bound")


def _require_text_media_type(media_type: str) -> None:
    if media_type not in _TEXT_MEDIA_TYPES and not media_type.startswith(_TEXT_MEDIA_PREFIX):
        raise SkillSupplementInvalidError("a selected skill resource is not text")


def _bounded_text(file: SkillFile, maximum: int) -> str:
    """Decode one declared file as strict UTF-8 text within the byte bound."""
    _require_text_media_type(file.media_type)
    if len(file.content) > maximum:
        raise SkillSupplementInvalidError("a selected skill resource exceeds the text bound")
    try:
        text = file.content.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise SkillSupplementInvalidError("a selected skill resource is not valid UTF-8") from None
    if not text or "\x00" in text:
        raise SkillSupplementInvalidError("a selected skill resource is empty or not plain text")
    return text


def _source_ref(selection: SkillResourceSelection, path: str) -> str:
    """Build a bounded, deterministic, grammar-safe source reference."""
    token = _PATH_TOKEN_PATTERN.sub(".", path).strip(".")
    reference = f"skill:{selection.skill_id}.{selection.version}:{token}"
    if len(reference) > MAX_SOURCE_REF_LENGTH:
        digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:16]
        reference = f"skill:{selection.skill_id}.{selection.version}:p{digest}"
    return reference


__all__ = [
    "MAX_PATHS_PER_SELECTION_CEILING",
    "MAX_SELECTIONS_CEILING",
    "SKILL_DEFINITION_BODY_SCHEMA",
    "PinnedSkillDispatchGuard",
    "SkillResourceSelection",
    "SkillRouteBindingProvider",
    "SkillSupplementAdapter",
    "SkillSupplementError",
    "SkillSupplementInvalidError",
    "SkillSupplementPinMismatchError",
    "skill_definition_digest",
    "skill_definition_payload",
]
