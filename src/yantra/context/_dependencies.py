"""Bounded trusted tool-dependency metadata for schema closure admission.

This is an internal helper for the host-owned context assembly boundary. It
validates the bounded metadata mapping and computes transitive dependency
closures over the currently authorized tool names. It never authorizes a tool,
reads a provider, or performs I/O.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import cast

_TOOL_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$")

#: Bounded trusted host metadata: at most this many tools may declare deps.
MAX_TOOL_DEPENDENCY_TOOLS = 128
#: At most this many direct dependencies per tool.
MAX_TOOL_DEPENDENCIES_PER_TOOL = 16
#: Maximum transitive dependency depth accepted for a relevant tool.
MAX_TOOL_DEPENDENCY_DEPTH = 16
#: Maximum distinct transitive dependencies visited for one relevant tool.
MAX_TOOL_DEPENDENCY_NODES = 256


class ToolDependencyGraphError(ValueError):
    """A relevant tool dependency graph is cyclic or exceeds host bounds."""


def validated_tool_dependencies(value: object) -> dict[str, tuple[str, ...]]:
    """Validate and normalize bounded host tool-dependency metadata.

    Structural violations raise ``ValueError``. Cycles and depth/breadth
    bounds over an authorization-relevant graph are checked separately by
    :func:`tool_dependency_closure`, because only authorized tools are relevant
    to a request.
    """
    if not isinstance(value, Mapping):
        raise ValueError("tool dependencies must be a mapping of tool names to required tools")
    raw_mapping = cast("Mapping[object, object]", value)
    if len(raw_mapping) > MAX_TOOL_DEPENDENCY_TOOLS:
        raise ValueError("tool dependency metadata exceeds the host metadata bound")
    normalized: dict[str, tuple[str, ...]] = {}
    for raw_name, raw_dependencies in raw_mapping.items():
        if not isinstance(raw_name, str) or _TOOL_NAME_RE.fullmatch(raw_name) is None:
            raise ValueError("tool dependency keys must be bounded tool identifiers")
        if isinstance(raw_dependencies, (str, bytes)) or not isinstance(
            raw_dependencies, (list, tuple, set, frozenset)
        ):
            raise ValueError("tool dependencies must be a bounded sequence of tool names")
        raw_sequence = cast(
            "list[object] | tuple[object, ...] | set[object] | frozenset[object]",
            raw_dependencies,
        )
        if len(raw_sequence) > MAX_TOOL_DEPENDENCIES_PER_TOOL:
            raise ValueError("tool dependencies exceed the per-tool bound")
        dependencies: list[str] = []
        for raw_dependency in raw_sequence:
            if not isinstance(raw_dependency, str):
                raise ValueError("tool dependency names must be strings")
            if _TOOL_NAME_RE.fullmatch(raw_dependency) is None:
                raise ValueError("tool dependency names must be bounded tool identifiers")
            dependencies.append(raw_dependency)
        normalized[raw_name] = tuple(sorted(set(dependencies)))
    return normalized


def tool_dependency_closure(
    root: str,
    dependencies: Mapping[str, tuple[str, ...]],
    available: frozenset[str],
) -> tuple[tuple[str, ...], bool]:
    """Return ``(present transitive dependencies, has_missing)`` for ``root``.

    Only currently authorized ``available`` names are traversed. A dependency
    outside that set is reported as missing without being traversed or named.
    Cycles, excessive depth and excessive closure size in the relevant graph
    raise :class:`ToolDependencyGraphError`.
    """
    present: set[str] = set()
    missing = False

    def visit(node: str, path: frozenset[str], depth: int) -> None:
        nonlocal missing
        if depth > MAX_TOOL_DEPENDENCY_DEPTH:
            raise ToolDependencyGraphError("tool dependency depth exceeds the host bound")
        for dependency in dependencies.get(node, ()):
            if dependency in path:
                raise ToolDependencyGraphError("tool dependency metadata contains a cycle")
            if dependency not in available:
                missing = True
                continue
            if dependency in present:
                continue
            present.add(dependency)
            if len(present) > MAX_TOOL_DEPENDENCY_NODES:
                raise ToolDependencyGraphError("tool dependency closure exceeds the host bound")
            visit(dependency, path | {dependency}, depth + 1)

    visit(root, frozenset({root}), 0)
    return tuple(sorted(present)), missing
