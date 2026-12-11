"""Bounded, typed parsing of the versioned skill manifest (dream_build.md §10.1-10.3).

Scope
-----
This module is the manifest half of the skill package input seam:

* one manifest is decoded from bounded JSON bytes/text or an in-memory mapping.
  YAML/TOML and any other manifest syntax are deliberately out of scope, so the
  parser adds no dependency and cannot be tricked by an alternate grammar;
* the manifest is typed and strict: an unknown field, a duplicate JSON key, a
  wrong value type, an unsupported ``schema_version``, a malformed identifier or
  version, or an unbounded value fails the whole manifest. A package cannot
  self-assert approval, trust, grants or review state;
* every resource and instruction path is checked for absolute paths, drive and
  UNC prefixes, backslash separators, ``.``/``..`` segments, empty segments,
  alternate-data-stream colons, control characters, Windows device names,
  trailing dots/spaces and excessive length;
* the runtime compatibility range is parsed into bounded comparators and
  evaluated against an explicitly supplied runtime version. An unmet range is
  an explicit incompatible-skill error, never a silent downgrade;
* declared tool/scope/dependency fields are declarations only. Nothing here
  grants a permission, registers a tool, installs a dependency or executes
  anything;
* the manifest digest is a canonical JSON SHA-256 over the normalized fields.
  Equal manifest values produce the identical digest on every host.

What this module deliberately does not claim
--------------------------------------------
* It does not read files, verify content bytes or compute a package digest.
  That binding lives in :mod:`yantra.skills.package`.
* It does not resolve dependencies, detect cross-package cycles or lock
  versions. It only bounds and shape-checks the declared dependency list;
  graph resolution and revocation belong to the registry.
* It does not approve, quarantine, sign or publish a skill. Review state is
  registry metadata and cannot be encoded in the package.
* Prerelease/build version suffixes are not accepted yet; versions are strict
  numeric ``MAJOR.MINOR.PATCH``. This is recorded as a limitation rather than
  guessed at.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, cast

from pydantic import JsonValue

from yantra.core.errors import YantraError
from yantra.core.serialization import (
    CanonicalJSONError,
    canonical_json_digest,
    canonical_json_dumps,
    canonical_json_loads,
)

# ---------------------------------------------------------------------------
# Public constants.
# ---------------------------------------------------------------------------

#: The only manifest schema version this parser accepts.
SCHEMA_VERSION: Final = "1"

#: Domain separator for the immutable manifest digest.
MANIFEST_DIGEST_SCHEMA: Final = "skill.manifest/1"

#: Default and ceiling bounds for the raw manifest document.
DEFAULT_MANIFEST_BYTES: Final = 64 * 1024
MAX_MANIFEST_BYTES_CEILING: Final = 1024 * 1024

#: Bounds on declared manifest collections.
MAX_RESOURCES: Final = 32
MAX_TOOL_REQUIREMENTS: Final = 32
MAX_SCOPE_REQUESTS: Final = 32
MAX_DEPENDENCIES: Final = 32
MAX_COMPATIBILITY_CLAUSES: Final = 8

#: Bounds on optional discovery tags (backwards compatible: absent is empty).
MAX_TAGS: Final = 8
MAX_TAG_LENGTH: Final = 32

#: Bounds on a single portable relative path.
MAX_PATH_LENGTH: Final = 512
MAX_PATH_SEGMENTS: Final = 16
MAX_PATH_SEGMENT_LENGTH: Final = 128

#: Provenance values the manifest may declare. None of them implies approval.
PROVENANCE_VALUES: Final = frozenset({"local", "imported", "generated"})

#: Media types a declared static resource may use. Executable, archive and
#: opaque binary types are not representable.
_ALLOWED_MEDIA_TYPE_PREFIXES: Final = ("text/",)
_ALLOWED_MEDIA_TYPES: Final = frozenset(
    {
        "application/json",
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
    }
)

#: Extensions that always denote executable or installable content.
EXECUTABLE_SUFFIXES: Final = frozenset(
    {
        ".app",
        ".bat",
        ".bin",
        ".cjs",
        ".class",
        ".cmd",
        ".com",
        ".dll",
        ".dylib",
        ".exe",
        ".jar",
        ".js",
        ".mjs",
        ".msi",
        ".php",
        ".pl",
        ".ps1",
        ".py",
        ".pyc",
        ".pyo",
        ".pyw",
        ".rb",
        ".scr",
        ".sh",
        ".so",
        ".ts",
        ".wasm",
        ".zsh",
    }
)

_ALLOWED_MANIFEST_FIELDS: Final = frozenset(
    {
        "schema_version",
        "skill_id",
        "version",
        "runtime_compatibility",
        "instructions",
        "resources",
        "requires_tools",
        "requested_scopes",
        "dependencies",
        "provenance",
        "tags",
    }
)

_SKILL_ID_PATTERN: Final = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?$")
_VERSION_PATTERN: Final = re.compile(
    r"^(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})$"
)
_TOOL_TOKEN_PATTERN: Final = re.compile(r"^[a-z][a-z0-9]*(?:\.[a-z][a-z0-9_]*){1,3}$")
_SCOPE_TOKEN_PATTERN: Final = re.compile(r"^[a-z][a-z0-9]*(?:[.:][a-z][a-z0-9_-]*){1,4}$")
_SHA256_PATTERN: Final = re.compile(r"^[0-9a-f]{64}$")
_MEDIA_TYPE_PATTERN: Final = re.compile(
    r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,63}$"
)
_COMPARATOR_PATTERN: Final = re.compile(r"^(>=|<=|==|!=|>|<)\s*([0-9][0-9.]{0,20})$")
_TAG_PATTERN: Final = re.compile(r"^[a-z](?:[a-z0-9._-]{0,30}[a-z0-9])?$")
_RUNTIME_VERSION_PATTERN: Final = re.compile(r"^[0-9][0-9.]{0,20}$")
_FIELD_NAME_PATTERN: Final = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

_CONTROL_PATTERN: Final = re.compile(r"[\x00-\x1f\x7f]")
_DEVICE_NAME_PATTERN: Final = re.compile(r"(?i)^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$")


# ---------------------------------------------------------------------------
# Errors. Messages are bounded and never echo caller content.
# ---------------------------------------------------------------------------


class SkillError(YantraError):
    """Base class for skill package and manifest failures."""

    code = "skill_error"


class SkillManifestError(SkillError):
    """Base class for skill manifest failures."""

    code = "skill_manifest_error"


class SkillManifestInvalidError(SkillManifestError):
    """The manifest is malformed, mistyped or violates a safety rule."""

    code = "skill_manifest_invalid"


class SkillManifestUnsupportedError(SkillManifestError):
    """The manifest declares a schema version this build does not support."""

    code = "skill_manifest_unsupported"


class SkillRuntimeIncompatibleError(SkillManifestError):
    """The manifest's runtime compatibility range excludes this runtime."""

    code = "skill_runtime_incompatible"


