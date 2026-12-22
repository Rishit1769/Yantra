"""Secret references and lazy resolution without plaintext fallback.

References use the existing ``env://`` and ``keyring://`` grammar from
``yantra.security.credentials`` and the ``vault://`` reference form from the
configuration specification. Values are never stored in configuration models,
diagnostics or repr output.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import unquote, urlsplit

from pydantic import SecretStr

from yantra.config.errors import InvalidSecretReferenceError, RawSecretRejectedError
from yantra.core.errors import (
    CredentialError,
    CredentialUnavailableError,
)
from yantra.security.credentials import CredentialManager, CredentialReference

# Conservative raw-secret markers. Detection never echoes the matching value.
_RAW_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\bBearer\s+\S+"),
)

_VAULT_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def looks_like_raw_secret(value: str) -> bool:
    """Return True when a string matches a conservative raw-secret marker."""
    return any(pattern.search(value) for pattern in _RAW_SECRET_PATTERNS)


@dataclass(frozen=True, slots=True)
class SecretReference:
    """Parsed secret reference; holds no secret value."""

    scheme: str
    display: str
    credential: CredentialReference | None = None
    service: str | None = None
    path: str | None = None

    @classmethod
    def parse(cls, value: str, *, path: str = "credential_ref") -> SecretReference:
        if looks_like_raw_secret(value):
            raise RawSecretRejectedError(path)
        parsed = urlsplit(value)
        if parsed.scheme == "vault":
            try:
                has_port = parsed.port is not None
            except ValueError as exc:
                raise InvalidSecretReferenceError(
                    path, "vault reference has an invalid port"
                ) from exc
            if parsed.query or parsed.fragment or parsed.username or parsed.password or has_port:
                raise InvalidSecretReferenceError(
                    path,
                    "vault reference cannot include user information or query data",
                )
            service = unquote(parsed.netloc)
            ref_path = unquote(parsed.path.strip("/"))
            segments = ref_path.split("/") if ref_path else []
            if not service or not _VAULT_SEGMENT.fullmatch(service):
                raise InvalidSecretReferenceError(
                    path, "vault reference requires vault://service/path"
                )
            if not segments or any(not _VAULT_SEGMENT.fullmatch(segment) for segment in segments):
                raise InvalidSecretReferenceError(
                    path, "vault reference requires vault://service/path"
                )
            return cls(
                scheme="vault",
                display=f"vault://{service}/{ref_path}",
                service=service,
                path=ref_path,
            )
        try:
            credential = CredentialReference.parse(value)
        except CredentialError as exc:
            reason = exc.message
            if parsed.scheme not in {"env", "keyring"}:
                reason = "reference scheme must be env://, keyring:// or vault://"
            raise InvalidSecretReferenceError(path, reason) from exc
        return cls(
            scheme=credential.scheme,
            display=str(credential),
            credential=credential,
        )

    def __str__(self) -> str:
        return self.display


def validate_secret_reference(value: str, *, path: str = "credential_ref") -> str:
    """Validate a reference and return its canonical string form."""
    return str(SecretReference.parse(value, path=path))


def reject_raw_secrets(value: Any, *, path: str = "") -> None:
    """Reject raw secret-looking strings and validate credential_ref fields."""
    if isinstance(value, str):
        if looks_like_raw_secret(value):
            raise RawSecretRejectedError(path or "value")
        return
    if isinstance(value, Mapping):
        mapping = cast(Mapping[Any, Any], value)
        for key, item in mapping.items():
            key_text = str(key)
            child_path = f"{path}.{key_text}" if path else key_text
            if key_text.lower() == "credential_ref" and isinstance(item, str):
                validate_secret_reference(item, path=child_path)
                continue
            reject_raw_secrets(item, path=child_path)
        return
    if isinstance(value, (list, tuple)):
        sequence = cast(list[Any] | tuple[Any, ...], value)
        for index, item in enumerate(sequence):
            reject_raw_secrets(item, path=f"{path}[{index}]")


class SecretResolver:
    """Lazily resolves secret references at the execution boundary.

    ``env://`` and ``keyring://`` reuse ``CredentialManager``; ``vault://``
    requires an approved external resolver. When protected storage is
    unavailable, resolution fails closed. Explicit ephemeral in-memory entries
    are an opt-in exception and are never persisted or printed.
    """

    def __init__(
        self,
        *,
        environment: Mapping[str, str] | None = None,
        vault_resolver: Callable[[SecretReference], SecretStr] | None = None,
        ephemeral: Mapping[str, str] | None = None,
    ) -> None:
        self._environment = dict(environment) if environment is not None else None
        self._vault_resolver = vault_resolver
        self._ephemeral: dict[str, SecretStr] = {
            validate_secret_reference(reference): SecretStr(secret)
            for reference, secret in (ephemeral or {}).items()
        }
        self._manager: CredentialManager | None = None

    def resolve(self, reference: str | SecretReference) -> SecretStr:
        ref = (
            reference
            if isinstance(reference, SecretReference)
            else SecretReference.parse(reference)
        )
        ephemeral = self._ephemeral.get(ref.display)
        if ephemeral is not None:
            return ephemeral
        if ref.scheme == "vault":
            if self._vault_resolver is None:
                raise CredentialUnavailableError(
                    "vault credential references require an approved external vault resolver"
                )
            secret = self._vault_resolver(ref)
            if not secret.get_secret_value():
                raise CredentialUnavailableError("vault resolver returned an empty secret")
            return secret
        if self._manager is None:
            self._manager = CredentialManager(environment=self._environment)
        assert ref.credential is not None
        return self._manager.resolve(ref.credential)

    def describe(self) -> dict[str, Any]:
        """Safe diagnostic summary; never contains resolved values."""
        return {
            "environment_layer": "explicit" if self._environment is not None else "process",
            "vault_resolver": self._vault_resolver is not None,
            "ephemeral_entries": len(self._ephemeral),
        }

    def __repr__(self) -> str:
        return (
            f"SecretResolver(vault_resolver={self._vault_resolver is not None}, "
            f"ephemeral_entries={len(self._ephemeral)})"
        )


def default_environment() -> Mapping[str, str]:
    """Process environment used by the environment settings layer."""
    return os.environ


__all__ = [
    "SecretReference",
    "SecretResolver",
    "default_environment",
    "looks_like_raw_secret",
    "reject_raw_secrets",
    "validate_secret_reference",
]
