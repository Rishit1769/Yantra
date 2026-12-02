"""Typed tool metadata; registration does not authorize or execute a tool."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator
from pydantic import ValidationError as PydanticValidationError

from yantra.core.errors import ToolValidationError
from yantra.core.serialization import (
    MAX_CANONICAL_BYTES,
    CanonicalJSONError,
    CanonicalJSONLimitError,
    canonical_json_dumps,
)
from yantra.core.tools_schema import ProviderToolSchema
from yantra.tools.execution import ToolExecutionBoundaryMode
from yantra.tools.policy import PermissionScope, ToolRiskLevel

MAX_TOOL_INPUT_BYTES = 64 * 1024
MAX_TOOL_OUTPUT_BYTES = 64 * 1024
TOOL_INPUT_SCHEMA_VERSION = "tool.input/1"
TOOL_OUTPUT_SCHEMA_VERSION = "tool.output/1"


class ToolBoundExceededError(ToolValidationError):
    """A tool payload exceeded its declared canonical-JSON byte ceiling."""

    code = "tool_bounds_exceeded"


class ExecutionMode(StrEnum):
    SYNC = "sync"
    ASYNC = "async"


class SideEffect(StrEnum):
    READ_ONLY = "read_only"
    REVERSIBLE = "reversible"
    IRREVERSIBLE = "irreversible"
    UNKNOWN = "unknown"


class ToolDefinition(BaseModel):
    """Registered callable metadata with explicit schemas and required scopes."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        arbitrary_types_allowed=True,
        str_strip_whitespace=True,
    )

    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$")
    version: int = Field(default=1, strict=True, ge=1, le=2_147_483_647)
    description: str = Field(default="", max_length=2000)
    input_model: type[BaseModel]
    output_model: type[BaseModel] | None = None
    executor: Callable[..., Any] | None = None
    execution_mode: ExecutionMode = ExecutionMode.SYNC
    execution_boundary: ToolExecutionBoundaryMode = ToolExecutionBoundaryMode.IN_PROCESS
    worker_handler_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_.-]{0,127}$")
    permission_scopes: frozenset[PermissionScope] = frozenset()
    owner_id: UUID | None = None
    risk_level: ToolRiskLevel = ToolRiskLevel.LOW
    side_effect: SideEffect = SideEffect.UNKNOWN
    timeout_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    max_input_bytes: int = Field(
        default=MAX_TOOL_INPUT_BYTES, strict=True, ge=1, le=MAX_CANONICAL_BYTES
    )
    max_output_bytes: int = Field(
        default=MAX_TOOL_OUTPUT_BYTES, strict=True, ge=1, le=MAX_CANONICAL_BYTES
    )

    @field_validator("executor")
    @classmethod
    def executor_is_callable(cls, value: Callable[..., Any] | None) -> Callable[..., Any] | None:
        if value is not None and not callable(value):
            raise ValueError("executor must be callable")
        return value

    @model_validator(mode="after")
    def schemas_and_execution_mode_are_consistent(self) -> ToolDefinition:
        if self.execution_boundary == ToolExecutionBoundaryMode.IN_PROCESS:
            if self.executor is None or self.worker_handler_id is not None:
                raise ValueError("in-process tools require an executor and no worker handler ID")
            call_method = type(self.executor).__call__
            is_async = inspect.iscoroutinefunction(self.executor) or inspect.iscoroutinefunction(
                call_method
            )
            if (self.execution_mode == ExecutionMode.ASYNC) != is_async:
                raise ValueError(
                    "execution_mode must match the executor's sync/async callable type"
                )
        elif self.executor is not None or self.worker_handler_id is None:
            raise ValueError("subprocess tools require a worker handler ID and no local executor")
        self.input_model.model_json_schema()
        if self.output_model is not None:
            self.output_model.model_json_schema()
        return self

    def validate_input(self, arguments: dict[str, JsonValue]) -> BaseModel:
        """Validate untrusted input while avoiding echoing rejected values."""
        self.check_input_bounds(arguments)
        try:
            return self.input_model.model_validate(arguments)
        except PydanticValidationError as exc:
            raise ToolValidationError(
                f"arguments for tool {self.name!r} failed schema validation"
            ) from exc

    def validate_output(self, value: Any) -> BaseModel | Any:
        """Validate output where an output model is declared."""
        if self.output_model is None:
            return value
        try:
            return self.output_model.model_validate(value)
        except PydanticValidationError as exc:
            raise ToolValidationError(
                f"output from tool {self.name!r} failed schema validation"
            ) from exc

    def check_input_bounds(self, arguments: JsonValue) -> None:
        """Check the canonical argument envelope against the declared limit."""
        self._check_bounds(
            arguments,
            schema_version=TOOL_INPUT_SCHEMA_VERSION,
            max_bytes=self.max_input_bytes,
            subject="arguments",
        )

    def check_output_bounds(self, value: JsonValue) -> None:
        """Reject a JSON result above the output ceiling before it is reported."""
        self._check_bounds(
            value,
            schema_version=TOOL_OUTPUT_SCHEMA_VERSION,
            max_bytes=self.max_output_bytes,
            subject="output",
        )

    def _check_bounds(
        self,
        payload: JsonValue,
        *,
        schema_version: str,
        max_bytes: int,
        subject: str,
    ) -> None:
        try:
            canonical_json_dumps(
                {"payload": payload},
                schema_version=schema_version,
                max_bytes=max_bytes,
            )
        except CanonicalJSONLimitError as exc:
            raise ToolBoundExceededError(
                f"{subject} for tool {self.name!r} exceed the declared canonical-JSON bounds"
            ) from exc
        except CanonicalJSONError as exc:
            raise ToolValidationError(
                f"{subject} for tool {self.name!r} are not canonical JSON"
            ) from exc

    def provider_schema(self) -> ProviderToolSchema:
        """Export permitted capability and parameters only.

        Version, scopes, risk, handler, timeout, and byte bounds stay local so
        a model neither sees nor influences authorization metadata.
        """
        schema = self.input_model.model_json_schema()
        return ProviderToolSchema(name=self.name, description=self.description, parameters=schema)