# ---------------------------------------------------------------------------
# Value types.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RuntimeRange:
    """A bounded comparator set evaluated against a runtime version.

    ``clauses`` holds ``(operator, version-tuple)`` pairs. More than
    :data:`MAX_COMPATIBILITY_CLAUSES` clauses, or any malformed clause, is
    refused at parse time so evaluation is always finite and cheap.
    """

    text: str
    clauses: tuple[tuple[str, tuple[int, int, int, int]], ...]

    def contains(self, version: tuple[int, int, int, int]) -> bool:
        """Return whether every comparator is satisfied by ``version``."""
        for operator, bound in self.clauses:
            if operator == ">=" and not version >= bound:
                return False
            if operator == "<=" and not version <= bound:
                return False
            if operator == ">" and not version > bound:
                return False
            if operator == "<" and not version < bound:
                return False
            if operator == "==" and version != bound:
                return False
            if operator == "!=" and version == bound:
                return False
        return True


@dataclass(frozen=True, slots=True)
class SkillResource:
    """One declared static resource inside the package.

    ``sha256`` is required: a resource whose bytes are not exactly the declared
    content cannot be part of an immutable version. ``size_bytes`` is optional
    and, when declared, must match the actual byte count.
    """

    path: str
    media_type: str
    sha256: str
    size_bytes: int | None


@dataclass(frozen=True, slots=True)
class SkillDependency:
    """One pinned dependency declaration.

    Only exact versions are accepted. ``sha256`` optionally pins the exact
    dependency package content; resolving it belongs to the registry.
    """

    skill_id: str
    version: str
    sha256: str | None


