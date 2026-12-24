"""Tests for the harness CLI, headless runner and setup wizard."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import types
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

import yantra.app.headless as headless
import yantra.cli as cli
from yantra.app.events import (
    AppEvent,
    ApprovalNeeded,
    Notice,
    TextDelta,
    ToolFinished,
    ToolStarted,
    TurnFinished,
)
from yantra.app.settings import Mode, Settings, config_path
from yantra.app.transcript import create_transcript, list_sessions, transcript_path
from yantra.core.errors import ConfigurationError


def _finish(ok: bool = True, output: str = "") -> TurnFinished:
    return TurnFinished(
        ok=ok,
        reason="final_response" if ok else "error",
        output=output,
        input_tokens=10,
        output_tokens=5,
        cost_usd=None,
        error=None if ok else "boom",
    )


def _approval(tool_name: str = "write", summary: str = "write a file") -> ApprovalNeeded:
    return ApprovalNeeded(
        request_id=uuid4(),
        tool_name=tool_name,
        arguments={"path": "a.txt"},
        summary=summary,
        diff=None,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )


def _install_session(monkeypatch: pytest.MonkeyPatch, events: list[AppEvent], finish: TurnFinished):
    created: dict[str, Any] = {"opened": [], "instances": []}

    class FakeSession:
        def __init__(self) -> None:
            self.answers: list[tuple[UUID, str]] = []
            self.closed = False
            self.cancelled = False
            self.objectives: list[str] = []
            self._emit: Any = None

        @classmethod
        async def open(
            cls,
            settings: Settings,
            workspace: Path,
            *,
            emit: Any,
            resume: UUID | None = None,
            gateway: object = None,
        ) -> FakeSession:
            instance = cls()
            instance._emit = emit
            created["opened"].append(
                {"settings": settings, "workspace": workspace, "resume": resume, "gateway": gateway}
            )
            created["instances"].append(instance)
            return instance

        def answer(self, request_id: UUID, answer: str) -> bool:
            self.answers.append((request_id, answer))
            return True

        def cancel(self) -> None:
            self.cancelled = True

        async def send(self, text: str) -> TurnFinished:
            self.objectives.append(text)
            for event in events:
                await self._emit(event)
            return finish

        async def aclose(self) -> None:
            self.closed = True

    monkeypatch.setattr(headless, "HarnessSession", FakeSession)
    return created


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    del tmp_path
    values: dict[str, Any] = {"model": "fake/model"}
    values.update(overrides)
    return Settings(**values)


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data-home"))
    monkeypatch.chdir(tmp_path)


def test_help_lists_new_commands(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.run_cli(["--help"])
    assert exit_info.value.code == 0
    output = capsys.readouterr().out
    for command in (
        "run",
        "service-run",
        "init",
        "sessions",
        "config",
        "tui",
        "doctor",
    ):
        assert command in output


def test_version_is_030(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.run_cli(["--version"])
    assert exit_info.value.code == 0
    assert "yantra 0.3.0" in capsys.readouterr().out


def test_default_command_without_terminal_points_to_run(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.run_cli([]) == 2
    assert "yantra run" in capsys.readouterr().err


def test_default_command_runs_lazy_tui(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []
    module = types.ModuleType("yantra.app.tui")

    async def run_tui(settings: Settings, workspace: Path, *, resume: UUID | None = None) -> int:
        calls.append({"settings": settings, "workspace": workspace, "resume": resume})
        return 0

    module.run_tui = run_tui  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yantra.app.tui", module)
    monkeypatch.setattr(cli, "_has_terminal", lambda: True)
    workspace = tmp_path / "repo"
    workspace.mkdir()
    code = cli.run_cli(
        [
            "--workspace",
            str(workspace),
            "--model",
            "openai/test-model",
            "--mode",
            "plan",
        ]
    )
    assert code == 0
    assert len(calls) == 1
    assert calls[0]["settings"].model == "openai/test-model"
    assert calls[0]["settings"].mode is Mode.PLAN
    assert calls[0]["workspace"] == workspace.resolve()
    assert calls[0]["resume"] is None


def test_continue_selects_newest_saved_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    older_id = uuid4()
    newer_id = uuid4()
    older = create_transcript(workspace, "fake/older", session_id=older_id)
    older.close()
    newer = create_transcript(workspace, "fake/newer", session_id=newer_id)
    newer.close()
    os.utime(transcript_path(older_id), (1_700_000_000, 1_700_000_000))
    os.utime(transcript_path(newer_id), (1_700_000_100, 1_700_000_100))
    assert list_sessions(workspace)[0].id == newer_id

    calls: list[UUID | None] = []
    module = types.ModuleType("yantra.app.tui")

    async def run_tui(
        settings: Settings, workspace_path: Path, *, resume: UUID | None = None
    ) -> int:
        del settings, workspace_path
        calls.append(resume)
        return 0

    module.run_tui = run_tui  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yantra.app.tui", module)
    monkeypatch.setattr(cli, "_has_terminal", lambda: True)
    assert cli.run_cli(["--continue", "--workspace", str(workspace)]) == 0
    assert calls == [newer_id]

    assert cli.run_cli(["tui", "--resume", str(older_id), "--workspace", str(workspace)]) == 0
    assert calls[-1] == older_id


def test_headless_text_streams_assistant_to_stdout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[AppEvent] = [
        TextDelta("Hello "),
        TextDelta("world"),
        ToolStarted(call_id="c1", name="read", arguments={"path": "a.txt"}),
        ToolFinished(
            call_id="c1",
            name="read",
            arguments={"path": "a.txt"},
            result={"ok": True},
            is_error=False,
            seconds=0.25,
        ),
        Notice(level="warning", text="careful"),
        _finish(True, "Hello world"),
    ]
    created = _install_session(monkeypatch, events, events[-1])
    out = io.StringIO()
    err = io.StringIO()
    status = asyncio_run(
        headless.run_headless(
            _settings(tmp_path),
            tmp_path,
            "say hi",
            output_stream=out,
            error_stream=err,
        )
    )
    assert status == 0
    assert out.getvalue() == "Hello world\n"
    stderr = err.getvalue()
    assert "tool started: read" in stderr
    assert "tool finished: read (ok, 0.25s)" in stderr
    assert "warning: careful" in stderr
    assert "tool started" not in out.getvalue()
    assert created["instances"][0].closed is True
    assert created["instances"][0].objectives == ["say hi"]


def test_headless_breaks_unfinished_text_before_stderr_on_same_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    finish = _finish(True, "then fix.")
    events: list[AppEvent] = [
        TextDelta("then fix."),
        ToolStarted(call_id="c1", name="read", arguments={"path": "a.txt"}),
        finish,
    ]
    _install_session(monkeypatch, events, finish)
    stream = tmp_path / "combined.log"
    with stream.open("w+") as handle:
        status = asyncio_run(
            headless.run_headless(
                _settings(tmp_path),
                tmp_path,
                "fix",
                output_stream=handle,
                error_stream=handle,
            )
        )
        handle.seek(0)
        text = handle.read()
    assert status == 0
    assert text.startswith("then fix.\ntool started: read")


def test_headless_breaks_unfinished_text_before_stderr_on_terminals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Terminal(io.StringIO):
        def __init__(self) -> None:
            super().__init__()
            self.peer: io.StringIO | None = None
            self.before_first_write: str | None = None

        def isatty(self) -> bool:
            return True

        def write(self, text: str) -> int:
            if self.peer is not None and self.before_first_write is None:
                self.before_first_write = self.peer.getvalue()
            return super().write(text)

    finish = _finish(True, "then fix.")
    events: list[AppEvent] = [
        TextDelta("then fix."),
        ToolStarted(call_id="c1", name="read", arguments={"path": "a.txt"}),
        finish,
    ]
    _install_session(monkeypatch, events, finish)
    out = Terminal()
    err = Terminal()
    err.peer = out
    status = asyncio_run(
        headless.run_headless(
            _settings(tmp_path), tmp_path, "fix", output_stream=out, error_stream=err
        )
    )
    assert status == 0
    assert err.before_first_write == "then fix.\n"


def test_headless_falls_back_to_finish_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    finish = _finish(True, "final text")
    _install_session(monkeypatch, [finish], finish)
    out = io.StringIO()
    status = asyncio_run(
        headless.run_headless(
            _settings(tmp_path),
            tmp_path,
            "say hi",
            output_stream=out,
            error_stream=io.StringIO(),
        )
    )
    assert status == 0
    assert out.getvalue() == "final text\n"


def test_headless_denies_approval_without_yes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    approval = _approval()
    events: list[AppEvent] = [approval, _finish(True, "done")]
    created = _install_session(monkeypatch, events, events[-1])
    out = io.StringIO()
    err = io.StringIO()
    status = asyncio_run(
        headless.run_headless(
            _settings(tmp_path),
            tmp_path,
            "edit",
            output_stream=out,
            error_stream=err,
        )
    )
    assert status == 0
    assert created["instances"][0].answers == [(approval.request_id, "deny")]
    assert "denied approval: write: write a file" in err.getvalue()
    assert "--yes" in err.getvalue()
    assert out.getvalue() == "done\n"


def test_headless_yes_approves_and_prints(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    approval = _approval("shell", "run pytest")
    events: list[AppEvent] = [approval, _finish(True, "ok")]
    created = _install_session(monkeypatch, events, events[-1])
    err = io.StringIO()
    status = asyncio_run(
        headless.run_headless(
            _settings(tmp_path),
            tmp_path,
            "test",
            yes=True,
            output_stream=io.StringIO(),
            error_stream=err,
        )
    )
    assert status == 0
    assert created["instances"][0].answers == [(approval.request_id, "once")]
    assert "approved (--yes): shell: run pytest" in err.getvalue()


def test_headless_json_emits_one_object_per_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    approval = _approval()
    events: list[AppEvent] = [
        TextDelta("hi"),
        approval,
        Notice(level="info", text="note"),
        _finish(True, "hi"),
    ]
    created = _install_session(monkeypatch, events, events[-1])
    out = io.StringIO()
    err = io.StringIO()
    status = asyncio_run(
        headless.run_headless(
            _settings(tmp_path),
            tmp_path,
            "hi",
            json_output=True,
            output_stream=out,
            error_stream=err,
        )
    )
    assert status == 0
    lines = out.getvalue().splitlines()
    assert len(lines) == len(events)
    decoded = [json.loads(line) for line in lines]
    assert [item["type"] for item in decoded] == [
        "text_delta",
        "approval_needed",
        "notice",
        "turn_finished",
    ]
    assert decoded[0]["text"] == "hi"
    assert decoded[1]["request_id"] == str(approval.request_id)
    assert decoded[1]["expires_at"] == approval.expires_at.isoformat()
    assert created["instances"][0].answers == [(approval.request_id, "deny")]
    assert "denied approval" in err.getvalue()


def test_headless_failed_turn_and_setup_error_codes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    finish = _finish(False, "")
    _install_session(monkeypatch, [finish], finish)
    err = io.StringIO()
    status = asyncio_run(
        headless.run_headless(
            _settings(tmp_path),
            tmp_path,
            "fail",
            output_stream=io.StringIO(),
            error_stream=err,
        )
    )
    assert status == 1
    assert "Error: boom" in err.getvalue()

    class FailingSession:
        @classmethod
        async def open(cls, *args: object, **kwargs: object) -> object:
            raise ConfigurationError("bad workspace")

    monkeypatch.setattr(headless, "HarnessSession", FailingSession)
    err2 = io.StringIO()
    status2 = asyncio_run(
        headless.run_headless(
            _settings(tmp_path),
            tmp_path,
            "fail",
            output_stream=io.StringIO(),
            error_stream=err2,
        )
    )
    assert status2 == 2
    assert "Error: bad workspace" in err2.getvalue()


def test_run_cli_piped_stdin_is_added_to_objective(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    finish = _finish(True, "ok")
    created = _install_session(monkeypatch, [TextDelta("ok"), finish], finish)
    monkeypatch.setattr(sys, "stdin", io.StringIO("piped text\n"))
    workspace = tmp_path / "repo"
    workspace.mkdir()
    assert (
        cli.run_cli(["run", "summarize", "--workspace", str(workspace), "--model", "fake/model"])
        == 0
    )
    assert created["instances"][0].objectives == ["summarize\n\npiped text"]


def test_run_cli_missing_objective_returns_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    workspace = tmp_path / "repo"
    workspace.mkdir()
    assert cli.run_cli(["run", "--workspace", str(workspace)]) == 2


def test_run_cli_keyboard_interrupt_returns_130(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def interrupted(*args: object, **kwargs: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(headless, "run_headless", interrupted)
    workspace = tmp_path / "repo"
    workspace.mkdir()
    assert cli.run_cli(["run", "stop", "--workspace", str(workspace)]) == 130


def test_init_writes_mode_0600_config_without_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    prompts: list[str] = []
    answers = iter(["openai", "MY_TEST_KEY", "openai/test-model"])

    def fake_input(prompt: str) -> str:
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr("builtins.input", fake_input)
    assert cli.run_cli(["init"]) == 0
    path = config_path()
    assert path == tmp_path / "config-home" / "yantra" / "config.toml"
    content = path.read_text(encoding="utf-8")
    assert 'model = "openai/test-model"' in content
    assert 'api_key_env = "MY_TEST_KEY"' in content
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert any("Provider" in prompt for prompt in prompts)
    assert any("environment variable" in prompt for prompt in prompts)
    assert any("Model" in prompt for prompt in prompts)
    assert "No API key" in capsys.readouterr().out


def test_init_asks_before_overwriting(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = config_path()
    path.parent.mkdir(parents=True)
    path.write_text("old = true\n", encoding="utf-8")
    os.chmod(path, 0o644)
    prompts: list[str] = []
    answers = iter(["openai", "OPENAI_API_KEY", "first/model", "n"])

    def decline_input(prompt: str) -> str:
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr("builtins.input", decline_input)
    assert cli.run_cli(["init"]) == 0
    assert any("Replace" in prompt for prompt in prompts)
    assert path.read_text(encoding="utf-8") == "old = true\n"

    answers = iter(["openai", "OPENAI_API_KEY", "second/model", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert cli.run_cli(["init"]) == 0
    content = path.read_text(encoding="utf-8")
    assert 'model = "openai/second/model"' in content
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_project_config_warnings_are_shown(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    workspace = tmp_path / "repo"
    project = workspace / ".yantra"
    project.mkdir(parents=True)
    project_file = project / "config.toml"
    project_file.write_text('mode = "full"\nmodel = "project/model"\n', encoding="utf-8")
    assert cli.run_cli(["config", "--workspace", str(workspace)]) == 0
    captured = capsys.readouterr()
    assert "ignored key 'mode'" in captured.err
    assert "project/model" in captured.out
    assert str(project_file) in captured.out


def test_config_redacts_secrets_and_shows_sources(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    global_path = config_path()
    global_path.parent.mkdir(parents=True)
    secret = "super-secret-env-value"
    global_path.write_text(
        "\n".join(
            [
                'model = "openai/test"',
                "[providers.openai]",
                'api_key_env = "MY_OPENAI_KEY"',
                "[mcp.demo]",
                'command = ["demo"]',
                "[mcp.demo.env]",
                f'API_SECRET = "{secret}"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "repo"
    workspace.mkdir()
    assert cli.run_cli(["config", "--workspace", str(workspace)]) == 0
    output = capsys.readouterr().out
    assert "MY_OPENAI_KEY" in output
    assert secret not in output
    assert "[redacted]" in output
    assert str(global_path) in output


def test_sessions_lists_saved_sessions(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    assert cli.run_cli(["sessions", "--workspace", str(workspace)]) == 0
    assert "No saved sessions" in capsys.readouterr().out

    session_id = uuid4()
    writer = create_transcript(workspace, "fake/model", session_id=session_id)
    writer.write_user("fix the tests")
    writer.close()
    assert cli.run_cli(["sessions", "--workspace", str(workspace)]) == 0
    output = capsys.readouterr().out
    assert str(session_id) in output
    assert "fix the tests" in output


def test_doctor_shows_model_provider_readiness_and_sandbox(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    global_path = config_path()
    global_path.parent.mkdir(parents=True)
    global_path.write_text('model = "openai/test-model"\n', encoding="utf-8")
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    assert cli.run_cli(["doctor"]) == 0
    output = capsys.readouterr().out
    assert "Model: openai/test-model" in output
    assert "Provider readiness" in output
    assert "openai:" in output
    assert "Sandbox:" in output


def test_version_and_help_avoid_heavy_imports() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    for flag in ("--version", "--help"):
        code = (
            "import sys\n"
            "from yantra.cli import run_cli\n"
            "try:\n"
            f"    run_cli([{flag!r}])\n"
            "except SystemExit as exc:\n"
            "    assert exc.code == 0, exc.code\n"
            "for name in ('textual', 'httpx', 'yantra.runtime.engine'):\n"
            "    assert name not in sys.modules, name\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=False,
            cwd=repo_root,
        )
        assert result.returncode == 0, result.stderr


def asyncio_run(coroutine: Any) -> Any:
    import asyncio

    return asyncio.run(coroutine)


@pytest.mark.parametrize("yes", [True, False])
def test_headless_approval_line_shows_exact_command_without_escapes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, yes: bool
) -> None:
    approval = replace(
        _approval("shell", "Run a command"), arguments={"command": "rm -rf build \x1b[31m\u202e"}
    )
    events: list[AppEvent] = [approval, _finish(True, "ok")]
    _install_session(monkeypatch, events, events[-1])
    err = io.StringIO()
    asyncio_run(
        headless.run_headless(
            _settings(tmp_path),
            tmp_path,
            "clean",
            yes=yes,
            output_stream=io.StringIO(),
            error_stream=err,
        )
    )
    assert "rm -rf build" in err.getvalue()
    assert "\x1b" not in err.getvalue()
    assert "\u202e" not in err.getvalue()


@pytest.mark.parametrize(
    ("provider", "typed", "saved"),
    [
        ("openai", "test-model", "openai/test-model"),
        ("openrouter", "vendor/test-model", "openrouter/vendor/test-model"),
        ("openai", "openai/test-model", "openai/test-model"),
    ],
)
def test_init_adds_missing_provider_to_model(
    monkeypatch: pytest.MonkeyPatch, provider: str, typed: str, saved: str
) -> None:
    answers = iter([provider, "MY_TEST_KEY", typed])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert cli.run_cli(["init"]) == 0
    assert f'model = "{saved}"' in config_path().read_text(encoding="utf-8")


def test_open_but_silent_stdin_does_not_hang_a_run_with_an_objective(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from yantra import cli

    read_fd, write_fd = os.pipe()
    monkeypatch.setattr(cli, "_STDIN_WAIT_SECONDS", 0.05)
    with os.fdopen(read_fd) as reader, os.fdopen(write_fd, "w") as writer:
        monkeypatch.setattr(sys, "stdin", reader)
        assert cli._compose_objective(["fix it"]) == "fix it"  # pyright: ignore[reportPrivateUsage]
        assert "no input arrived on stdin" in capsys.readouterr().err
        writer.write("late data")
        writer.flush()
        writer.close()
        assert (
            cli._compose_objective(["fix it"])  # pyright: ignore[reportPrivateUsage]
            == "fix it\n\nlate data"
        )
