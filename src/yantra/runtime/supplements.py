"""Trusted host port for bounded, already-authorized context supplements.

The engine never retrieves memory or skills itself. When the host explicitly
opts in by composing a :class:`HostSupplementPort`, the engine asks that port
once per model turn for the supplemental records it has *already* resolved and
authorized, then hands them to
:func:`yantra.context.assembly.assemble_host_request_context`.

The port receives only the minimal authenticated scope and selected step facts:

* the fixed per-turn purpose and the principal's owner/tenant/instance scope;
* the selected model, the zero-based step index and the tool names authorized
  for this turn;
* the remaining input capacity after the output reserve;
* the actual run session identifier so a host adapter can bind exactly one
  session-scoped source.

It never receives conversation content, credentials, approval material or
tool payloads. The port is a trusting boundary, not a loader: returned records
must be validated :class:`~yantra.context.assembly.HostSupplement` values, so
ownership, provenance, kind, credential rejection and byte bounds are enforced
again before any provider call. A port that raises, exceeds the bounded count or
returns anything else fails the turn closed with a typed context error.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from enum import StrEnum
from itertools import islice
from typing import Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from yantra.context.assembly import MAX_HOST_SUPPLEMENTS, HostSupplement
from yantra.context.errors import ContextContractError

#: Largest model identifier accepted from the selected run configuration.
MAX_REQUEST_MODEL_LENGTH = 512
#: Largest number of authorized tool names disclosed to the port.
MAX_REQUEST_TOOL_NAMES = 128
_TOOL_NAME_PATTERN = r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$"


class SupplementPurpose(StrEnum):
    """Why the host is being asked for supplemental records."""

    AGENT_MODEL_TURN = "agent.model-turn"


class SupplementRequest(BaseModel):
    """Minimal authenticated scope and selected step facts for one model turn.

    Only facts the host already owns are included. No message, tool result,
    credential or approval value crosses this record.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    purpose: SupplementPurpose
    owner_id: UUID
    tenant_id: UUID
    instance_id: UUID
    model: str = Field(min_length=1, max_length=MAX_REQUEST_MODEL_LENGTH)
    step_index: int = Field(ge=0)
    authorized_tool_names: tuple[str, ...] = ()
    remaining_input_tokens: int = Field(ge=0)
    #: Actual run session; optional so existing callers stay valid.
    session_id: UUID | None = None

    @field_validator("authorized_tool_names")
    @classmethod
    def _tool_names_are_bounded(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(values) > MAX_REQUEST_TOOL_NAMES:
            raise ValueError(
                f"at most {MAX_REQUEST_TOOL_NAMES} authorized tool names may be disclosed"
            )
        for name in values:
            if re.fullmatch(_TOOL_NAME_PATTERN, name) is None:
                raise ValueError("authorized tool names must be bounded tool identifiers")
        return values


@runtime_checkable
class HostSupplementPort(Protocol):
    """Host-composed selection of already-authorized supplemental records.

    Implementations run in the host process, read only store state the host has
    already authorized for this principal, and return a bounded sequence of
    :class:`HostSupplement` values. They must never perform retrieval that the
    host has not already gated, and must raise rather than return partial or
    foreign data.
    """

    async def supplements_for_turn(self, request: SupplementRequest) -> Sequence[HostSupplement]:
        """Return bounded supplements for exactly this turn, or raise."""
        ...


def require_supplement_port(value: object) -> HostSupplementPort:
    """Validate a host-composed port before the engine stores it."""
    if not isinstance(value, HostSupplementPort):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError("supplement_port must be a host-composed HostSupplementPort")
    if not callable(getattr(value, "supplements_for_turn", None)):
        raise TypeError("supplement_port must expose an async supplements_for_turn")
    return value


async def select_turn_supplements(
    port: HostSupplementPort,
    request: SupplementRequest,
) -> tuple[HostSupplement, ...]:
    """Run one bounded port lookup and fail closed on any contract violation.

    Failures are typed context errors raised before the provider is contacted.
    Cancellation is not intercepted. Messages never echo returned content.
    """
    try:
        selected = await port.supplements_for_turn(request)
    except Exception:
        raise ContextContractError("host supplement selection failed") from None
    # Runtime defenses for untyped adapters; pyright trusts the declared port.
    if isinstance(selected, (str, bytes)) or not isinstance(  # pyright: ignore[reportUnnecessaryIsInstance]
        selected, Sequence
    ):
        raise ContextContractError("host supplement selection returned an invalid container")
    try:
        within_limit = len(selected) <= MAX_HOST_SUPPLEMENTS
        materialized = tuple(islice(selected, MAX_HOST_SUPPLEMENTS + 1)) if within_limit else ()
    except Exception:
        raise ContextContractError(
            "host supplement selection returned an invalid container"
        ) from None
    if not within_limit or len(materialized) > MAX_HOST_SUPPLEMENTS:
        raise ContextContractError(
            f"at most {MAX_HOST_SUPPLEMENTS} supplemental segments may be assembled"
        )
    for item in materialized:
        if not isinstance(item, HostSupplement):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ContextContractError("host supplement selection returned an invalid record")
        try:
            HostSupplement.model_validate(item)
        except ValidationError:
            raise ContextContractError("supplemental content is not context-compatible") from None
    return materialized


__all__ = [
    "MAX_REQUEST_MODEL_LENGTH",
    "MAX_REQUEST_TOOL_NAMES",
    "HostSupplementPort",
    "SupplementPurpose",
    "SupplementRequest",
    "require_supplement_port",
    "select_turn_supplements",
]