@dataclass(frozen=True, slots=True)
class SkillManifest:
    """Validated, normalized and digested skill manifest.

    ``instructions`` is the declared instruction document path, ``resources``
    are the declared immutable resource descriptors and ``digest`` is the
    canonical digest over every field above it. The declaration fields are
    requirements only: this object grants nothing.
    """

    schema_version: str
    skill_id: str
    version: str
    runtime_compatibility: str
    compatibility: RuntimeRange
    instructions: str
    resources: tuple[SkillResource, ...]
    requires_tools: tuple[str, ...]
    requested_scopes: tuple[str, ...]
    dependencies: tuple[SkillDependency, ...]
    provenance: str
    digest: str
    tags: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Public surface.
# ---------------------------------------------------------------------------


def parse_skill_manifest(
    raw: object,
    *,
    max_bytes: int = DEFAULT_MANIFEST_BYTES,
) -> SkillManifest:
    """Validate one manifest document and return it with its digest.

    ``raw`` is bounded JSON text/bytes or an in-memory mapping. Any structural,
    typing, safety or schema violation raises ``SkillManifestInvalidError``
    (or ``SkillManifestUnsupportedError`` for a different schema version); no
    partially validated manifest is returned.
    """
    bound = _require_manifest_byte_bound(max_bytes)
    fields = _decode_document(raw, bound)
    schema_version = _require_schema_version(fields)
    _reject_unknown_fields(fields)

    skill_id = _require_identifier(fields, "skill_id", _SKILL_ID_PATTERN)
    version = _require_identifier(fields, "version", _VERSION_PATTERN)
    runtime_text, compatibility = _require_compatibility(fields)
    provenance = _require_provenance(fields)
    instructions = require_safe_skill_path(_require_text(fields, "instructions"))

    resources = _parse_resources(fields, instructions)
    requires_tools = _parse_tokens(
        fields,
        "requires_tools",
        MAX_TOOL_REQUIREMENTS,
        _TOOL_TOKEN_PATTERN,
    )
    requested_scopes = _parse_tokens(
        fields,
        "requested_scopes",
        MAX_SCOPE_REQUESTS,
        _SCOPE_TOKEN_PATTERN,
    )
    dependencies = _parse_dependencies(fields, skill_id)
    tags = _parse_tags(fields)

    draft = SkillManifest(
        schema_version=schema_version,
        skill_id=skill_id,
        version=version,
        runtime_compatibility=runtime_text,
        compatibility=compatibility,
        instructions=instructions,
        resources=resources,
        requires_tools=requires_tools,
        requested_scopes=requested_scopes,
        dependencies=dependencies,
        provenance=provenance,
        digest="",
        tags=tags,
    )
    return SkillManifest(
        schema_version=draft.schema_version,
        skill_id=draft.skill_id,
        version=draft.version,
        runtime_compatibility=draft.runtime_compatibility,
        compatibility=draft.compatibility,
        instructions=draft.instructions,
        resources=draft.resources,
        requires_tools=draft.requires_tools,
        requested_scopes=draft.requested_scopes,
        dependencies=draft.dependencies,
        provenance=draft.provenance,
        digest=manifest_digest(draft),
        tags=draft.tags,
    )


def manifest_digest(manifest: SkillManifest) -> str:
    """Return the canonical digest over every manifest field but ``digest``."""
    return canonical_json_digest(
        _manifest_document(manifest),
        schema_version=MANIFEST_DIGEST_SCHEMA,
        max_bytes=MAX_MANIFEST_BYTES_CEILING,
    )


def require_manifest_integrity(manifest: object) -> SkillManifest:
    """Return a digest-matching manifest with bounded canonical tags."""
    if not isinstance(manifest, SkillManifest):
        raise SkillManifestInvalidError("manifest must be a SkillManifest")
    if len(manifest.tags) > MAX_TAGS or manifest.tags != _parse_tags({"tags": list(manifest.tags)}):
        raise SkillManifestInvalidError("the skill manifest tags are not canonical")
    if manifest_digest(manifest) != manifest.digest:
        raise SkillManifestInvalidError("the skill manifest does not match its own digest")
    return manifest


