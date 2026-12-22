"""Red-first tests for the v1 CLI command catalogue and safe defaults."""

from __future__ import annotations

import argparse
import uuid

import pytest

import yantra.cli as cli


def _all_option_strings(parser: argparse.ArgumentParser) -> set[str]:
    found: set[str] = set()
    for action in parser._actions:  # noqa: SLF001
        found.update(action.option_strings)
        if isinstance(action, argparse._SubParsersAction):  # noqa: SLF001
            subparsers = action.choices
            for subparser in subparsers.values():
                found.update(_all_option_strings(subparser))
    return found


def test_help_lists_v1_command_catalogue(capsys) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.run_cli(["--help"])
    assert exit_info.value.code == 0
    output = capsys.readouterr().out
    for command in (
        "doctor",
        "providers",
        "models",
        "quickstart",
        "run",
        "status",
        "cancel",
        "events",
        "approvals",
        "connect",
        "remote",
        "tui",
    ):
        assert command in output


def test_no_secret_accepting_argv_flags_exist() -> None:
    parser = cli._build_parser()  # noqa: SLF001
    options = {option.lower() for option in _all_option_strings(parser)}
    forbidden_markers = ("token", "secret", "password", "passwd", "cookie", "api-key", "credential")
    offenders = {
        option for option in options if any(marker in option for marker in forbidden_markers)
    }
    assert offenders == set()


def test_approvals_require_digest_and_valid_digest_shape() -> None:
    approval_id = str(uuid.uuid4())
    with pytest.raises(SystemExit) as missing:
        cli.run_cli(["approvals", "approve", approval_id])
    assert missing.value.code == 2

    with pytest.raises(SystemExit) as malformed:
        cli.run_cli(["approvals", "deny", approval_id, "--digest", "not-a-digest"])
    assert malformed.value.code == 2


def test_approvals_requires_explicit_subcommand() -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.run_cli(["approvals"])
    assert exit_info.value.code == 2


def test_connect_and_remote_report_runtime_requirement_honestly(capsys) -> None:
    assert cli.run_cli(["connect", "gmail"]) == 1
    output = capsys.readouterr().out
    assert "requires runtime service" in output

    assert cli.run_cli(["remote", "pair", "telegram"]) == 1
    output = capsys.readouterr().out
    assert "requires runtime service" in output


def test_service_commands_fail_clearly_without_running_service(monkeypatch, capsys) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", "/nonexistent-yantra-state")
    run_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    assert cli.run_cli(["status", run_id, "--session", session_id]) == 1
    output = capsys.readouterr().out
    assert "no runtime service" in output.lower()
    assert "does not start background services" in output


def test_doctor_reports_redacted_readiness_without_network(monkeypatch, capsys, tmp_path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    secret = "v1-doctor-secret-canary"
    monkeypatch.setenv("OPENCODE_ZEN_API_KEY", secret)
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)

    def fail_client_error(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("doctor must not make network calls by default")

    monkeypatch.setattr(cli.httpx, "Client", fail_client_error)
    assert cli.run_cli(["doctor"]) == 0
    output = capsys.readouterr().out
    assert "Capability readiness" in output
    assert "Storage mode:" in output
    assert "Runtime service:" in output
    assert "Optional extras:" in output
    assert secret not in output
    assert "installation checks passed" in output
