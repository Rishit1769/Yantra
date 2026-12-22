"""Typed configuration errors; messages never echo secret values."""

from __future__ import annotations

from yantra.core.errors import ConfigurationError


class ConfigError(ConfigurationError):
    """Base error for configuration schema, precedence and epoch failures."""

    code = "config_error"


class UnknownConfigKeyError(ConfigError):
    """A configuration key is not part of the schema and has no migration."""

    code = "config_unknown_key"

    def __init__(self, path: str) -> None:
        self.path = path
        super().__init__(f"unknown configuration key: {path}")


class ConfigValidationError(ConfigError):
    """A configuration value failed schema or type validation."""

    code = "config_validation_error"

    def __init__(self, path: str, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"invalid configuration at {path}: {reason}")


class UnsupportedConfigVersionError(ConfigError):
    """A configuration declares a newer schema version than this runtime knows."""

    code = "config_unsupported_version"

    def __init__(self, version: int, current: int) -> None:
        self.version = version
        self.current = current
        super().__init__(
            f"configuration schema version {version} is newer than supported version {current}"
        )


class ConfigMigrationRequiredError(ConfigError):
    """An older schema version has no explicit migration registered."""

    code = "config_migration_required"

    def __init__(self, from_version: int, to_version: int) -> None:
        self.from_version = from_version
        self.to_version = to_version
        super().__init__(
            f"configuration schema version {from_version} requires an explicit migration "
            f"to version {to_version}"
        )


class RawSecretRejectedError(ConfigError):
    """A raw secret-looking value was supplied instead of a reference."""

    code = "config_raw_secret_rejected"

    def __init__(self, path: str) -> None:
        self.path = path
        super().__init__(
            f"configuration field {path} looks like a raw secret; supply a secret reference"
        )


class InvalidSecretReferenceError(ConfigError):
    """A credential reference is malformed or uses an unsupported scheme."""

    code = "config_invalid_secret_reference"

    def __init__(self, path: str, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"invalid secret reference at {path}: {reason}")


class ConstraintViolationError(ConfigError):
    """A layer tried to expand or loosen a non-overridable constraint."""

    code = "config_constraint_violation"

    def __init__(self, layer: str, constraint: str) -> None:
        self.layer = layer
        self.constraint = constraint
        super().__init__(f"layer {layer!r} cannot expand non-overridable constraint {constraint!r}")
