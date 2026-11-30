"""Deterministic cross-provider reconstruction of committed conversation history.

Implements the continuation contract of the approved specification (dream_build
6.4-6.5) without dispatching anything:

* the immutable history that will actually be forwarded is rebuilt in order and
  keeps every message identifier, text block and validated tool pair;
* source-provider extensions (private reasoning, thinking signatures, vendor
  blocks) and opaque provider options are removed before the destination sees
  them; nothing is synthesized, summarized or replayed;
* only content the built-in translations can represent is accepted (they all
  translate text blocks, tool proposals and tool results; structured data and
  media references are rejected rather than silently dropped);
* when host lineage authority is configured, every contributing source is
  checked with :func:`authorize_lineage_access` and any denial fails closed.

The builder performs no model or tool call, no remote action, no policy decision
and no observation synthesis. Wiring it into gateway dispatch and the actual
provider capability declarations remain later units.
"""

from __future__ import annotations

import re
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from yantra.core.lineage import (
    MAX_SOURCES,
    ConfigEpoch,
    DenialReason,
    DerivedLineage,
    DisclosureSurface,
    Lineage,
    authorize_lineage_access,
)
from yantra.core.messages import Message, MessageRole, ProvenanceSource, TextContent
from yantra.providers.base import ModelRequest

_PROVIDER_ID = re.compile(r"^[a-z][a-z0-9-]{0,63}$")


class ContinuationError(ValueError):
    """Raised when committed history cannot be forwarded to another provider."""


class ContinuationRepresentationError(ContinuationError):
    """The normalized history cannot be represented faithfully by the destination."""


class ContinuationLineageError(ContinuationError):
    """A configured source lineage refused disclosure to the destination."""

    def __init__(self, reasons: tuple[DenialReason, ...]) -> None:
        super().__init__("continuation blocked by lineage disclosure policy")
        self.reasons = reasons


def _require_provider_id(value: str, *, name: str) -> str:
    if _PROVIDER_ID.fullmatch(value) is None:
        raise ContinuationRepresentationError(f"{name} provider id is not a valid identifier")
    return value


class ContinuationAuthority(BaseModel):
    """Trusted host disclosure facts for the history being forwarded.

    ``sources`` maps each contributing source provider id to the immutable
    lineage record that produced its payload. The caller authenticates the
    owner, resolves the live provider policy and supplies an aware ``now``;
    this model only carries those trusted values into the shared verifier.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_id: UUID
    current_provider_policy_version: int = Field(ge=1)
    purpose: str = Field(min_length=1, max_length=64)
    destination: str = Field(min_length=1, max_length=64)
    snapshot: ConfigEpoch
    current: ConfigEpoch
    now: datetime
    sources: dict[str, Lineage | DerivedLineage] = Field(min_length=1, max_length=MAX_SOURCES)

    @field_validator("now")
    @classmethod
    def now_is_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        return value

    @field_validator("sources")
    @classmethod
    def source_ids_are_provider_identifiers(
        cls, values: dict[str, Lineage | DerivedLineage]
    ) -> dict[str, Lineage | DerivedLineage]:
        for source_id in values:
            if _PROVIDER_ID.fullmatch(source_id) is None:
                raise ValueError("source ids must be provider identifiers")
        return values


def _verify_lineage(source_provider_id: str, authority: ContinuationAuthority) -> None:
    """Fail closed unless every configured source permits this exact disclosure."""
    if source_provider_id not in authority.sources:
        raise ContinuationLineageError((DenialReason.UNKNOWN_PROVENANCE,))
    for source_id in sorted(authority.sources):
        decision = authorize_lineage_access(
            authority.sources[source_id],
            owner_id=authority.owner_id,
            current_provider_policy_version=authority.current_provider_policy_version,
            purpose=authority.purpose,
            destination=authority.destination,
            surface=DisclosureSurface.MODEL,
            snapshot=authority.snapshot,
            current=authority.current,
            now=authority.now,
        )
        if not decision.allowed:
            raise ContinuationLineageError(decision.reasons)


def _reconstruct(messages: tuple[Message, ...]) -> tuple[Message, ...]:
    """Rebuild the ordered history, validating tool pairs and dropping private data."""
    unresolved: dict[str, str] = {}
    settled: set[str] = set()
    rebuilt: list[Message] = []
    message_ids: set[UUID] = set()

    for message in messages:
        if message.message_id in message_ids:
            raise ContinuationRepresentationError("duplicate message id in history")
        message_ids.add(message.message_id)
        if unresolved and message.role is not MessageRole.TOOL:
            raise ContinuationRepresentationError(
                "unresolved tool proposals must be followed by their results"
            )
        if message.role is MessageRole.ASSISTANT:
            if not message.content and not message.tool_calls:
                raise ContinuationRepresentationError(
                    "reasoning-only assistant message cannot be forwarded"
                )
            for call in message.tool_calls:
                if call.call_id in unresolved or call.call_id in settled:
                    raise ContinuationRepresentationError("duplicate tool call id in history")
                unresolved[call.call_id] = call.name
        elif message.role is MessageRole.TOOL:
            result = message.tool_result
            if result is None:
                raise ContinuationRepresentationError("tool message has no result")
            if result.call_id not in unresolved:
                raise ContinuationRepresentationError("orphan tool result in history")
            if unresolved[result.call_id] != result.name:
                raise ContinuationRepresentationError(
                    "tool result name does not match its proposal"
                )
            del unresolved[result.call_id]
            settled.add(result.call_id)

        for block in message.content:
            if not isinstance(block, TextContent):
                raise ContinuationRepresentationError(
                    "content block is not representable by provider translations"
                )

        if message.provider_extensions or message.metadata:
            message = message.model_copy(update={"provider_extensions": {}, "metadata": {}})
        rebuilt.append(message)

    if unresolved:
        raise ContinuationRepresentationError("unresolved tool proposal in history")
    return tuple(rebuilt)


def build_cross_provider_history(
    request: ModelRequest,
    *,
    source_provider_id: str,
    destination_provider_id: str,
    authority: ContinuationAuthority | None = None,
) -> ModelRequest:
    """Return a destination-ready request rebuilt from committed history.

    The request id, message ids, roles and content order are preserved. All
    source extensions and opaque provider options are removed because they are
    private to the source provider. Tool and external observations require
    host lineage authority. When supplied, every source record and
    the forwarding source itself must be authorized, otherwise the call raises
    :class:`ContinuationLineageError` with deterministic denial reasons.
    """
    source = _require_provider_id(source_provider_id, name="source")
    destination = _require_provider_id(destination_provider_id, name="destination")
    if source == destination:
        raise ContinuationRepresentationError(
            "cross-provider continuation requires distinct providers"
        )

    messages = _reconstruct(request.messages)
    if authority is not None:
        if authority.destination != destination:
            raise ContinuationLineageError((DenialReason.DESTINATION_NOT_PERMITTED,))
        _verify_lineage(source, authority)
    elif any(
        message.provenance in {ProvenanceSource.EXTERNAL, ProvenanceSource.TOOL}
        or message.role is MessageRole.TOOL
        for message in messages
    ):
        raise ContinuationLineageError((DenialReason.UNKNOWN_PROVENANCE,))

    return request.model_copy(update={"messages": messages, "provider_options": {}, "metadata": {}})


__all__ = [
    "ContinuationAuthority",
    "ContinuationError",
    "ContinuationLineageError",
    "ContinuationRepresentationError",
    "build_cross_provider_history",
]
