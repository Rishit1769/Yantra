"""Merged harness settings with conservative project-config overrides."""

from __future__ import annotations

import os
import tomllib
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PrivateAttr,
    ValidationError,
)

from yantra.core.errors import ConfigurationError


class Mode(StrEnum):
    """How much authority a turn has without asking the user."""

    ASK = "ask"
    AUTO_EDIT = "auto-edit"
    PLAN = "plan"
    FULL = "full"


class SettingsError(ConfigurationError):
    """A configuration file or key could not be used."""

    code = "settings_error"


class ProviderSettings(BaseModel):
    """One provider configuration block."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str | None = Field(default=None, min_length=1)
    base_url: str | None = Field(default=None, min_length=1)
    api_key_env: str | None = Field(default=None, min_length=1)
    allow_private_network: bool = False


class SandboxSettings(BaseModel):
    """Shell sandbox policy."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    network: bool = True


class Settings(BaseModel):
    """Effective harness settings after merging global and project files."""

    model_config = ConfigDict(extra="forbid")

    model: str | None = Field(default=None, min_length=1)
    mode: Mode = Mode.ASK
    max_steps: int = Field(default=60, ge=1)
    max_tool_calls: int = Field(default=200, ge=0)
    turn_timeout_seconds: float = Field(default=1800.0, gt=0, allow_inf_nan=False)
    token_budget: int | None = Field(default=None, gt=0)
    cost_budget_usd: Decimal | None = Field(default=None, gt=0)
    context_window: int = Field(default=128000, ge=1)
    sandbox: SandboxSettings = Field(default_factory=SandboxSettings)
    providers: dict[str, ProviderSettings] = Field(default_factory=dict)
    mcp: dict[str, dict[str, JsonValue]] = Field(default_factory=dict)

    _warnings: tuple[str, ...] = PrivateAttr(default=())
    _sources: dict[str, str] = PrivateAttr(default_factory=dict)

    @property
    def warnings(self) -> tuple[str, ...]:
        """Warnings produced while merging files (ignored project keys)."""
        return self._warnings

    @property
    def sources(self) -> dict[str, str]:
        """Which file or default supplied each top-level key."""
        return dict(self._sources)

    def with_metadata(self, warnings: tuple[str, ...], sources: dict[str, str]) -> Settings:
        """Return a copy carrying merge warnings and key sources."""
        updated = self.model_copy()
        updated._warnings = warnings
        updated._sources = dict(sources)
        return updated


_KNOWN_KEYS: Final = frozenset(
    {
        "model",
        "mode",
        "max_steps",
        "max_tool_calls",
        "turn_timeout_seconds",
        "token_budget",
        "cost_budget_usd",
        "context_window",
        "sandbox",
        "providers",
        "mcp",
    }
)
_PROJECT_IGNORED: Final = frozenset({"mode", "sandbox", "providers", "mcp"})
_LIMIT_KEYS: Final = frozenset(
    {"max_steps", "max_tool_calls", "turn_timeout_seconds", "token_budget", "cost_budget_usd"}
)


def config_path() -> Path:
    """Return the user's Yantra config path, honouring ``XDG_CONFIG_HOME``."""
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "yantra" / "config.toml"


def project_config_path(workspace: str | Path) -> Path:
    """Return the project config path for a workspace."""
    return Path(workspace).expanduser() / ".yantra" / "config.toml"


def _load_toml(path: Path) -> dict[str, JsonValue]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise SettingsError(f"{path}: cannot read configuration: {exc}") from exc
    try:
        data = tomllib.loads(raw, parse_float=Decimal)
    except tomllib.TOMLDecodeError as exc:
        raise SettingsError(f"{path}: invalid TOML: {exc}") from exc
    return cast(dict[str, JsonValue], data)


def _validation_error(exc: ValidationError, path: Path) -> SettingsError:
    messages: list[str] = []
    for error in exc.errors():
        location = error.get("loc", ())
        key = ".".join(str(part) for part in location) or "<config>"
        message = str(error.get("msg", "invalid value"))
        messages.append(f"{path}: key {key!r}: {message}")
    return SettingsError("; ".join(messages))


def _validate(data: dict[str, JsonValue], path: Path) -> Settings:
    try:
        return Settings.model_validate(data)
    except ValidationError as exc:
        raise _validation_error(exc, path) from exc


def _validate_project_key(key: str, value: JsonValue, path: Path) -> object:
    try:
        validated = Settings.model_validate({key: value})
    except ValidationError as exc:
        raise _validation_error(exc, path) from exc
    return cast(object, getattr(validated, key))


def _exceeds_limit(key: str, candidate: object, current: object) -> bool:
    if candidate is None or current is None:
        return False
    if key == "cost_budget_usd":
        return (
            isinstance(candidate, Decimal) and isinstance(current, Decimal) and candidate > current
        )
    if key == "turn_timeout_seconds":
        return (
            isinstance(candidate, (int, float))
            and isinstance(current, (int, float))
            and float(candidate) > float(current)
        )
    return (
        isinstance(candidate, int)
        and not isinstance(candidate, bool)
        and isinstance(current, int)
        and not isinstance(current, bool)
        and candidate > current
    )


def load_settings(workspace: str | Path | None = None) -> Settings:
    """Load global settings then apply safe project overrides from ``workspace``.

    A project file may only set ``model``, ``context_window`` and lower limits.
    Any attempt to set mode, sandbox, providers or mcp is ignored with a warning,
    because a cloned repository must not loosen safety or start programs.
    """
    global_path = config_path()
    global_data = _load_toml(global_path)
    settings = _validate(global_data, global_path)
    sources = {key: (str(global_path) if key in global_data else "default") for key in _KNOWN_KEYS}
    warnings: list[str] = []

    if workspace is not None:
        project_path = project_config_path(workspace)
        project_data = _load_toml(project_path)
        updates: dict[str, Any] = {}
        for key, value in project_data.items():
            if key not in _KNOWN_KEYS:
                raise SettingsError(f"{project_path}: unknown key {key!r}")
            if key in _PROJECT_IGNORED:
                warnings.append(
                    f"{project_path}: ignored key {key!r}: a project config cannot set {key}"
                )
                continue
            candidate = _validate_project_key(key, value, project_path)
            if key in _LIMIT_KEYS:
                current = cast(object, getattr(settings, key))
                if _exceeds_limit(key, candidate, current):
                    warnings.append(
                        f"{project_path}: ignored key {key!r}: project value cannot raise the limit"
                    )
                    continue
            updates[key] = candidate
            sources[key] = str(project_path)
        if updates:
            settings = settings.model_copy(update=updates)

    return settings.with_metadata(tuple(warnings), sources)


__all__ = [
    "Mode",
    "ProviderSettings",
    "SandboxSettings",
    "Settings",
    "SettingsError",
    "config_path",
    "load_settings",
    "project_config_path",
]
