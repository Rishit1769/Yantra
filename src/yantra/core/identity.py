"""Immutable host-supplied principal contracts for ownership and trust."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

# Channel/device, policy reference, and similar host labels are bounded so they
# cannot be used to smuggle unbounded or path-like values across the boundary.
BoundedIdentifier = Annotated[
    str,
    Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"),
]


class TrustLevel(StrEnum):
    """Bounded trust classification assigned by the host, never by a model."""

    UNTRUSTED = "untrusted"
    STANDARD = "standard"
    ELEVATED = "elevated"


class Principal(BaseModel):
    """Authenticated host context for one owner, tenant, and instance.

    The host constructs this from its own authentication result and injects it
    into the runtime boundary. Resource identifiers are opaque and never grant
    access; only the owner and tenant carried here authorize storage use.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_id: UUID
    tenant_id: UUID
    instance_id: UUID
    channel: BoundedIdentifier
    policy_ref: BoundedIdentifier
    trust_level: TrustLevel

    @classmethod
    def local_instance(cls) -> Principal:
        """Build an instance-private principal for an explicitly local store."""
        owner_id = uuid4()
        return cls(
            owner_id=owner_id,
            tenant_id=owner_id,
            instance_id=uuid4(),
            channel="local",
            policy_ref="local:none",
            trust_level=TrustLevel.STANDARD,
        )


__all__ = ["BoundedIdentifier", "Principal", "TrustLevel"]
