# pyright: reportPrivateUsage=false
"""Safety-focused tests for approval rendering and first-run setup."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from tests.unit.test_app_tui import running_app, screen_text
from textual.widgets import Input

from yantra.app.events import ApprovalNeeded
from yantra.app.settings import Settings
from yantra.app.tui.approval import (
    approval_body,
    badge_text,
    coverage_text,
    exact_text,
)
from yantra.app.tui.widgets import PromptInput

_PROVIDER_ENV_NAMES = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "OPENROUTER_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENCODE_ZEN_API_KEY",
    "OPENCODE_GO_API_KEY",
)


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data-home"))
    monkeypatch.chdir(tmp_path)
    for name in _PROVIDER_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _approval(
    tool_name: str,
    arguments: dict[str, object],
    *,
    diff: str | None = None,
    summary: str = "approval needed",
) -> ApprovalNeeded:
    return ApprovalNeeded(
        request_id=uuid4(),
        tool_name=tool_name,
        arguments=arguments,  # type: ignore[arg-type]
        summary=summary,
        diff=diff,
        expires_at=datetime.now(UTC) + timedelta(seconds=300),
    )


def _config_path(tmp_path: Path) -> Path:
    return tmp_path / "config-home" / "yantra" / "config.toml"


def test_approval_body_shell_escape_and_no_truncation() -> None:
    command = "echo safe \x1b]\nrm -rf important\n\x07"
    body = approval_body(_approval("shell", {"command": command}), warning="red")
    text = body.plain
    lines = text.splitlines()
    assert lines[0] == "Contains hidden characters, shown as \\x.. or \\u...."
    assert "rm -rf important" in text
    assert "\\x1b" in text
    assert "\\x07" in text
    assert "\x1b" not in text
    assert "\x07" not in text


def test_exact_text_escapes_control_bidi_and_zero_width() -> None:
    assert exact_text("a\rb\u202ec\u200bd") == "a\\x0db\\u202ec\\u200bd"
    assert exact_text("line1\nline2\tx", multiline=True) == "line1\nline2\tx"
    assert exact_text("line1\nline2\tx", multiline=False) == "line1\\nline2\\tx"
    assert exact_text("a\u00a0b\U000e0001") == "a\\xa0b\\U000e0001"

    body = approval_body(_approval("shell", {"command": "one\rtwo\u202ethree\u200bfour"}))
    text = body.plain
    assert "\\x0d" in text
    assert "\\u202e" in text
    assert "\\u200b" in text
    assert "\r" not in text
    assert "\u202e" not in text
    assert "\u200b" not in text


def test_approval_body_clips_diff_write_and_edit_with_warning() -> None:
    content = "\n".join(f"line {index}" for index in range(600))
    body = approval_body(
        _approval("write", {"path": "big.txt", "content": content}),
        warning="red",
    )
    text = body.plain
    assert "line 499" in text
    assert "line 500" not in text
    assert "… 100 more lines not shown" in text
    marker = text.index("… 100 more lines not shown")
    assert any(span.start <= marker < span.end and "red" in str(span.style) for span in body.spans)

    old_text = "\n".join(f"old {index}" for index in range(600))
    new_text = "\n".join(f"new {index}" for index in range(601))
    edit_body = approval_body(
        _approval("edit", {"path": "big.txt", "old_text": old_text, "new_text": new_text})
    )
    edit_text = edit_body.plain
    assert "… 100 more lines not shown" in edit_text
    assert "… 101 more lines not shown" in edit_text

    diff = "\n".join(f"+line {index}" for index in range(600))
    diff_body = approval_body(_approval("edit", {"path": "big.txt"}, diff=diff))
    assert "… 100 more lines not shown" in diff_body.plain


def test_approval_body_non_string_arguments_use_sorted_json_and_escapes() -> None:
    event = _approval(
        "mcp.demo",
        {
            "payload": {"z": "bad\x1bvalue", "a": 1},
            "count": 7,
        },
    )
    body = approval_body(event)
    text = body.plain
    assert '"a": 1, "z": "bad\\u001bvalue"' in text
    assert "count: 7" in text
    assert "\x1b" not in text
    assert "Contains hidden characters" in text.splitlines()[0]


def test_badge_and_coverage_clip_with_ellipsis_and_escape() -> None:
    command = "a\x1b" + "b" * 100
    arguments = {"command": command}
    badge = badge_text("shell", arguments)
    coverage = coverage_text("shell", arguments)
    assert "\\x1b" in badge
    assert badge.endswith("…")
    assert "…" in coverage
    assert "\x1b" not in badge
    assert "\x1b" not in coverage


def test_first_run_ollama_writes_config_and_opens_prompt(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running_app(
            settings=Settings(model=None),
            workspace=tmp_path,
        ) as (app, pilot, factory):
            assert app._setup is True
            assert "Choose a provider" in screen_text(app)
            assert "ollama" in screen_text(app)
            assert app.query_one("#setup-model", Input).display is False

            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            assert "Model id" in screen_text(app)
            model_input = app.query_one("#setup-model", Input)
            assert model_input.display is True
            assert model_input.placeholder == "model id, for example qwen3"

            for key in ("q", "w", "e", "n", "3"):
                await pilot.press(key)  # type: ignore[attr-defined]
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            assert model_input.value == "qwen3"
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.15)  # type: ignore[attr-defined]

            path = _config_path(tmp_path)
            assert path.exists()
            assert 'model = "ollama/qwen3"' in path.read_text(encoding="utf-8")
            assert app._setup is False
            assert app.settings.model == "ollama/qwen3"
            assert len(factory.sessions) == 1
            prompt = app.query_one("#prompt", PromptInput)
            assert prompt.display is True
            from yantra.app.tui.dialogs import SetupView

            assert app.query_one("#setup", SetupView).display is False

            prompt.text = "hello"
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]
            assert factory.sessions[0].sent == ["hello"]

    asyncio.run(scenario())


def test_first_run_openai_without_key_shows_export_line(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running_app(
            settings=Settings(model=None),
            workspace=tmp_path,
        ) as (app, pilot, factory):
            await pilot.press("down")  # type: ignore[attr-defined]
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            assert "Model id" in screen_text(app)
            model_input = app.query_one("#setup-model", Input)
            assert model_input.placeholder == "model id, for example gpt-4.1-mini"

            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            assert "Model id" in screen_text(app)
            assert not _config_path(tmp_path).exists()

            model_input.value = "gpt-4.1-mini"
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.15)  # type: ignore[attr-defined]

            path = _config_path(tmp_path)
            assert path.exists()
            content = path.read_text(encoding="utf-8")
            assert 'model = "openai/gpt-4.1-mini"' in content
            assert 'api_key_env = "OPENAI_API_KEY"' in content
            text = screen_text(app)
            compact = text.replace(" ", "")
            assert f"Saved {path}.".replace(" ", "") in compact
            assert "Set your key, then start Yantra again:" in text
            assert 'export OPENAI_API_KEY="your key"' in text
            assert factory.sessions == []
            assert app.query_one("#prompt", PromptInput).display is False

    asyncio.run(scenario())


def test_first_run_does_not_overwrite_existing_config(tmp_path: Path) -> None:
    path = _config_path(tmp_path)
    path.parent.mkdir(parents=True)
    original = b'model = "keep/me"\n[mcp.demo]\ncommand = ["demo"]\n'
    path.write_bytes(original)

    async def scenario() -> None:
        async with running_app(
            settings=Settings(model=None),
            workspace=tmp_path,
        ) as (app, pilot, factory):
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            model_input = app.query_one("#setup-model", Input)
            model_input.value = "qwen3"
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.15)  # type: ignore[attr-defined]

            assert path.read_bytes() == original
            text = screen_text(app)
            compact = text.replace(" ", "")
            expected = f"{path} already exists. Add this line at the top:"
            assert expected.replace(" ", "") in compact
            assert 'model = "ollama/qwen3"' in text
            assert factory.sessions == []
            assert app.query_one("#prompt", PromptInput).display is False

    asyncio.run(scenario())


def test_model_set_and_key_present_skips_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    settings = Settings(model="openai/gpt-4.1-mini")

    async def scenario() -> None:
        async with running_app(settings=settings, workspace=tmp_path) as (app, pilot, factory):
            assert app._setup is False
            assert len(app.query("#setup")) == 0
            assert app.query_one("#prompt", PromptInput).display is True
            assert len(factory.sessions) == 1
            await pilot.press("ctrl+d")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_model_set_missing_key_skips_to_key_message(tmp_path: Path) -> None:
    settings = Settings(model="openai/gpt-4.1-mini")

    async def scenario() -> None:
        async with running_app(settings=settings, workspace=tmp_path) as (app, pilot, factory):
            assert app._setup is True
            text = screen_text(app)
            assert "openai needs an API key." in text
            assert "Set your key, then start Yantra again:" in text
            assert 'export OPENAI_API_KEY="your key"' in text
            assert "Choose a provider" not in text
            assert "Model id" not in text
            assert not _config_path(tmp_path).exists()
            assert factory.sessions == []
            assert app.query_one("#prompt", PromptInput).display is False
            await pilot.press("q")  # type: ignore[attr-defined]
            await pilot.pause(0.1)  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_setup_escape_goes_back_one_step(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with running_app(
            settings=Settings(model=None),
            workspace=tmp_path,
        ) as (app, pilot, _factory):
            assert "Choose a provider" in screen_text(app)
            assert "Up/Down" in screen_text(app)
            await pilot.press("enter")  # type: ignore[attr-defined]
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            assert "Model id" in screen_text(app)
            assert "Esc back" in screen_text(app)
            await pilot.press("escape")  # type: ignore[attr-defined]
            await pilot.pause(0.02)  # type: ignore[attr-defined]
            assert "Choose a provider" in screen_text(app)
            assert app.query_one("#setup-model", Input).display is False

    asyncio.run(scenario())


def test_panel_says_when_a_command_continues_out_of_view() -> None:
    command = "echo safe" + "\n" * 60 + "rm -rf important"

    async def scenario() -> None:
        async with running_app(settings=Settings(model="ollama/m")) as (app, pilot, _factory):
            await app.emit_event(_approval("shell", {"command": command}))
            await pilot.pause(0.2)
            assert "more lines below" in screen_text(app)
            for _ in range(12):
                await pilot.press("pagedown")
            await pilot.pause(0.2)
            assert "rm -rf important" in screen_text(app)
            assert "more lines below" not in screen_text(app)
            await app.emit_event(_approval("shell", {"command": "ls"}))
            app._handle_approval_key("n")
            await pilot.pause(0.2)
            assert "more lines below" not in screen_text(app)

    asyncio.run(scenario())
