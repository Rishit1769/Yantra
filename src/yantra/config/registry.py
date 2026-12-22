"""Configuration precedence, constraint intersections and atomic epochs."""

from __future__ import annotations

import copy
import json
import os
import platform
import tomllib
from collections.abc import Callable, Mapping
from typing import Any, Literal, cast

from pydantic import ValidationError

from yantra.config.errors import (
    ConfigError,
    ConfigMigrationRequiredError,
    ConfigValidationError,
    ConstraintViolationError,
    UnknownConfigKeyError,
    UnsupportedConfigVersionError,
)
from yantra.config.models import (
    CURRENT_SCHEMA_VERSION,
    LAYER_ORDER,
    NETWORK_POLICY_STRICTNESS,
    Budget,
    ConfigLayer,
    ConfigSnapshot,
    EffectiveRunConfiguration,
    LayerConfig,
    NetworkPolicy,
    PinnedRunConfiguration,
    ResolvedConstraints,
    ResourceLimits,
    RuntimeConfiguration,
)
from yantra.config.secrets import (
    SecretReference,
    SecretResolver,
    reject_raw_secrets,
)
from yantra.core.errors import CredentialError

ConfigMigration = Callable[[dict[str, Any]], Mapping[str, Any]]

ENVIRONMENT_CONFIG_VARIABLE = "YANTRA_CONFIG_JSON"

_CONSTRAINT_SET_FIELDS = ("provider_policy", "os_capabilities", "owner_policy", "grants")
_BUDGET_FIELDS = ("max_tokens", "max_cost_micros", "max_steps")
_RESOURCE_FIELDS = ("max_cpu_percent", "max_memory_mb", "max_processes")

_CONSTRAINT_PROVENANCE_PATHS: tuple[str, ...] = (
    "constraints.draft_only",
    "constraints.provider_policy",
    "constraints.os_capabilities",
    "constraints.owner_policy",
    "constraints.grants",
    *(f"constraints.parent_budget.{field}" for field in _BUDGET_FIELDS),
    *(f"constraints.resource_ceiling.{field}" for field in _RESOURCE_FIELDS),
    "constraints.live_revocation",
)


def detect_host_layer() -> dict[str, Any]:
    """Host detection layer contributing OS capabilities as a constraint."""
    system = platform.system().lower()
    if system not in {"darwin", "windows", "linux"}:
        system = "unknown"
    family = "posix" if os.name == "posix" else "nt"
    return {"constraints": {"os_capabilities": [system, family]}}


def load_environment_layer(environment: Mapping[str, str]) -> dict[str, Any]:
    """Parse ``YANTRA_CONFIG_JSON`` as an environment settings layer."""
    raw = environment.get(ENVIRONMENT_CONFIG_VARIABLE)
    if not raw:
        return {}
    try:
        parsed: Any = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError("environment YANTRA_CONFIG_JSON is not valid JSON") from exc
    if not isinstance(parsed, Mapping):
        raise ConfigError("environment YANTRA_CONFIG_JSON must contain a JSON object")
    return _copy_mapping(cast(Mapping[str, Any], parsed))


def parse_config_document(
    text: str, *, format: Literal["auto", "json", "toml"] = "auto"
) -> dict[str, Any]:
    """Parse JSON or TOML configuration text (no YAML dependency is added)."""
    chosen = format
    if chosen == "auto":
        stripped = text.lstrip()
        chosen = "json" if stripped.startswith("{") else "toml"
    try:
        if chosen == "json":
            parsed: Any = json.loads(text)
        else:
            parsed = tomllib.loads(text)
    except (json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"configuration document is not valid {chosen.upper()}") from exc
    if not isinstance(parsed, Mapping):
        raise ConfigError("configuration document must contain a mapping")
    return _copy_mapping(cast(Mapping[str, Any], parsed))


def _flatten(value: Any, prefix: str, out: dict[str, Any]) -> dict[str, Any]:
    if isinstance(value, Mapping):
        mapping = cast(Mapping[str, Any], value)
        if not mapping:
            out[prefix] = {}
        else:
            for key, item in mapping.items():
                child = f"{prefix}.{key}" if prefix else str(key)
                _flatten(item, child, out)
    else:
        out[prefix] = value
    return out


def _deep_merge(base: dict[str, Any], patch: Mapping[str, Any]) -> None:
    for key, value in patch.items():
        existing = base.get(key)
        if isinstance(value, Mapping) and isinstance(existing, dict):
            _deep_merge(cast(dict[str, Any], existing), cast(Mapping[str, Any], value))
        elif isinstance(value, Mapping):
            base[key] = _copy_mapping(cast(Mapping[str, Any], value))
        else:
            base[key] = value