def parse_runtime_version(value: object) -> tuple[int, int, int, int]:
    """Parse a dotted runtime version into a fixed-width comparison tuple."""
    if not isinstance(value, str) or not _RUNTIME_VERSION_PATTERN.fullmatch(value):
        raise SkillManifestInvalidError("runtime_version must be a dotted numeric version")
    parts = value.split(".")
    if not 1 <= len(parts) <= 4:
        raise SkillManifestInvalidError("runtime_version must have one to four components")
    padded = [0, 0, 0, 0]
    for index, part in enumerate(parts):
        if len(part) > 6:
            raise SkillManifestInvalidError("runtime_version components must be bounded")
        padded[index] = int(part)
    return (padded[0], padded[1], padded[2], padded[3])


def require_safe_skill_path(value: object) -> str:
    """Return a portable relative package path or raise a manifest error.

    The rules are conservative and host-independent: forward slashes only, no
    absolute or drive/UNC prefix, no ``.``/``..``/empty segment, no control
    characters or stream colons, no Windows device name in any segment, no
    trailing dot or space, and explicit length bounds.
    """
    if not isinstance(value, str) or not value:
        raise SkillManifestInvalidError("a skill package path must be a non-empty string")
    if len(value) > MAX_PATH_LENGTH:
        raise SkillManifestInvalidError("a skill package path exceeds the length bound")
    if _CONTROL_PATTERN.search(value):
        raise SkillManifestInvalidError("a skill package path contains control characters")
    if "\\" in value:
        raise SkillManifestInvalidError("a skill package path must not use backslash separators")
    if value.startswith("/"):
        raise SkillManifestInvalidError("a skill package path must be relative")
    if value.startswith("//") or ":" in value:
        raise SkillManifestInvalidError(
            "a skill package path must not carry a drive, UNC prefix or stream"
        )
    segments = value.split("/")
    if len(segments) > MAX_PATH_SEGMENTS:
        raise SkillManifestInvalidError("a skill package path is too deeply nested")
    for segment in segments:
        if not segment or segment in {".", ".."}:
            raise SkillManifestInvalidError("a skill package path contains an unsafe segment")
        if len(segment) > MAX_PATH_SEGMENT_LENGTH:
            raise SkillManifestInvalidError("a skill package path segment exceeds the length bound")
        if segment.endswith(".") or segment.endswith(" "):
            raise SkillManifestInvalidError("a skill package path segment has an unsafe ending")
        if _DEVICE_NAME_PATTERN.fullmatch(segment):
            raise SkillManifestInvalidError("a skill package path uses a reserved device name")
    return value


def require_safe_media_type(value: object) -> str:
    """Return a media type acceptable for an immutable static resource."""
    if not isinstance(value, str) or not _MEDIA_TYPE_PATTERN.fullmatch(value):
        raise SkillManifestInvalidError("a skill resource media_type is malformed")
    if value.startswith(_ALLOWED_MEDIA_TYPE_PREFIXES) or value in _ALLOWED_MEDIA_TYPES:
        return value
    raise SkillManifestInvalidError("a skill resource media_type is not a permitted static type")


def is_executable_suffix(path: str) -> bool:
    """Return whether any path segment's final component has an executable suffix."""
    lowered = path.lower()
    _, separator, name = lowered.rpartition("/")
    del separator
    dot = name.rfind(".")
    if dot <= 0:
        return False
    return name[dot:] in EXECUTABLE_SUFFIXES


def looks_like_executable_payload(data: bytes) -> bool:
    """Detect native binaries, Java classes and shebang scripts by content."""
    if data.startswith(b"\x7fELF"):
        return True
    if data.startswith(b"\xca\xfe\xba\xbe"):
        return True
    if data[:4] in {
        b"\xfe\xed\xfa\xce",
        b"\xce\xfa\xed\xfe",
        b"\xfe\xed\xfa\xcf",
        b"\xcf\xfa\xed\xfe",
    }:
        return True
    if data.startswith(b"#!"):
        return True
    if data.startswith(b"MZ") and len(data) >= 64:
        offset = int.from_bytes(data[0x3C:0x40], "little")
        if offset + 4 <= len(data) and data[offset : offset + 4] == b"PE\x00\x00":
            return True
    return False


# ---------------------------------------------------------------------------
# Document decoding and field validation.
# ---------------------------------------------------------------------------


