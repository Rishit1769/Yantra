"""Provider adapter construction and credential readiness for the harness."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from yantra.app.settings import ProviderSettings, Settings
from yantra.core.errors import ConfigurationError
from yantra.providers.registry import ProviderRegistry


@dataclass(frozen=True, slots=True)
class _Builtin:
    provider_id: str
    env_name: str | None
    local: bool = False


_BUILTINS: Final = (
    _Builtin("ollama", None, local=True),
    _Builtin("openai", "OPENAI_API_KEY"),
    _Builtin("anthropic", "ANTHROPIC_API_KEY"),
    _Builtin("gemini", "GEMINI_API_KEY"),
    _Builtin("openrouter", "OPENROUTER_API_KEY"),
    _Builtin("deepseek", "DEEPSEEK_API_KEY"),
    _Builtin("opencode-zen", "OPENCODE_ZEN_API_KEY"),
    _Builtin("opencode-go", "OPENCODE_GO_API_KEY"),
)
_BUILTIN_IDS: Final = frozenset(item.provider_id for item in _BUILTINS)


def _env_reference(env_name: str | None, default: str | None) -> str | None:
    name = env_name or default
    if not name:
        return None
    if name.startswith(("env://", "keyring://")):
        return name
    return f"env://{name}"


def _trusted_hosts(base_url: str, key: str) -> frozenset[str]:
    parsed = urlsplit(base_url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise ConfigurationError(f"{key}: provider base URL must include a host")
    return frozenset({host})


def _generic_adapter(provider_id: str, cfg: ProviderSettings) -> object:
    from yantra.providers.adapters.generic import GenericOpenAICompatibleAdapter

    key = f"providers.{provider_id}.base_url"
    if not cfg.base_url:
        raise ConfigurationError(f'{key}: required for kind = "openai-compatible"')
    hosts = _trusted_hosts(cfg.base_url, key)
    reference = _env_reference(cfg.api_key_env, None)
    try:
        return GenericOpenAICompatibleAdapter(
            provider_id,
            cfg.base_url,
            trusted_hosts=hosts,
            credential_reference=reference,
            allow_private_network=cfg.allow_private_network,
        )
    except ValueError as exc:
        raise ConfigurationError(f"providers.{provider_id}: {exc}") from exc


def _builtin_adapter(item: _Builtin, cfg: ProviderSettings | None) -> object:
    from yantra.providers.adapters import (
        AnthropicAdapter,
        DeepSeekAdapter,
        GeminiAdapter,
        OllamaAdapter,
        OpenAIAdapter,
        OpenCodeGoAdapter,
        OpenCodeZenAdapter,
        OpenRouterAdapter,
    )

    pid = item.provider_id
    base_url = cfg.base_url if cfg is not None else None
    env_name = cfg.api_key_env if cfg is not None else None
    try:
        if pid == "ollama":
            return OllamaAdapter(base_url=base_url or "http://127.0.0.1:11434")
        if pid == "openai":
            default_url = "https://api.openai.com/v1"
            url = base_url or default_url
            hosts = (
                _trusted_hosts(url, "providers.openai.base_url")
                if base_url
                else frozenset({"api.openai.com"})
            )
            return OpenAIAdapter(
                base_url=url,
                trusted_hosts=hosts,
                credential_reference=_env_reference(env_name, "OPENAI_API_KEY"),
            )
        if pid == "anthropic":
            default_url = "https://api.anthropic.com/v1"
            url = base_url or default_url
            hosts = (
                _trusted_hosts(url, "providers.anthropic.base_url")
                if base_url
                else frozenset({"api.anthropic.com"})
            )
            return AnthropicAdapter(
                base_url=url,
                trusted_hosts=hosts,
                credential_reference=_env_reference(env_name, "ANTHROPIC_API_KEY"),
            )
        if pid == "gemini":
            default_url = "https://generativelanguage.googleapis.com/v1beta"
            url = base_url or default_url
            hosts = (
                _trusted_hosts(url, "providers.gemini.base_url")
                if base_url
                else frozenset({"generativelanguage.googleapis.com"})
            )
            return GeminiAdapter(
                base_url=url,
                trusted_hosts=hosts,
                credential_reference=_env_reference(env_name, "GEMINI_API_KEY"),
            )
        if base_url is not None:
            raise ConfigurationError(
                f"providers.{pid}.base_url: not supported by the built-in adapter; "
                'use kind = "openai-compatible" for custom endpoints'
            )
        reference = _env_reference(env_name, item.env_name)
        if pid == "openrouter":
            return OpenRouterAdapter(credential_reference=reference)
        if pid == "deepseek":
            return DeepSeekAdapter(credential_reference=reference)
        if pid == "opencode-zen":
            return OpenCodeZenAdapter(credential_reference=reference)
        if pid == "opencode-go":
            return OpenCodeGoAdapter(credential_reference=reference)
    except ValueError as exc:
        raise ConfigurationError(f"providers.{pid}: {exc}") from exc
    raise ConfigurationError(f"providers.{pid}: unknown built-in provider") from None


def build_registry(settings: Settings) -> ProviderRegistry:
    """Build a registry containing all built-ins plus configured custom providers."""
    registry = ProviderRegistry()
    generic_ids = {
        provider_id
        for provider_id, cfg in settings.providers.items()
        if cfg.kind == "openai-compatible"
    }
    for provider_id in sorted(generic_ids):
        cfg = settings.providers[provider_id]
        registry.register(
            _generic_adapter(provider_id, cfg),
            display_name=provider_id,
            is_local=bool(cfg.base_url and _is_loopback(cfg.base_url)),
        )
    for item in _BUILTINS:
        if item.provider_id in generic_ids:
            continue
        cfg = settings.providers.get(item.provider_id)
        if cfg is not None and cfg.kind not in (None, item.provider_id):
            raise ConfigurationError(
                f"providers.{item.provider_id}.kind: unsupported provider kind {cfg.kind!r}"
            )
        registry.register(
            _builtin_adapter(item, cfg),
            display_name=item.provider_id,
            is_local=item.local,
        )
    for provider_id in sorted(set(settings.providers) - _BUILTIN_IDS - generic_ids):
        cfg = settings.providers[provider_id]
        kind = cfg.kind or "openai-compatible"
        if kind != "openai-compatible":
            raise ConfigurationError(
                f"providers.{provider_id}.kind: unsupported provider kind {kind!r}"
            )
        registry.register(_generic_adapter(provider_id, cfg), display_name=provider_id)
    return registry


def _is_loopback(base_url: str) -> bool:
    host = (urlsplit(base_url).hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".localhost")


def _reference_ready(reference: str) -> bool:
    if reference.startswith("env://"):
        name = reference.removeprefix("env://").lstrip("/")
        return bool(os.environ.get(name))
    if reference.startswith("keyring://"):
        try:
            from yantra.security.credentials import CredentialReference, SystemKeyringBackend

            parsed = CredentialReference.parse(reference)
            backend = SystemKeyringBackend()
            return backend.get_password(parsed.service or "", parsed.account or "") is not None
        except Exception:
            return False
    return False


def _reference_status(reference: str) -> tuple[bool, str]:
    if reference.startswith("env://"):
        name = reference.removeprefix("env://").lstrip("/")
        if os.environ.get(name):
            return True, f"{name} is set"
        return False, f"set {name}"
    if reference.startswith("keyring://"):
        if _reference_ready(reference):
            return True, "credential found in OS keyring"
        return False, f"store {reference} in the OS keyring"
    return False, "configure a credential"


def provider_status(settings: Settings) -> tuple[tuple[str, bool, str], ...]:
    """Report provider readiness using only environment or keyring presence."""
    statuses: list[tuple[str, bool, str]] = []
    generic_ids = {
        provider_id
        for provider_id, cfg in settings.providers.items()
        if cfg.kind == "openai-compatible"
    }
    for item in _BUILTINS:
        if item.provider_id in generic_ids:
            continue
        cfg = settings.providers.get(item.provider_id)
        if item.local:
            base = cfg.base_url if cfg is not None and cfg.base_url else "http://127.0.0.1:11434"
            statuses.append((item.provider_id, True, f"local Ollama server at {base}"))
            continue
        reference = _env_reference(cfg.api_key_env if cfg is not None else None, item.env_name)
        assert reference is not None
        ready, hint = _reference_status(reference)
        statuses.append((item.provider_id, ready, hint))
    for provider_id in sorted(generic_ids):
        cfg = settings.providers[provider_id]
        if not cfg.base_url:
            statuses.append((provider_id, False, f"set providers.{provider_id}.base_url"))
            continue
        if cfg.api_key_env is None:
            statuses.append((provider_id, True, "no API key configured"))
            continue
        reference = _env_reference(cfg.api_key_env, None)
        assert reference is not None
        ready, hint = _reference_status(reference)
        statuses.append((provider_id, ready, hint))
    for provider_id in sorted(set(settings.providers) - _BUILTIN_IDS - generic_ids):
        cfg = settings.providers[provider_id]
        kind = cfg.kind or "openai-compatible"
        if kind != "openai-compatible":
            statuses.append((provider_id, False, f"unsupported provider kind {kind!r}"))
            continue
        if not cfg.base_url:
            statuses.append((provider_id, False, f"set providers.{provider_id}.base_url"))
            continue
        if cfg.api_key_env is None:
            statuses.append((provider_id, True, "no API key configured"))
            continue
        reference = _env_reference(cfg.api_key_env, None)
        assert reference is not None
        ready, hint = _reference_status(reference)
        statuses.append((provider_id, ready, hint))
    return tuple(statuses)


__all__ = ["build_registry", "provider_status"]
