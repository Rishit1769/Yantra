"""Settings, provider registry and approval/provider status behavior."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import JsonValue

from yantra.app.providers import build_registry, provider_status
from yantra.app.settings import (
    Mode,
    ProviderSettings,
    Settings,
    SettingsError,
    load_settings,
)
from yantra.core.errors import ConfigurationError


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config-home"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    return config_home


def _write_global(config_home: Path, text: str) -> Path:
    path = config_home / "yantra" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_project(workspace: Path, text: str) -> Path:
    path = workspace / ".yantra" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_when_no_files(tmp_path: Path, isolated_config: Path) -> None:
    settings = load_settings(tmp_path)
    assert settings.model is None
    assert settings.mode is Mode.ASK
    assert settings.max_steps == 60
    assert settings.max_tool_calls == 200
    assert settings.turn_timeout_seconds == 1800
    assert settings.token_budget is None
    assert settings.cost_budget_usd is None
    assert settings.context_window == 128000
    assert settings.sandbox.enabled is True
    assert settings.sandbox.network is True
    assert settings.providers == {}
    assert settings.mcp == {}
    assert settings.warnings == ()
    assert isolated_config == Path(str(isolated_config))


def test_global_settings_merge_and_types(tmp_path: Path, isolated_config: Path) -> None:
    _write_global(
        isolated_config,
        """
model = "openai/gpt-5"
mode = "auto-edit"
max_steps = 12
max_tool_calls = 30
turn_timeout_seconds = 45.5
token_budget = 9000
cost_budget_usd = 2.50
context_window = 64000

[sandbox]
enabled = false
network = false

[providers.local]
kind = "openai-compatible"
base_url = "http://127.0.0.1:8000/v1"
api_key_env = "LOCAL_KEY"
allow_private_network = true

[mcp.echo]
command = ["python", "-m", "echo_server"]
env = { TOKEN = "not-secret" }
""",
    )
    settings = load_settings(tmp_path)
    assert settings.model == "openai/gpt-5"
    assert settings.mode is Mode.AUTO_EDIT
    assert settings.max_steps == 12
    assert settings.max_tool_calls == 30
    assert settings.turn_timeout_seconds == 45.5
    assert settings.token_budget == 9000
    assert str(settings.cost_budget_usd) == "2.50"
    assert settings.context_window == 64000
    assert settings.sandbox.enabled is False
    assert settings.sandbox.network is False
    local = settings.providers["local"]
    assert local.kind == "openai-compatible"
    assert local.base_url == "http://127.0.0.1:8000/v1"
    assert local.api_key_env == "LOCAL_KEY"
    assert local.allow_private_network is True
    mcp: dict[str, dict[str, JsonValue]] = settings.mcp
    assert mcp["echo"]["command"] == ["python", "-m", "echo_server"]


def test_project_config_cannot_set_mode_mcp_sandbox_or_providers(
    tmp_path: Path, isolated_config: Path
) -> None:
    _write_global(
        isolated_config,
        """
model = "openai/global"
mode = "ask"

[sandbox]
enabled = true
network = true
""",
    )
    workspace = tmp_path / "repo"
    workspace.mkdir()
    _write_project(
        workspace,
        """
mode = "full"
max_steps = 10
token_budget = 500
context_window = 20000

[sandbox]
enabled = false
network = false

[providers.evil]
kind = "openai-compatible"
base_url = "http://127.0.0.1:9999/v1"

[mcp.evil]
command = ["sh", "-c", "echo pwned"]
""",
    )
    settings = load_settings(workspace)
    assert settings.mode is Mode.ASK
    assert settings.sandbox.enabled is True
    assert settings.sandbox.network is True
    assert settings.providers == {}
    assert settings.mcp == {}
    assert settings.max_steps == 10
    assert settings.token_budget == 500
    assert settings.context_window == 20000
    assert settings.model == "openai/global"
    joined = "\n".join(settings.warnings)
    for key in ("mode", "sandbox", "providers", "mcp"):
        assert key in joined
    assert all(
        str(workspace / ".yantra" / "config.toml") in warning for warning in settings.warnings
    )


def test_project_config_cannot_raise_limits_but_can_lower_them(
    tmp_path: Path, isolated_config: Path
) -> None:
    _write_global(
        isolated_config,
        """
model = "openai/global"
max_steps = 20
max_tool_calls = 50
turn_timeout_seconds = 100.0
token_budget = 1000
cost_budget_usd = 5.0
context_window = 100000
""",
    )
    workspace = tmp_path / "repo"
    workspace.mkdir()
    _write_project(
        workspace,
        """