def _require_manifest_byte_bound(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SkillManifestInvalidError("max_bytes must be a positive integer")
    if not 0 < value <= MAX_MANIFEST_BYTES_CEILING:
        raise SkillManifestInvalidError("max_bytes exceeds the supported ceiling")
    return value


def _decode_document(raw: object, max_bytes: int) -> dict[str, JsonValue]:
    """Decode bounded JSON into a string-keyed object."""
    if isinstance(raw, (bytes, str)):
        try:
            loaded = canonical_json_loads(raw, max_bytes=max_bytes)
        except CanonicalJSONError:
            raise SkillManifestInvalidError(
                "the skill manifest is not valid bounded JSON"
            ) from None
        if not isinstance(loaded, Mapping):
            raise SkillManifestInvalidError("the skill manifest must be a JSON object")
        return _string_keyed(cast("Mapping[object, object]", loaded))
    if not isinstance(raw, Mapping):
        raise SkillManifestInvalidError("the skill manifest must be a mapping, str or bytes")
    mapping = _string_keyed(cast("Mapping[object, object]", raw))
    declared = mapping.get("schema_version")
    validation_version = declared if isinstance(declared, str) else SCHEMA_VERSION
    try:
        canonical_json_dumps(mapping, schema_version=validation_version, max_bytes=max_bytes)
    except CanonicalJSONError:
        raise SkillManifestInvalidError(
            "the skill manifest is not bounded canonical JSON"
        ) from None
    return mapping


def _string_keyed(document: Mapping[object, object]) -> dict[str, JsonValue]:
    """Copy a mapping after requiring string keys, preserving insertion order."""
    fields: dict[str, JsonValue] = {}
    for key, value in document.items():
        if not isinstance(key, str):
            raise SkillManifestInvalidError("the skill manifest keys must be strings")
        fields[key] = cast("JsonValue", value)
    return fields


def _require_schema_version(fields: Mapping[str, JsonValue]) -> str:
    value = fields.get("schema_version")
    if value is None:
        raise SkillManifestInvalidError("the skill manifest schema_version is required")
    if not isinstance(value, str):
        raise SkillManifestInvalidError("the skill manifest schema_version is malformed")
    if value != SCHEMA_VERSION:
        raise SkillManifestUnsupportedError("the skill manifest schema version is not supported")
    return value


def _reject_unknown_fields(fields: Mapping[str, JsonValue]) -> None:
    for key in fields:
        if key in _ALLOWED_MANIFEST_FIELDS:
            continue
        shown = f" '{key}'" if _FIELD_NAME_PATTERN.fullmatch(key) else ""
        raise SkillManifestInvalidError(f"the skill manifest contains an unsupported field{shown}")


def _require_identifier(
    fields: Mapping[str, JsonValue], name: str, pattern: re.Pattern[str]
) -> str:
    value = fields.get(name)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise SkillManifestInvalidError(f"the skill manifest {name} is malformed")
    return value


def _require_text(fields: Mapping[str, JsonValue], name: str) -> str:
    value = fields.get(name)
    if not isinstance(value, str) or not value:
        raise SkillManifestInvalidError(f"the skill manifest {name} must be a non-empty string")
    if len(value) > MAX_PATH_LENGTH * MAX_PATH_SEGMENTS:
        raise SkillManifestInvalidError(f"the skill manifest {name} exceeds the length bound")
    return value


def _require_compatibility(
    fields: Mapping[str, JsonValue],
) -> tuple[str, RuntimeRange]:
    value = fields.get("runtime_compatibility")
    if not isinstance(value, str) or not value:
        raise SkillManifestInvalidError(
            "the skill manifest runtime_compatibility must be a non-empty string"
        )
    clauses: list[tuple[str, tuple[int, int, int, int]]] = []
    normalized: list[str] = []
    for part in value.split(","):
        text = part.strip()
        match = _COMPARATOR_PATTERN.fullmatch(text)
        if match is None:
            raise SkillManifestInvalidError("the skill manifest runtime_compatibility is malformed")
        operator, bound = match.group(1), match.group(2)
        clauses.append((operator, parse_runtime_version(bound)))
        normalized.append(f"{operator}{bound}")
    if not clauses or len(clauses) > MAX_COMPATIBILITY_CLAUSES:
        raise SkillManifestInvalidError(
            "the skill manifest runtime_compatibility has an unsupported clause count"
        )
    return ",".join(normalized), RuntimeRange(text=",".join(normalized), clauses=tuple(clauses))


def _require_provenance(fields: Mapping[str, JsonValue]) -> str:
    value = fields.get("provenance")
    if not isinstance(value, str) or value not in PROVENANCE_VALUES:
        raise SkillManifestInvalidError("the skill manifest provenance is not supported")
    return value


def _parse_resources(
    fields: Mapping[str, JsonValue], instructions: str
) -> tuple[SkillResource, ...]:
    raw = fields.get("resources", [])
    if not isinstance(raw, list):
        raise SkillManifestInvalidError("the skill manifest resources must be a list")
    if len(raw) > MAX_RESOURCES:
        raise SkillManifestInvalidError("the skill manifest declares too many resources")

    resources: list[SkillResource] = []
    seen: set[str] = set()
    seen_folded: set[str] = set()
    for entry in raw:
        if not isinstance(entry, Mapping):
            raise SkillManifestInvalidError("a skill resource must be a mapping")
        resource_map = cast("Mapping[str, JsonValue]", entry)
        resource_fields = set(resource_map)
        if not resource_fields <= {"path", "media_type", "sha256", "size_bytes"}:
            raise SkillManifestInvalidError("a skill resource contains an unsupported field")
        if "path" not in resource_map or "media_type" not in resource_map:
            raise SkillManifestInvalidError("a skill resource is missing a required field")
        if "sha256" not in resource_map:
            raise SkillManifestInvalidError("a skill resource must declare a sha256 digest")

        path = require_safe_skill_path(resource_map["path"])
        media_type = require_safe_media_type(resource_map["media_type"])
        sha256 = _require_sha256(resource_map["sha256"], "a skill resource sha256")
        size_bytes = _require_optional_size(resource_map.get("size_bytes"))

        if is_executable_suffix(path):
            raise SkillManifestInvalidError("a skill resource declares executable content")
        if path == instructions:
            raise SkillManifestInvalidError(
                "the skill instructions cannot also be a declared resource"
            )
        folded = path.casefold()
        if path in seen or folded in seen_folded:
            raise SkillManifestInvalidError("the skill manifest declares a duplicate resource path")
        seen.add(path)
        seen_folded.add(folded)
        resources.append(
            SkillResource(
                path=path,
                media_type=media_type,
                sha256=sha256,
                size_bytes=size_bytes,
            )
        )
    return tuple(resources)


def _parse_tokens(
    fields: Mapping[str, JsonValue],
    name: str,
    maximum: int,
    pattern: re.Pattern[str],
) -> tuple[str, ...]:
    raw = fields.get(name, [])
    if not isinstance(raw, list):
        raise SkillManifestInvalidError(f"the skill manifest {name} must be a list")
    if len(raw) > maximum:
        raise SkillManifestInvalidError(f"the skill manifest {name} declares too many entries")
    values: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not pattern.fullmatch(item):
            raise SkillManifestInvalidError(f"the skill manifest {name} contains an invalid entry")
        if item in seen:
            raise SkillManifestInvalidError(f"the skill manifest {name} contains a duplicate entry")
        seen.add(item)
        values.append(item)
    return tuple(values)


def require_safe_tag(value: object) -> str:
    """Return a normalized discovery tag or raise a manifest error.

    Tags are optional, lowercase, bounded and stable so discovery filters and
    the manifest surface agree on one grammar. A tag is metadata only; it
    grants nothing.
    """
    if not isinstance(value, str) or not _TAG_PATTERN.fullmatch(value):
        raise SkillManifestInvalidError("a skill tag is malformed")
    if len(value) > MAX_TAG_LENGTH:
        raise SkillManifestInvalidError("a skill tag exceeds the length bound")
    return value


def _parse_tags(fields: Mapping[str, JsonValue]) -> tuple[str, ...]:
    raw = fields.get("tags", [])
    if not isinstance(raw, list):
        raise SkillManifestInvalidError("the skill manifest tags must be a list")
    if len(raw) > MAX_TAGS:
        raise SkillManifestInvalidError("the skill manifest declares too many tags")
    tags: list[str] = []
    seen: set[str] = set()
    for item in raw:
        tag = require_safe_tag(item)
        if tag in seen:
            raise SkillManifestInvalidError("the skill manifest declares a duplicate tag")
        seen.add(tag)
        tags.append(tag)
    # Sorted and de-duplicated so equal tag sets digest identically.
    return tuple(sorted(tags))


def _parse_dependencies(
    fields: Mapping[str, JsonValue], skill_id: str
) -> tuple[SkillDependency, ...]:
    raw = fields.get("dependencies", [])
    if not isinstance(raw, list):
        raise SkillManifestInvalidError("the skill manifest dependencies must be a list")
    if len(raw) > MAX_DEPENDENCIES:
        raise SkillManifestInvalidError("the skill manifest declares too many dependencies")

    dependencies: list[SkillDependency] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, Mapping):
            raise SkillManifestInvalidError("a skill dependency must be a mapping")
        dependency_map = cast("Mapping[str, JsonValue]", entry)
        if not set(dependency_map) <= {"skill_id", "version", "sha256"}:
            raise SkillManifestInvalidError("a skill dependency contains an unsupported field")
        if "skill_id" not in dependency_map or "version" not in dependency_map:
            raise SkillManifestInvalidError("a skill dependency is missing a required field")

        identifier = _require_identifier(dependency_map, "skill_id", _SKILL_ID_PATTERN)
        version = _require_identifier(dependency_map, "version", _VERSION_PATTERN)
        sha256 = (
            None
            if "sha256" not in dependency_map
            else _require_sha256(dependency_map["sha256"], "a skill dependency sha256")
        )
        if identifier == skill_id:
            raise SkillManifestInvalidError("a skill must not depend on itself")
        if identifier in seen:
            raise SkillManifestInvalidError("the skill manifest declares a duplicate dependency")
        seen.add(identifier)
        dependencies.append(SkillDependency(skill_id=identifier, version=version, sha256=sha256))
    return tuple(dependencies)


