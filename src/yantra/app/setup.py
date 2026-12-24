"""Interactive setup wizard for ``yantra init``."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

from yantra.app.settings import Settings, config_path

_PROVIDER_ENV: dict[str, str] = {
    "ollama": "",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "opencode-zen": "OPENCODE_ZEN_API_KEY",
    "opencode-go": "OPENCODE_GO_API_KEY",
}
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def qualify_model(provider: str, model: str) -> str:
    """Prefix the provider once, leaving an already-qualified model intact."""
    if model.startswith(f"{provider}/"):
        return model
    return f"{provider}/{model}"


def provider_env_name(provider: str, settings: Settings | None = None) -> str:
    """Return the environment variable name holding this provider's key."""
    cfg = settings.providers.get(provider) if settings is not None else None
    raw = cfg.api_key_env if cfg is not None and cfg.api_key_env else ""
    if not raw:
        raw = _PROVIDER_ENV.get(provider, "")
    if raw.startswith("env://"):
        return raw.removeprefix("env://").lstrip("/")
    if raw.startswith("keyring://"):
        return ""
    return raw


def write_starter_config(provider: str, env_name: str, model: str) -> Path:
    """Write a starter config.toml and return its path."""
    path = config_path()
    qualified = qualify_model(provider, model)
    lines = [f"model = {json.dumps(qualified)}", 'mode = "ask"', ""]
    if env_name:
        lines.extend([f"[providers.{provider}]", f"api_key_env = {json.dumps(env_name)}", ""])
    content = "\n".join(lines).rstrip("\n") + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
    os.chmod(path, 0o600)
    return path


def run_init() -> int:
    """Ask for provider, key environment variable name and model, then write config."""
    path = config_path()
    print(
        "Yantra setup. Yantra never asks for or stores your API key; "
        "it stores the name of the environment variable that holds it."
    )
    try:
        provider = input("Provider [openai]: ").strip() or "openai"
        if provider not in _PROVIDER_ENV:
            choices = ", ".join(_PROVIDER_ENV)
            print(
                f"Error: unknown provider {provider!r}; choose one of: {choices}", file=sys.stderr
            )
            return 2
        default_env = _PROVIDER_ENV[provider]
        if default_env:
            env_prompt = f"API key environment variable [{default_env}]: "
        else:
            env_prompt = "API key environment variable (blank for none): "
        env_name = input(env_prompt).strip() or default_env
        if env_name and not _ENV_NAME_RE.match(env_name):
            print(f"Error: invalid environment variable name: {env_name}", file=sys.stderr)
            return 2
        if provider != "ollama" and not env_name:
            print(
                "Error: an environment variable name is required for this provider", file=sys.stderr
            )
            return 2
        model = input("Model (provider/model): ").strip()
        if not model:
            print("Error: a model is required", file=sys.stderr)
            return 2
        model = qualify_model(provider, model)
        if path.exists():
            answer = input(f"{path} already exists. Replace it? [y/N]: ").strip().lower()
            if answer not in {"y", "yes"}:
                print(f"Kept existing {path}.")
                return 0
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        return 130
    except EOFError:
        print("Error: input ended before setup completed", file=sys.stderr)
        return 2

    try:
        path = write_starter_config(provider, env_name, model)
    except OSError as exc:
        print(f"Error: cannot write {path}: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {path} (mode 0600).")
    if env_name:
        print(
            f"Export {env_name} in your shell before running Yantra. No API key was read or stored."
        )
    else:
        print("No API key was read or stored.")
    return 0


__all__ = ["provider_env_name", "qualify_model", "run_init", "write_starter_config"]