def _copy_mapping(value: Mapping[str, Any]) -> dict[str, Any]:
    return {str(key): copy.deepcopy(item) for key, item in value.items()}


def _copy_payload(value: Mapping[str, Any]) -> dict[str, Any]:
    return {str(key): copy.deepcopy(item) for key, item in value.items()}


class ConfigRegistry:
    """Resolves layered configuration and publishes immutable epochs."""

    def __init__(
        self,
        *,
        layers: Mapping[ConfigLayer | str, Mapping[str, Any]] | None = None,
        migrations: Mapping[int, ConfigMigration] | None = None,
        environment: Mapping[str, str] | None = None,
        host_detector: Callable[[], Mapping[str, Any]] | None = detect_host_layer,
        secret_resolver: SecretResolver | None = None,
    ) -> None:
        self._migrations: dict[int, ConfigMigration] = dict(migrations or {})
        self._environment = dict(environment) if environment is not None else None
        self._host_detector = host_detector
        self._secret_resolver = secret_resolver or SecretResolver(environment=self._environment)
        self._layers = self._normalize_layers(layers or {})
        self._snapshot = self._build(self._layers, epoch=1, base=None)

    @property
    def snapshot(self) -> ConfigSnapshot:
        return self._snapshot

    @property
    def epoch(self) -> int:
        return self._snapshot.epoch

    def current(self) -> ConfigSnapshot:
        return self._snapshot

    def resolve_secret(self, reference: str) -> Any:
        """Resolve a reference lazily through the configured protected resolver."""
        parsed = SecretReference.parse(reference)
        try:
            return self._secret_resolver.resolve(parsed)
        except CredentialError as exc:
            raise ConfigError(exc.message) from exc

    def diagnostics(self) -> dict[str, Any]:
        """Structured snapshot safe for logs: references only, never secret values."""
        snap = self._snapshot
        return {
            "epoch": snap.epoch,
            "schema_version": snap.schema_version,
            "config": snap.config.model_dump(mode="json"),
            "constraints": snap.constraints.model_dump(mode="json"),
            "provenance": {key: layer.value for key, layer in snap.provenance.items()},
            "secret_resolver": self._secret_resolver.describe(),
        }

    def reload(
        self, layers: Mapping[ConfigLayer | str, Mapping[str, Any]] | None = None
    ) -> ConfigSnapshot:
        """Validate a complete replacement and publish it as a new epoch atomically."""
        candidate_layers = self._normalize_layers(layers) if layers is not None else self._layers
        candidate = self._build(
            candidate_layers,
            epoch=self._snapshot.epoch + 1,
            base=self._snapshot,
        )
        self._layers = candidate_layers
        self._snapshot = candidate
        return candidate

    def pin_run(self, run_id: str) -> PinnedRunConfiguration:
        """Pin resolved preferences for a run to the current epoch."""
        if not run_id.strip():
            raise ConfigError("run_id must be non-empty")
        snap = self._snapshot
        preferences_provenance = {
            key: layer
            for key, layer in snap.provenance.items()
            if not key.startswith("constraints.")
        }
        return PinnedRunConfiguration(
            run_id=run_id,
            epoch=snap.epoch,
            preferences=snap.config,
            preferences_provenance=preferences_provenance,
        )

    def effective_for(self, pinned: PinnedRunConfiguration) -> EffectiveRunConfiguration:
        """Combine pinned preferences with currently tightened safety constraints."""
        snap = self._snapshot
        if pinned.epoch > snap.epoch:
            raise ConfigError("pinned run references an epoch that is not visible in this registry")
        constraints_provenance = {
            key: layer for key, layer in snap.provenance.items() if key.startswith("constraints.")
        }
        return EffectiveRunConfiguration(
            run_id=pinned.run_id,
            pinned_epoch=pinned.epoch,
            current_epoch=snap.epoch,
            preferences=pinned.preferences,
            constraints=snap.constraints,
            preferences_provenance=pinned.preferences_provenance,
            constraints_provenance=constraints_provenance,
        )

    def __repr__(self) -> str:
        return f"ConfigRegistry(epoch={self._snapshot.epoch}, layers={len(self._layers)})"

    def _normalize_layers(
        self, layers: Mapping[ConfigLayer | str, Mapping[str, Any]]
    ) -> dict[ConfigLayer, Mapping[str, Any]]:
        normalized: dict[ConfigLayer, Mapping[str, Any]] = {}
        for raw_layer, payload in layers.items():
            try:
                layer = (
                    raw_layer if isinstance(raw_layer, ConfigLayer) else ConfigLayer(str(raw_layer))
                )
            except ValueError as exc:
                raise ConfigError(f"unknown configuration layer: {raw_layer!s}") from exc
            if layer is ConfigLayer.DEFAULTS:
                raise ConfigError("built-in defaults layer cannot be supplied by callers")
            normalized[layer] = _copy_payload(payload)
        return normalized

    def _read_layer_payload(self, layer: ConfigLayer) -> dict[str, Any]:
        if layer is ConfigLayer.HOST:
            detector = self._host_detector
            if detector is None:
                return {}
            detected = detector()
            return _copy_payload(detected)
        if layer is ConfigLayer.ENVIRONMENT:
            environment = self._environment if self._environment is not None else os.environ
            return load_environment_layer(environment)
        return {}

    def _parse_payload(self, layer: ConfigLayer, payload: Mapping[str, Any]) -> LayerConfig:
        data = _copy_payload(payload)
        version = data.pop("schema_version", CURRENT_SCHEMA_VERSION)
        if isinstance(version, bool) or not isinstance(version, int) or version < 0:
            raise ConfigValidationError(
                "schema_version", "schema_version must be a non-negative integer"
            )
        if version > CURRENT_SCHEMA_VERSION:
            raise UnsupportedConfigVersionError(version, CURRENT_SCHEMA_VERSION)
        while version < CURRENT_SCHEMA_VERSION:
            migration = self._migrations.get(version)
            if migration is None:
                raise ConfigMigrationRequiredError(version, CURRENT_SCHEMA_VERSION)
            migrated = migration(copy.deepcopy(data))
            data = _copy_payload(migrated)
            data.pop("schema_version", None)
            version += 1

        reject_raw_secrets(data)
        try:
            return LayerConfig.model_validate(data)
        except ValidationError as exc:
            errors = exc.errors()
            extra = [error for error in errors if error.get("type") == "extra_forbidden"]
            if extra:
                path = ".".join(str(part) for part in extra[0].get("loc", ())) or "<root>"
                raise UnknownConfigKeyError(path) from exc
            first = errors[0]
            path = ".".join(str(part) for part in first.get("loc", ())) or "<root>"
            reason = str(first.get("msg", "invalid value"))
            raise ConfigValidationError(path, reason) from exc

    def _build(
        self,
        layers: Mapping[ConfigLayer, Mapping[str, Any]],
        *,
        epoch: int,
        base: ConfigSnapshot | None,
    ) -> ConfigSnapshot:
        config_dict: dict[str, Any] = RuntimeConfiguration().model_dump(mode="python")
        provenance: dict[str, ConfigLayer] = {
            path: ConfigLayer.DEFAULTS for path in _flatten(config_dict, "", {})
        }

        if base is None:
            constraints = ResolvedConstraints()
            constraints_provenance: dict[str, ConfigLayer] = {
                path: ConfigLayer.DEFAULTS for path in _CONSTRAINT_PROVENANCE_PATHS
            }
        else:
            constraints = base.constraints
            constraints_provenance = {
                path: base.provenance.get(path, ConfigLayer.DEFAULTS)
                for path in _CONSTRAINT_PROVENANCE_PATHS
            }
        provenance.update(constraints_provenance)

        for layer in LAYER_ORDER:
            if layer is ConfigLayer.DEFAULTS:
                continue
            raw = layers.get(layer)
            payload: dict[str, Any]
            if raw is not None:
                payload = _copy_payload(raw)
            else:
                payload = self._read_layer_payload(layer)
            if not payload:
                continue
            parsed = self._parse_payload(layer, payload)

            preferences = parsed.model_dump(exclude_unset=True, exclude_none=True, mode="python")
            preferences.pop("constraints", None)
            if preferences:
                self._check_authority_tightening(layer, preferences, config_dict)
                _deep_merge(config_dict, preferences)
                current_leaves = _flatten(config_dict, "", {})
                for key in list(provenance):
                    if not key.startswith("constraints.") and key not in current_leaves:
                        del provenance[key]
                for key in _flatten(preferences, "", {}):
                    provenance[key] = layer

            if parsed.constraints is not None:
                patch_data = parsed.constraints.model_dump(exclude_unset=True, mode="python")
                constraints, constraints_provenance = self._apply_constraints(
                    layer,
                    patch_data,
                    constraints,
                    constraints_provenance,
                )
                provenance.update(constraints_provenance)

        try:
            config = RuntimeConfiguration.model_validate(config_dict)
        except ValidationError as exc:
            first = exc.errors()[0]
            path = ".".join(str(part) for part in first.get("loc", ())) or "<root>"
            raise ConfigValidationError(path, str(first.get("msg", "invalid value"))) from exc

        config, constraints = self._enforce_post_merge(config, constraints, provenance)
        return ConfigSnapshot(
            epoch=epoch,
            schema_version=CURRENT_SCHEMA_VERSION,
            config=config,
            constraints=constraints,
            provenance=provenance,
        )

    def _check_authority_tightening(
        self,
        layer: ConfigLayer,
        preferences: Mapping[str, Any],
        config_dict: Mapping[str, Any],
    ) -> None:
        runtime_patch = preferences.get("runtime")
        if not isinstance(runtime_patch, Mapping):
            return
        patch = cast(Mapping[str, Any], runtime_patch)
        runtime_current = cast(Mapping[str, Any], config_dict["runtime"])
        if "network_policy" in patch:
            proposed = NetworkPolicy(patch["network_policy"])
            current = NetworkPolicy(runtime_current["network_policy"])
            if NETWORK_POLICY_STRICTNESS[proposed] > NETWORK_POLICY_STRICTNESS[current]:
                raise ConstraintViolationError(layer.value, "runtime.network_policy")
        if "max_delegation_depth" in patch:
            proposed_depth = cast(int, patch["max_delegation_depth"])
            current_depth = cast(int, runtime_current["max_delegation_depth"])
            if proposed_depth > current_depth:
                raise ConstraintViolationError(layer.value, "runtime.max_delegation_depth")

    def _apply_constraints(
        self,
        layer: ConfigLayer,
        patch: Mapping[str, Any],
        current: ResolvedConstraints,
        provenance: dict[str, ConfigLayer],
    ) -> tuple[ResolvedConstraints, dict[str, ConfigLayer]]:
        updates: dict[str, Any] = {}
        new_provenance = dict(provenance)
        for key, value in patch.items():
            if key == "draft_only":
                new_value = self._apply_draft_only(layer, value, current.draft_only)
                if new_value != current.draft_only:
                    updates["draft_only"] = new_value
                    new_provenance["constraints.draft_only"] = layer
            elif key in _CONSTRAINT_SET_FIELDS:
                merged_value, changed = self._apply_policy_set(
                    layer, key, value, getattr(current, key)
                )
                if changed:
                    updates[key] = merged_value
                    new_provenance[f"constraints.{key}"] = layer
            elif key == "live_revocation":
                proposed = frozenset(value or ())
                merged_revocation = current.live_revocation | proposed
                if merged_revocation != current.live_revocation:
                    updates["live_revocation"] = merged_revocation
                    new_provenance["constraints.live_revocation"] = layer
            elif key == "parent_budget":
                merged_budget, changed_fields = self._apply_budget(
                    layer, value, current.parent_budget
                )
                if changed_fields:
                    updates["parent_budget"] = merged_budget
                    for field_name in changed_fields:
                        new_provenance[f"constraints.parent_budget.{field_name}"] = layer
            elif key == "resource_ceiling":
                merged_ceiling, changed_fields = self._apply_resource_ceiling(
                    layer, value, current.resource_ceiling
                )
                if changed_fields:
                    updates["resource_ceiling"] = merged_ceiling
                    for field_name in changed_fields:
                        new_provenance[f"constraints.resource_ceiling.{field_name}"] = layer
            else:
                raise ConfigError(f"unsupported constraint field {key!r}")
        if updates:
            current = current.model_copy(update=updates)
        return current, new_provenance

    def _apply_draft_only(self, layer: ConfigLayer, value: Any, current: bool) -> bool:
        if not isinstance(value, bool):
            raise ConfigValidationError("constraints.draft_only", "must be a boolean")
        if value is False and current is True:
            raise ConstraintViolationError(layer.value, "draft_only")
        return value

    def _apply_policy_set(
        self,
        layer: ConfigLayer,
        field_name: str,
        value: Any,
        current: frozenset[str] | None,
    ) -> tuple[frozenset[str] | None, bool]:
        if value is None:
            if current is not None:
                raise ConstraintViolationError(layer.value, field_name)
            return None, False
        proposed = frozenset(value)
        if current is not None and not proposed <= current:
            raise ConstraintViolationError(layer.value, field_name)
        if proposed != current:
            return proposed, True
        return current, False

    def _apply_budget(
        self, layer: ConfigLayer, value: Any, current: Budget
    ) -> tuple[Budget, list[str]]:
        if value is None:
            if any(getattr(current, field) is not None for field in _BUDGET_FIELDS):
                raise ConstraintViolationError(layer.value, "parent_budget")
            return current, []
        patch = cast(Mapping[str, Any], value)
        budget_data = current.model_dump(mode="python")
        changed: list[str] = []
        for field_name in _BUDGET_FIELDS:
            if field_name not in patch:
                continue
            merged, did_change = self._tighten_limit(
                layer,
                f"parent_budget.{field_name}",
                patch[field_name],
                getattr(current, field_name),
            )
            if did_change:
                budget_data[field_name] = merged
                changed.append(field_name)
        if not changed:
            return current, []
        return Budget.model_validate(budget_data), changed

    def _apply_resource_ceiling(
        self, layer: ConfigLayer, value: Any, current: ResourceLimits
    ) -> tuple[ResourceLimits, list[str]]:
        if value is None:
            if any(getattr(current, field) is not None for field in _RESOURCE_FIELDS):
                raise ConstraintViolationError(layer.value, "resource_ceiling")
            return current, []
        patch = cast(Mapping[str, Any], value)
        ceiling_data = current.model_dump(mode="python")
        changed: list[str] = []
        for field_name in _RESOURCE_FIELDS:
            if field_name not in patch:
                continue
            merged, did_change = self._tighten_limit(
                layer,
                f"resource_ceiling.{field_name}",
                patch[field_name],
                getattr(current, field_name),
            )
            if did_change:
                ceiling_data[field_name] = merged
                changed.append(field_name)
        if not changed:
            return current, []
        return ResourceLimits.model_validate(ceiling_data), changed

    def _tighten_limit(
        self,
        layer: ConfigLayer,
        constraint_name: str,
        proposed: Any,
        existing: int | None,
    ) -> tuple[int | None, bool]:
        if proposed is None:
            if existing is not None:
                raise ConstraintViolationError(layer.value, constraint_name)
            return None, False
        if isinstance(proposed, bool) or not isinstance(proposed, int):
            raise ConfigValidationError(
                f"constraints.{constraint_name}", "limit must be an integer"
            )
        if existing is not None and proposed > existing:
            raise ConstraintViolationError(layer.value, constraint_name)
        if existing is None or proposed < existing:
            return proposed, True
        return existing, False

    def _enforce_post_merge(
        self,
        config: RuntimeConfiguration,
        constraints: ResolvedConstraints,
        provenance: Mapping[str, ConfigLayer],
    ) -> tuple[RuntimeConfiguration, ResolvedConstraints]:
        provider_layer = provenance.get("providers", ConfigLayer.DEFAULTS)
        if constraints.provider_policy is not None:
            for provider in config.providers:
                if provider.id not in constraints.provider_policy:
                    raise ConstraintViolationError(provider_layer.value, "provider_policy")
        for provider in config.providers:
            if provider.id in constraints.live_revocation:
                raise ConstraintViolationError(provider_layer.value, "live_revocation")

        ceiling = constraints.resource_ceiling
        if isinstance(config.runtime.resource_limits, ResourceLimits):
            for field_name in _RESOURCE_FIELDS:
                value = getattr(config.runtime.resource_limits, field_name)
                ceiling_value = getattr(ceiling, field_name)
                if value is not None and ceiling_value is not None and value > ceiling_value:
                    limits_layer = provenance.get(
                        f"runtime.resource_limits.{field_name}",
                        provenance.get("runtime.resource_limits", ConfigLayer.DEFAULTS),
                    )
                    raise ConstraintViolationError(
                        limits_layer.value, f"resource_ceiling.{field_name}"
                    )
        if isinstance(config.runtime.max_parallel_tasks, int) and ceiling.max_processes:
            if config.runtime.max_parallel_tasks > ceiling.max_processes:
                parallel_layer = provenance.get("runtime.max_parallel_tasks", ConfigLayer.DEFAULTS)
                raise ConstraintViolationError(
                    parallel_layer.value, "resource_ceiling.max_processes"
                )

        if constraints.grants is not None:
            remaining_grants = constraints.grants - constraints.live_revocation
            if remaining_grants != constraints.grants:
                constraints = constraints.model_copy(update={"grants": remaining_grants})
        return config, constraints


__all__ = [
    "ConfigMigration",
    "ConfigRegistry",
    "ENVIRONMENT_CONFIG_VARIABLE",
    "detect_host_layer",
    "load_environment_layer",
    "parse_config_document",
]
