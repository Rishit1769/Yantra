"""In-process deterministic tool registry."""

from collections.abc import Iterable

from pydantic import ValidationError as PydanticValidationError

from yantra.core.errors import (
    DuplicateToolError,
    InvalidToolDefinitionError,
    ToolNotFoundError,
)
from yantra.core.tools_schema import ProviderToolSchema
from yantra.tools._worker import WORKER_HANDLER_IDS
from yantra.tools.base import ToolDefinition
from yantra.tools.execution import ToolExecutionBoundaryMode


class ToolRegistry:
    """A local registry; callers still must authorize each invocation separately."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, tool: ToolDefinition) -> None:
        """Validate and register one tool, rejecting duplicate names."""
        if tool.name in self._tools:
            raise DuplicateToolError(f"tool {tool.name!r} is already registered")
        if (
            tool.execution_boundary == ToolExecutionBoundaryMode.SUBPROCESS
            and tool.worker_handler_id not in WORKER_HANDLER_IDS
        ):
            raise InvalidToolDefinitionError(
                "tool references an unregistered trusted worker handler"
            )
        try:
            tool.input_model.model_json_schema()
            if tool.output_model is not None:
                tool.output_model.model_json_schema()
            tool.provider_schema()
        except (PydanticValidationError, TypeError, ValueError) as exc:
            raise InvalidToolDefinitionError(f"tool {tool.name!r} has an invalid schema") from exc
        self._tools[tool.name] = tool

    def get(self, name: str, *, version: int | None = None) -> ToolDefinition:
        """Return a registered tool by exact name and, when given, exact version.

        The unversioned lookup remains the established entry point. One
        definition is registered per name, so a requested version that differs
        from the registered immutable version is an unknown tool version.
        """
        try:
            tool = self._tools[name]
        except KeyError as exc:
            raise ToolNotFoundError(f"tool {name!r} is not registered") from exc
        if version is not None and tool.version != version:
            raise ToolNotFoundError(f"tool {name!r} version {version} is not registered")
        return tool

    def list(self) -> tuple[ToolDefinition, ...]:
        """List definitions in stable name-sorted order."""
        return tuple(self._tools[name] for name in sorted(self._tools))

    def unregister(self, name: str) -> ToolDefinition:
        """Remove and return a registered tool by exact name."""
        try:
            return self._tools.pop(name)
        except KeyError as exc:
            raise ToolNotFoundError(f"tool {name!r} is not registered") from exc

    def export_provider_schemas(
        self, names: Iterable[str] | None = None
    ) -> tuple[ProviderToolSchema, ...]:
        """Export only capability and parameters, optionally for a selected subset.

        Omitting ``names`` keeps the established all-tools behavior. Metadata
        such as version, scopes, risk, handlers, timeouts, and byte bounds is
        never exported, and an unregistered selection fails closed.
        """
        if names is None:
            return tuple(tool.provider_schema() for tool in self.list())
        if isinstance(names, str):
            raise TypeError("names must be an iterable of tool names, not a string")
        selected = sorted(set(names))
        missing = [name for name in selected if name not in self._tools]
        if missing:
            raise ToolNotFoundError(f"tool {missing[0]!r} is not registered")
        return tuple(self._tools[name].provider_schema() for name in selected)