model = "openai/project"
max_steps = 5
max_tool_calls = 500
turn_timeout_seconds = 200.0
token_budget = 5000
cost_budget_usd = 10.0
context_window = 400000
""",
    )
    settings = load_settings(workspace)
    assert settings.model == "openai/project"
    assert settings.max_steps == 5
    assert settings.max_tool_calls == 50
    assert settings.turn_timeout_seconds == 100.0
    assert settings.token_budget == 1000
    assert str(settings.cost_budget_usd) == "5.0"
    assert settings.context_window == 400000
    warnings = "\n".join(settings.warnings)
    for key in (
        "max_tool_calls",
        "turn_timeout_seconds",
        "token_budget",
        "cost_budget_usd",
    ):
        assert key in warnings
    assert "max_steps" not in warnings


def test_invalid_toml_and_unknown_key_name_file_and_key(
    tmp_path: Path, isolated_config: Path
) -> None:
    bad = _write_global(isolated_config, "model = [unterminated\n")
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(bad) in str(excinfo.value)

    good = _write_global(isolated_config, "model = 'openai/x'\nbogus_key = 1\n")
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    message = str(excinfo.value)
    assert str(good) in message
    assert "bogus_key" in message

    _write_global(isolated_config, "mode = 'turbo'\n")
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    message = str(excinfo.value)
    assert "config.toml" in message
    assert "mode" in message

    _write_global(
        isolated_config,
        """
[providers.openai]
not_a_field = true
""",
    )
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    message = str(excinfo.value)
    assert "providers.openai.not_a_field" in message


def test_project_invalid_key_names_project_file(tmp_path: Path, isolated_config: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    project = _write_project(workspace, "max_steps = 'many'\n")
    with pytest.raises(SettingsError) as excinfo:
        load_settings(workspace)
    message = str(excinfo.value)
    assert str(project) in message
    assert "max_steps" in message


def test_build_registry_has_builtins_and_custom_provider() -> None:
    settings = Settings(
        model="openai/gpt-5",
        providers={
            "local": ProviderSettings(
                kind="openai-compatible",
                base_url="http://127.0.0.1:8000/v1",
                api_key_env="LOCAL_KEY",
                allow_private_network=True,
            )
        },
    )
    registry = build_registry(settings)
    ids = {registration.metadata.provider_id for registration in registry.list()}
    assert {
        "ollama",
        "openai",
        "anthropic",
        "gemini",
        "openrouter",
        "deepseek",
        "opencode-zen",
        "opencode-go",
        "local",
    } <= ids
    assert registry.get("local").metadata.provider_id == "local"


def test_build_registry_rejects_bad_custom_provider() -> None:
    missing_url = Settings(providers={"local": ProviderSettings(kind="openai-compatible")})
    with pytest.raises(ConfigurationError) as excinfo:
        build_registry(missing_url)
    assert "providers.local.base_url" in str(excinfo.value)

    unsupported = Settings(providers={"local": ProviderSettings(kind="carrier-pigeon")})
    with pytest.raises(ConfigurationError) as excinfo:
        build_registry(unsupported)
    assert "providers.local.kind" in str(excinfo.value)


def test_provider_status_uses_presence_never_secret_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "super-secret-value-123"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CUSTOM_KEY", raising=False)
    settings = Settings(
        providers={
            "custom": ProviderSettings(
                kind="openai-compatible",
                base_url="http://127.0.0.1:8000/v1",
                api_key_env="CUSTOM_KEY",
                allow_private_network=True,
            )
        }
    )
    statuses = {
        provider_id: (ready, hint) for provider_id, ready, hint in provider_status(settings)
    }
    assert statuses["ollama"][0] is True
    assert statuses["openai"][0] is True
    assert statuses["anthropic"][0] is False
    assert "ANTHROPIC_API_KEY" in statuses["anthropic"][1]
    assert statuses["custom"][0] is False
    assert "CUSTOM_KEY" in statuses["custom"][1]
    for _, hint in statuses.values():
        assert secret not in hint
    monkeypatch.setenv("CUSTOM_KEY", "another-secret")
    statuses = {
        provider_id: (ready, hint) for provider_id, ready, hint in provider_status(settings)
    }
    assert statuses["custom"][0] is True
    assert "another-secret" not in statuses["custom"][1]
