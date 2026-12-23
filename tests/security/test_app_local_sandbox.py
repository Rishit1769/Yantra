"""Sandbox tests: real bubblewrap isolation checks plus unit tests.

The ``requires_bwrap`` tests run against the real ``bwrap`` binary and are
skipped only when it is missing. The remaining tests cover sandbox argument
construction, environment sanitisation and unavailable-sandbox handling.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from yantra.tools.coding_tools import build_coding_tools
from yantra.tools.local_sandbox import LocalSandbox
from yantra.tools.workspace import WorkspaceRoot

OWNER = uuid4()

HAS_BWRAP = sys.platform.startswith("linux") and shutil.which("bwrap") is not None
requires_bwrap = pytest.mark.skipif(not HAS_BWRAP, reason="bwrap is not available on this host")
requires_systemd_run = pytest.mark.skipif(
    shutil.which("systemd-run") is None, reason="systemd-run is not available on this host"
)


def _root(path: Path) -> WorkspaceRoot:
    path.mkdir(parents=True, exist_ok=True)
    return WorkspaceRoot.open(path, owner_id=OWNER)


def _shell_tool(root: WorkspaceRoot, sandbox: LocalSandbox) -> Any:
    for tool in build_coding_tools(root, sandbox=sandbox, shell_timeout_seconds=20):
        if tool.name == "shell":
            return tool
    raise AssertionError("shell tool missing")


def _run_shell(tool: Any, arguments: dict[str, Any]) -> Any:
    validated = tool.validate_input(arguments)
    executor = tool.executor
    assert executor is not None
    return asyncio.run(executor(validated))


def _host_pids_with(marker: str) -> list[int]:
    pids: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if marker.encode() in cmdline:
            pids.append(int(entry.name))
    return pids


def _wait_gone(marker: str, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _host_pids_with(marker):
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


# ---------------------------------------------------------------------------
# Unit tests (no bwrap required).
# ---------------------------------------------------------------------------


def test_default_hidden_paths_and_workspace_skip(workspace: Path) -> None:
    sandbox = LocalSandbox(workspace)
    names = {path.name for path in sandbox.hidden_paths}
    assert ".ssh" in names and ".gnupg" in names and ".aws" in names
    assert ".config" not in names  # only named subpaths are hidden
    containing = LocalSandbox(workspace, hidden_paths=[workspace.parent, workspace])
    visible = containing._visible_hidden_paths()
    assert workspace.parent not in visible
    assert workspace not in visible


def test_hidden_paths_args_for_dirs_files_and_missing(workspace: Path, tmp_path: Path) -> None:
    secret_dir = tmp_path / "secret_dir"
    secret_dir.mkdir()
    secret_file = tmp_path / "secret_file"
    secret_file.write_text("x", encoding="utf-8")
    missing = tmp_path / "missing"
    sandbox = LocalSandbox(workspace, hidden_paths=[secret_dir, secret_file, missing])
    argv = sandbox._bwrap_argv("bwrap", "echo hi")
    pairs = list(zip(argv, argv[1:], strict=False))
    assert ("--tmpfs", str(secret_dir.resolve())) in pairs
    file_index = argv.index(str(secret_file.resolve()))
    assert argv[file_index - 2 : file_index] == ["--ro-bind", "/dev/null"]
    assert str(missing.resolve()) not in argv


def test_bwrap_argv_order_network_and_workspace_under_tmp(workspace: Path) -> None:
    under_tmp = Path("/tmp") / f"yantra-order-{uuid4().hex}"
    sandbox = LocalSandbox(under_tmp, network=False, hidden_paths=[])
    argv = sandbox._bwrap_argv("bwrap", "echo hi")
    assert argv.index("/tmp") < argv.index(str(under_tmp.resolve()))
    bind_index = argv.index("--bind")
    assert argv[bind_index + 1 : bind_index + 3] == [
        str(under_tmp.resolve()),
        str(under_tmp.resolve()),
    ]
    assert "--unshare-net" in argv
    assert argv[-3:] == [sandbox._bash, "-c", "echo hi"]
    with_net = LocalSandbox(workspace, network=True, hidden_paths=[])
    assert "--unshare-net" not in with_net._bwrap_argv("bwrap", "echo hi")


def test_environment_drops_desktop_bus_and_agent_variables() -> None:
    sandbox = LocalSandbox(Path("/tmp"))
    dropped = {
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "DBUS_SYSTEM_BUS_ADDRESS": "unix:path=/run/dbus/system_bus_socket",
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
        "SSH_AGENT_PID": "1234",
        "GPG_AGENT_INFO": "/tmp/gpg-agent:1:1",
        "DISPLAY": ":0",
        "WAYLAND_DISPLAY": "wayland-0",
        "XAUTHORITY": "/tmp/xauth",
        "DOCKER_HOST": "unix:///run/docker.sock",
        "SAFE": "keep",
    }
    env = sandbox.environment(dropped)
    assert env == {"PATH": os.defpath, "SAFE": "keep"}


def test_environment_drops_secret_like_names() -> None:
    sandbox = LocalSandbox(Path("/tmp"))
    env = sandbox.environment(
        {
            "PATH": "/bin",
            "MY_API_KEY": "1",
            "github_token": "2",
            "DB_PASSWORD": "3",
            "AWS_SECRET_ACCESS_KEY": "4",
            "USER_CREDENTIALS": "5",
            "SAFE": "keep",
        }
    )
    assert env == {"PATH": "/bin", "SAFE": "keep"}


def test_disabled_sandbox_status_and_direct_wrap(workspace: Path) -> None:
    sandbox = LocalSandbox(workspace, enabled=False)
    status = sandbox.status()
    assert status.kind == "none"
    assert status.available is True
    assert "disabled" in status.detail
    argv = sandbox.wrap("echo hi")
    assert argv[-3:] == [sandbox._bash, "-c", "echo hi"]


# ---------------------------------------------------------------------------
# Real bwrap tests.
# ---------------------------------------------------------------------------


@requires_bwrap
def test_bwrap_status_reports_available(workspace: Path) -> None:
    status = LocalSandbox(workspace).status()
    assert status.kind == "bwrap"
    assert status.available is True
    assert "bwrap" in status.detail


@requires_bwrap
def test_bwrap_write_inside_workspace_works(workspace: Path) -> None:
    root = _root(workspace)
    tool = _shell_tool(root, LocalSandbox(workspace))
    out = _run_shell(tool, {"command": "echo hello > inside.txt && cat inside.txt"})
    assert out.ok is True
    assert out.exit_code == 0
    assert out.sandboxed is True
    assert "hello" in out.output
    assert (workspace / "inside.txt").read_text(encoding="utf-8") == "hello\n"


@requires_bwrap
def test_bwrap_write_outside_workspace_fails_and_leaves_no_file(workspace: Path) -> None:
    root = _root(workspace)
    tool = _shell_tool(root, LocalSandbox(workspace))
    outside = Path.home() / f".yantra-sandbox-outside-{uuid4().hex}"
    try:
        out = _run_shell(tool, {"command": f"touch {outside}"})
        assert out.ok is False
        assert out.exit_code != 0
        assert not outside.exists()
    finally:
        outside.unlink(missing_ok=True)


@requires_bwrap
def test_bwrap_hidden_path_cannot_be_read(workspace: Path) -> None:
    secret_dir = Path(tempfile.mkdtemp(prefix=".yantra-test-hidden-", dir=str(Path.home())))
    secret_file = secret_dir / "token.txt"
    secret_file.write_text("topsecret-value", encoding="utf-8")
    try:
        root = _root(workspace)
        sandbox = LocalSandbox(workspace, hidden_paths=[secret_dir])
        tool = _shell_tool(root, sandbox)
        out = _run_shell(tool, {"command": f"cat {secret_file}"})
        assert out.exit_code != 0
        assert "topsecret-value" not in out.output
        visible = LocalSandbox(workspace, hidden_paths=[])
        control = _run_shell(_shell_tool(root, visible), {"command": f"cat {secret_file}"})
        assert control.exit_code == 0
        assert "topsecret-value" in control.output
    finally:
        shutil.rmtree(secret_dir, ignore_errors=True)


@requires_bwrap
def test_bwrap_secret_environment_variable_is_absent(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("YANTRA_TEST_API_KEY", "supersecret")
    monkeypatch.setenv("YANTRA_TEST_TOKEN", "supersecret")
    root = _root(workspace)
    tool = _shell_tool(root, LocalSandbox(workspace))
    command = (
        'if [ -n "$YANTRA_TEST_API_KEY" ] || [ -n "$YANTRA_TEST_TOKEN" ]; '
        "then echo PRESENT; exit 1; else echo ABSENT; fi"
    )
    out = _run_shell(tool, {"command": command})
    assert out.ok is True
    assert out.output.strip() == "ABSENT"


@requires_bwrap
@requires_systemd_run
def test_bwrap_blocks_systemd_run_via_run_user(workspace: Path) -> None:
    root = _root(workspace)
    tool = _shell_tool(root, LocalSandbox(workspace))
    outside = Path.home() / f".yantra-systemd-escape-{uuid4().hex}"
    uid = os.getuid()
    command = (
        f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus "
        f"XDG_RUNTIME_DIR=/run/user/{uid} "
        f"systemd-run --user touch {shlex.quote(str(outside))}"
    )
    try:
        out = _run_shell(tool, {"command": command})
        assert out.ok is False
        assert not outside.exists()
    finally:
        outside.unlink(missing_ok=True)


@requires_bwrap
def test_bwrap_hides_run_docker_socket(workspace: Path) -> None:
    root = _root(workspace)
    tool = _shell_tool(root, LocalSandbox(workspace))
    out = _run_shell(tool, {"command": "test ! -e /run/docker.sock"})
    assert out.ok is True


@requires_bwrap
def test_bwrap_cannot_connect_to_server_under_run_user(workspace: Path) -> None:
    uid = os.getuid()
    user_run = Path(f"/run/user/{uid}")
    if not user_run.is_dir():
        pytest.skip("/run/user/<uid> does not exist")
    socket_path = user_run / f"yantra-test-{uuid4().hex}.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        server.bind(str(socket_path))
        server.listen(1)
        root = _root(workspace)
        tool = _shell_tool(root, LocalSandbox(workspace))
        script = (
            "import socket; s = socket.socket(socket.AF_UNIX); "
            f"s.settimeout(1.0); s.connect({str(socket_path)!r})"
        )
        command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
        out = _run_shell(tool, {"command": command})
        assert out.ok is False
    finally:
        server.close()
        socket_path.unlink(missing_ok=True)


@requires_bwrap
def test_bwrap_resolv_conf_is_readable(workspace: Path) -> None:
    root = _root(workspace)
    tool = _shell_tool(root, LocalSandbox(workspace))
    out = _run_shell(tool, {"command": "cat /etc/resolv.conf"})
    assert out.ok is True
    assert out.exit_code == 0


@requires_bwrap
def test_bwrap_network_off_blocks_connections(workspace: Path) -> None:
    root = _root(workspace)
    tool = _shell_tool(root, LocalSandbox(workspace, network=False))
    script = 'import socket; s = socket.socket(); s.settimeout(3); s.connect(("1.1.1.1", 443))'
    out = _run_shell(tool, {"command": f"{sys.executable} -c '{script}'"})
    assert out.ok is False
    assert out.exit_code != 0


@requires_bwrap
def test_bwrap_timeout_kills_background_grandchild(workspace: Path) -> None:
    root = _root(workspace)
    tool = _shell_tool(root, LocalSandbox(workspace))
    marker = f"317.{uuid4().int % 1_000_000}"
    out = _run_shell(
        tool,
        {"command": f"sleep {marker} & wait", "timeout_seconds": 1.0},
    )
    assert out.timed_out is True
    assert out.ok is False
    assert _wait_gone(marker)


@requires_bwrap
def test_bwrap_cancellation_kills_background_grandchild(workspace: Path) -> None:
    root = _root(workspace)
    tool = _shell_tool(root, LocalSandbox(workspace))
    marker = f"318.{uuid4().int % 1_000_000}"

    async def scenario() -> None:
        validated = tool.validate_input(
            {"command": f"sleep {marker} & wait", "timeout_seconds": 30}
        )
        executor = tool.executor
        assert executor is not None
        task = asyncio.ensure_future(executor(validated))
        deadline = time.monotonic() + 10.0
        while not _host_pids_with(marker) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert _host_pids_with(marker), "background process did not start"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _wait_gone(marker)

    asyncio.run(scenario())