def _require_sha256(value: object, message: str) -> str:
    if not isinstance(value, str) or not _SHA256_PATTERN.fullmatch(value):
        raise SkillManifestInvalidError(f"{message} must be a lowercase hex SHA-256")
    return value


def _require_optional_size(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SkillManifestInvalidError(
            "a skill resource size_bytes must be a non-negative integer"
        )
    if value > 1024 * 1024 * 1024:
        raise SkillManifestInvalidError("a skill resource size_bytes exceeds the supported bound")
    return value


# ---------------------------------------------------------------------------
# Digest document.
# ---------------------------------------------------------------------------


def _manifest_document(manifest: SkillManifest) -> dict[str, JsonValue]:
    document: dict[str, JsonValue] = {
        "skill_id": manifest.skill_id,
        "version": manifest.version,
        "manifest_schema_version": manifest.schema_version,
        "runtime_compatibility": manifest.runtime_compatibility,
        "instructions": manifest.instructions,
        "resources": [
            {
                "path": resource.path,
                "media_type": resource.media_type,
                "sha256": resource.sha256,
                "size_bytes": resource.size_bytes,
            }
            for resource in manifest.resources
        ],
        "requires_tools": list(manifest.requires_tools),
        "requested_scopes": list(manifest.requested_scopes),
        "dependencies": [
            {
                "skill_id": dependency.skill_id,
                "version": dependency.version,
                "sha256": dependency.sha256,
            }
            for dependency in manifest.dependencies
        ],
        "provenance": manifest.provenance,
    }
    # Tags are optional. Omitting the key when absent preserves the exact
    # digest of every already-valid tagless manifest.
    if manifest.tags:
        document["tags"] = list(manifest.tags)
    return document


__all__ = [
    "DEFAULT_MANIFEST_BYTES",
    "EXECUTABLE_SUFFIXES",
    "MANIFEST_DIGEST_SCHEMA",
    "MAX_COMPATIBILITY_CLAUSES",
    "MAX_DEPENDENCIES",
    "MAX_MANIFEST_BYTES_CEILING",
    "MAX_PATH_LENGTH",
    "MAX_RESOURCES",
    "MAX_TAGS",
    "MAX_TAG_LENGTH",
    "PROVENANCE_VALUES",
    "SCHEMA_VERSION",
    "RuntimeRange",
    "SkillDependency",
    "SkillError",
    "SkillManifest",
    "SkillManifestError",
    "SkillManifestInvalidError",
    "SkillManifestUnsupportedError",
    "SkillResource",
    "SkillRuntimeIncompatibleError",
    "is_executable_suffix",
    "looks_like_executable_payload",
    "manifest_digest",
    "parse_runtime_version",
    "parse_skill_manifest",
    "require_manifest_integrity",
    "require_safe_media_type",
    "require_safe_skill_path",
    "require_safe_tag",
]
