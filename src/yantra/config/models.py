"""Typed, frozen configuration schema, constraints and snapshot models."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from yantra.config.errors import ConfigError
from yantra.config.secrets import validate_secret_reference

CURRENT_SCHEMA_VERSION = 1

MAX_PARALLEL_TASKS_LIMIT = 1024
MAX_DELEGATION_DEPTH_LIMIT = 16
_PROVIDER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_ACCOUNT_ID = re.compile(r"^[^\s]{1,256}$")


class ConfigLayer(StrEnum):
    """Precedence layers from lowest to highest authority."""

    DEFAULTS = "defaults"
    HOST = "host"
    ENVIRONMENT = "environment"
    OWNER = "owner"
    AGENT = "agent"
    WORKFLOW = "workflow"
    TASK = "task"
    OVERRIDE = "override"


LAYER_ORDER: tuple[ConfigLayer, ...] = (
    ConfigLayer.DEFAULTS,
    ConfigLayer.HOST,
    ConfigLayer.ENVIRONMENT,
    ConfigLayer.OWNER,
    ConfigLayer.AGENT,
    ConfigLayer.WORKFLOW,
    ConfigLayer.TASK,
    ConfigLayer.OVERRIDE,
)


class StorageKind(StrEnum):
    SQLITE = "sqlite"
    MEMORY = "memory"
    POSTGRES_SERVICE = "postgres_service"


class NetworkPolicy(StrEnum):
    """Ordered from strictest to loosest; intersections keep the stricter value."""

    DEFAULT_DENY = "default_deny"
    RESTRICTED_ALLOWLIST = "restricted_allowlist"
    UNRESTRICTED = "unrestricted"


NETWORK_POLICY_STRICTNESS: dict[NetworkPolicy, int] = {
    NetworkPolicy.DEFAULT_DENY: 0,
    NetworkPolicy.RESTRICTED_ALLOWLIST: 1,
    NetworkPolicy.UNRESTRICTED: 2,
}


def _check_non_negative_int(value: Any, field_name: str, maximum: int | None = None) -> Any:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer")
    if value < 0:
        raise ValueError(f"{field_name} must be non-negative")
    if maximum is not None and value > maximum:
        raise ValueError(f"{field_name} must be at most {maximum}")
    return value


def _check_parallel_tasks(value: Any) -> Any:
    if value is None:
        return None
    if value == "auto":
        return value
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("max_parallel_tasks must be 'auto' or an integer")
    if not 1 <= value <= MAX_PARALLEL_TASKS_LIMIT:
        raise ValueError(f"max_parallel_tasks must be between 1 and {MAX_PARALLEL_TASKS_LIMIT}")
    return value


def _nonempty_string_set(value: frozenset[str] | None, field_name: str) -> frozenset[str] | None:
    if value is None:
        return None
    for item in value:
        if not item.strip() or len(item) > 256:
            raise ValueError(f"{field_name} entries must be non-empty bounded strings")
    return value


class ResourceLimits(BaseModel):
    """Explicit resource ceilings; ``None`` means unconstrained for that dimension."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_cpu_percent: int | None = Field(default=None, ge=1, le=100)
    max_memory_mb: int | None = Field(default=None, ge=1, le=1_048_576)
    max_processes: int | None = Field(default=None, ge=1, le=65_536)

    @field_validator("max_cpu_percent", "max_memory_mb", "max_processes", mode="before")
    @classmethod
    def limits_are_strict_integers(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("resource limits must be integers")
        return value


def _check_resource_limits(value: Any) -> Any:
    if value is None or value == "auto":
        return value
    if isinstance(value, ResourceLimits):
        return value
    if isinstance(value, dict):
        return ResourceLimits.model_validate(value)
    raise ValueError("resource_limits must be 'auto' or a resource limit mapping")


class RuntimeConfig(BaseModel):
    """Resolved runtime preferences for the spec 26.4 example."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    storage: StorageKind = StorageKind.SQLITE
    max_parallel_tasks: Literal["auto"] | int = "auto"
    resource_limits: Literal["auto"] | ResourceLimits = "auto"
    max_delegation_depth: int = Field(default=2, ge=0, le=MAX_DELEGATION_DEPTH_LIMIT)
    network_policy: NetworkPolicy = NetworkPolicy.DEFAULT_DENY

    @field_validator("max_parallel_tasks", mode="before")
    @classmethod
    def parallel_tasks_are_bounded(cls, value: Any) -> Any:
        return _check_parallel_tasks(value)

    @field_validator("resource_limits", mode="before")
    @classmethod
    def resource_limits_are_typed(cls, value: Any) -> Any:
        return _check_resource_limits(value)

    @field_validator("max_delegation_depth", mode="before")
    @classmethod
    def delegation_depth_is_bounded(cls, value: Any) -> Any:
        return _check_non_negative_int(value, "max_delegation_depth", MAX_DELEGATION_DEPTH_LIMIT)


class RuntimeLayer(BaseModel):
    """Partial runtime preference patch supplied by one precedence layer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    storage: StorageKind | None = None
    max_parallel_tasks: Literal["auto"] | int | None = None
    resource_limits: Literal["auto"] | ResourceLimits | None = None
    max_delegation_depth: int | None = None
    network_policy: NetworkPolicy | None = None

    @field_validator("max_parallel_tasks", mode="before")
    @classmethod
    def parallel_tasks_are_bounded(cls, value: Any) -> Any:
        return _check_parallel_tasks(value)

    @field_validator("resource_limits", mode="before")
    @classmethod
    def resource_limits_are_typed(cls, value: Any) -> Any:
        return _check_resource_limits(value)

    @field_validator("max_delegation_depth", mode="before")
    @classmethod
    def delegation_depth_is_bounded(cls, value: Any) -> Any:
        return _check_non_negative_int(value, "max_delegation_depth", MAX_DELEGATION_DEPTH_LIMIT)


class ProviderConfig(BaseModel):
    """Provider identifier with a secret reference; never a raw credential."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=64)
    credential_ref: str = Field(min_length=1, max_length=512)

    @field_validator("id")
    @classmethod
    def provider_id_is_safe(cls, value: str) -> str:
        if not _PROVIDER_ID.fullmatch(value):
            raise ValueError("provider id must match [A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
        return value

    @field_validator("credential_ref")
    @classmethod
    def credential_ref_is_reference(cls, value: str) -> str:
        try:
            return validate_secret_reference(value)
        except ConfigError as exc:
            raise ValueError(exc.message) from exc


class ConnectConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["official_native"] = "official_native"
    accounts: tuple[str, ...] = ()

    @field_validator("accounts")
    @classmethod
    def accounts_are_unique_identifiers(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not _ACCOUNT_ID.fullmatch(item) for item in value):
            raise ValueError("connect accounts must be non-empty identifiers without whitespace")
        if len(set(value)) != len(value):
            raise ValueError("connect accounts must be unique")
        return value


class ConnectLayer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["official_native"] | None = None
    accounts: tuple[str, ...] | None = None

    @field_validator("accounts")
    @classmethod
    def accounts_are_unique_identifiers(
        cls, value: tuple[str, ...] | None
    ) -> tuple[str, ...] | None:
        if value is None:
            return None
        return ConnectConfig.accounts_are_unique_identifiers(value)


class RemoteConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    mode: Literal["official_relay", "self_hosted"] = "official_relay"

    @field_validator("enabled", mode="before")
    @classmethod
    def enabled_is_boolean(cls, value: Any) -> Any:
        if not isinstance(value, bool):
            raise ValueError("remote.enabled must be a boolean")
        return value


class RemoteLayer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool | None = None
    mode: Literal["official_relay", "self_hosted"] | None = None

    @field_validator("enabled", mode="before")
    @classmethod
    def enabled_is_boolean(cls, value: Any) -> Any:
        if value is not None and not isinstance(value, bool):
            raise ValueError("remote.enabled must be a boolean")
        return value


class TelemetryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    export_enabled: bool = False

    @field_validator("export_enabled", mode="before")
    @classmethod
    def export_enabled_is_boolean(cls, value: Any) -> Any:
        if not isinstance(value, bool):
            raise ValueError("telemetry.export_enabled must be a boolean")
        return value


class TelemetryLayer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    export_enabled: bool | None = None

    @field_validator("export_enabled", mode="before")
    @classmethod
    def export_enabled_is_boolean(cls, value: Any) -> Any:
        if value is not None and not isinstance(value, bool):
            raise ValueError("telemetry.export_enabled must be a boolean")
        return value


class Budget(BaseModel):
    """Parent budget ceiling; finite values only tighten through intersections."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_tokens: int | None = Field(default=None, ge=0)
    max_cost_micros: int | None = Field(default=None, ge=0)
    max_steps: int | None = Field(default=None, ge=0)

    @field_validator("max_tokens", "max_cost_micros", "max_steps", mode="before")
    @classmethod
    def budget_values_are_strict_integers(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("budget values must be integers")
        return value


class ConstraintPatch(BaseModel):
    """Partial non-overridable constraints supplied by one layer.

    Omitted fields are distinguished from explicit ``None`` via
    ``model_fields_set``; explicit ``None`` attempts to remove a ceiling.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    draft_only: bool | None = None
    provider_policy: frozenset[str] | None = None
    os_capabilities: frozenset[str] | None = None
    owner_policy: frozenset[str] | None = None
    grants: frozenset[str] | None = None
    parent_budget: Budget | None = None
    resource_ceiling: ResourceLimits | None = None
    live_revocation: frozenset[str] | None = None

    @field_validator(
        "provider_policy",
        "os_capabilities",
        "owner_policy",
        "grants",
        "live_revocation",
        mode="after",
    )
    @classmethod
    def sets_are_bounded(cls, value: frozenset[str] | None, info: Any) -> frozenset[str] | None:
        return _nonempty_string_set(value, str(info.field_name))

    @field_validator("draft_only", mode="before")
    @classmethod
    def draft_only_is_boolean(cls, value: Any) -> Any:
        if value is not None and not isinstance(value, bool):
            raise ValueError("constraints.draft_only must be a boolean")
        return value


class ResolvedConstraints(BaseModel):
    """Effective intersection of every non-overridable authority constraint."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    draft_only: bool = True
    provider_policy: frozenset[str] | None = None
    os_capabilities: frozenset[str] | None = None
    owner_policy: frozenset[str] | None = None
    grants: frozenset[str] | None = None
    parent_budget: Budget = Field(default_factory=Budget)
    resource_ceiling: ResourceLimits = Field(default_factory=ResourceLimits)
    live_revocation: frozenset[str] = frozenset()


class LayerConfig(BaseModel):
    """Validated partial configuration payload for one precedence layer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    runtime: RuntimeLayer | None = None
    providers: tuple[ProviderConfig, ...] | None = None
    connect: ConnectLayer | None = None
    remote: RemoteLayer | None = None
    telemetry: TelemetryLayer | None = None
    constraints: ConstraintPatch | None = None

    @field_validator("providers", mode="after")
    @classmethod
    def provider_ids_are_unique(
        cls, value: tuple[ProviderConfig, ...] | None
    ) -> tuple[ProviderConfig, ...] | None:
        if value is None:
            return None
        ids = [provider.id for provider in value]
        if len(set(ids)) != len(ids):
            raise ValueError("provider ids must be unique")
        return value


class RuntimeConfiguration(BaseModel):
    """Full resolved configuration matching the spec 26.4 example."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    providers: tuple[ProviderConfig, ...] = ()
    connect: ConnectConfig = Field(default_factory=ConnectConfig)
    remote: RemoteConfig = Field(default_factory=RemoteConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)

    @field_validator("providers", mode="after")
    @classmethod
    def provider_ids_are_unique(
        cls, value: tuple[ProviderConfig, ...]
    ) -> tuple[ProviderConfig, ...]:
        ids = [provider.id for provider in value]
        if len(set(ids)) != len(ids):
            raise ValueError("provider ids must be unique")
        return value


class ConfigSnapshot(BaseModel):
    """Atomically published configuration epoch."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    epoch: int = Field(ge=1)
    schema_version: int = CURRENT_SCHEMA_VERSION
    config: RuntimeConfiguration
    constraints: ResolvedConstraints
    provenance: dict[str, ConfigLayer]


class PinnedRunConfiguration(BaseModel):
    """Run preferences pinned to the epoch that admitted the run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1, max_length=256)
    epoch: int = Field(ge=1)
    preferences: RuntimeConfiguration
    preferences_provenance: dict[str, ConfigLayer]


class EffectiveRunConfiguration(BaseModel):
    """Pinned preferences combined with currently tightened safety constraints."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1, max_length=256)
    pinned_epoch: int = Field(ge=1)
    current_epoch: int = Field(ge=1)
    preferences: RuntimeConfiguration
    constraints: ResolvedConstraints
    preferences_provenance: dict[str, ConfigLayer]
    constraints_provenance: dict[str, ConfigLayer]
