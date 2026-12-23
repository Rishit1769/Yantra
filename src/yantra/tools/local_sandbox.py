"""OS-level sandbox for the shell tool.

The Linux backend uses bubblewrap (``bwrap``) with a read-only root, a private
``/tmp``, the workspace bound read-write, and a new session/PID namespace so a
timeout or cancellation reaps the whole process tree.  The macOS backend builds
an equivalent ``sandbox-exec`` profile; it is marked untested on this host.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from yantra.core.errors import YantraError

SandboxKind = Literal["bwrap", "seatbelt", "none"]

_PROBE_TIMEOUT_SECONDS: Final = 5.0
_ENV_SECRET_MARKERS: Final = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")
_ENV_DROPPED_NAMES: Final = frozenset(
    {
        "DBUS_SESSION_BUS_ADDRESS",
        "DBUS_SYSTEM_BUS_ADDRESS",
        "XDG_RUNTIME_DIR",
        "SSH_AUTH_SOCK",
        "SSH_AGENT_PID",
        "GPG_AGENT_INFO",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XAUTHORITY",
        "DOCKER_HOST",
    }
)

_DEFAULT_HIDDEN_PATHS: Final = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".azure",
    ".kube",
    ".docker",
    ".netrc",
    ".config/gh",
    ".config/gcloud",
    ".config/yantra",
    ".config/opencode-subs",
    ".hermes",
    ".claude",
    ".codex",
    ".local/share/yantra",
    ".local/share/keyrings",
    ".git-credentials",
    ".npmrc",
    ".pypirc",
)


class SandboxUnavailableError(YantraError):
    """The sandbox is enabled but could not be verified on this host."""

    code = "sandbox_unavailable"


@dataclass(frozen=True, slots=True)
class SandboxStatus:
    kind: SandboxKind
    available: bool
    detail: str


def _default_hidden_paths() -> tuple[Path, ...]:
    home = Path.home()
    return tuple(home / relative for relative in _DEFAULT_HIDDEN_PATHS)


def _contains(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
    except ValueError:
        return False
    return True


class LocalSandbox:
    """Describes and wraps shell commands for one workspace root."""

    def __init__(
        self,
        workspace: Path,
        *,
        enabled: bool = True,
        network: bool = True,
        hidden_paths: Iterable[Path] | None = None,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.enabled = enabled
        self.network = network
        self.hidden_paths: tuple[Path, ...] = (
            tuple(Path(p) for p in hidden_paths)
            if hidden_paths is not None
            else _default_hidden_paths()
        )
        self._status: SandboxStatus | None = None

    # -- status -------------------------------------------------------------

    def status(self) -> SandboxStatus:
        """Probe once (by running a trivial command) and cache the result."""
        if self._status is None:
            self._status = self._probe()
        return self._status

    def _probe(self) -> SandboxStatus:
        if not self.enabled:
            return SandboxStatus(kind="none", available=True, detail="sandbox disabled")
        if os.name != "posix":
            return SandboxStatus(kind="none", available=False, detail="unsupported platform")
        if not self.workspace.is_dir():
            return SandboxStatus(
                kind="none", available=False, detail="workspace root does not exist"
            )
        if sys.platform == "darwin":
            return self._probe_seatbelt()
        bwrap = shutil.which("bwrap")
        if bwrap is None:
            return SandboxStatus(kind="none", available=False, detail="bwrap not found on PATH")
        argv = self._bwrap_argv(bwrap, "true")
        try:
            completed = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_PROBE_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return SandboxStatus(kind="none", available=False, detail=f"bwrap probe failed: {exc}")
        if completed.returncode != 0:
            message = completed.stderr.decode("utf-8", errors="replace").strip()
            detail = f"bwrap probe exited {completed.returncode}"
            if message:
                detail = f"{detail}: {message[:200]}"
            return SandboxStatus(kind="none", available=False, detail=detail)
        return SandboxStatus(kind="bwrap", available=True, detail="bwrap sandbox active")

    def _probe_seatbelt(self) -> SandboxStatus:
        # Untested on this machine: macOS sandbox-exec is not available here.
        executable = shutil.which("sandbox-exec")
        if executable is None:
            return SandboxStatus(
                kind="none", available=False, detail="sandbox-exec not found on PATH"
            )
        argv = self._seatbelt_argv(executable, "true")
        try:
            completed = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_PROBE_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return SandboxStatus(
                kind="none", available=False, detail=f"sandbox-exec probe failed: {exc}"
            )
        if completed.returncode != 0:
            message = completed.stderr.decode("utf-8", errors="replace").strip()
            detail = f"sandbox-exec probe exited {completed.returncode}"
            if message:
                detail = f"{detail}: {message[:200]}"
            return SandboxStatus(kind="none", available=False, detail=detail)
        return SandboxStatus(kind="seatbelt", available=True, detail="seatbelt sandbox active")

    # -- command construction ----------------------------------------------

    @property
    def _bash(self) -> str:
        return shutil.which("bash") or "/bin/bash"

    def wrap(self, command: str) -> list[str]:
        """Return the full argv that runs ``bash -c command`` in the sandbox."""
        status = self.status()
        if not status.available:
            raise SandboxUnavailableError(status.detail)
        if status.kind == "bwrap":
            bwrap = shutil.which("bwrap") or "bwrap"
            return self._bwrap_argv(bwrap, command)
        if status.kind == "seatbelt":
            executable = shutil.which("sandbox-exec") or "sandbox-exec"
            return self._seatbelt_argv(executable, command)
        return [self._bash, "-c", command]

    def _visible_hidden_paths(self) -> list[Path]:
        visible: list[Path] = []
        for path in self.hidden_paths:
            try:
                resolved = path.expanduser().resolve()
            except OSError:
                continue
            if not resolved.exists():
                continue
            if _contains(self.workspace, resolved):
                # Hiding this path would hide the workspace itself.
                continue
            visible.append(resolved)
        return visible

    def _resolver_run_binds(self) -> list[str]:
        target = os.path.realpath("/etc/resolv.conf")
        if not target.startswith("/run/"):
            return []
        folder = os.path.dirname(target)
        if not folder.startswith("/run/") or not os.path.isdir(folder):
            return []
        return ["--ro-bind", folder, folder]

    def _bwrap_argv(self, bwrap: str, command: str) -> list[str]:
        workspace = str(self.workspace)
        argv = [
            bwrap,
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",
            "--tmpfs",
            "/run",
            *self._resolver_run_binds(),
            "--bind",
            workspace,
            workspace,
        ]
        for path in self._visible_hidden_paths():
            if path.is_dir():
                argv.extend(["--tmpfs", str(path)])
            else:
                argv.extend(["--ro-bind", "/dev/null", str(path)])
        argv.extend(["--unshare-pid", "--unshare-ipc", "--die-with-parent", "--new-session"])
        if not self.network:
            argv.append("--unshare-net")
        argv.extend(["--chdir", workspace, self._bash, "-c", command])
        return argv

    def _seatbelt_argv(self, executable: str, command: str) -> list[str]:
        # Untested on this machine: profile mirrors the bwrap write/read rules.
        workspace = str(self.workspace)
        lines = [
            "(version 1)",
            "(deny default)",
            "(allow process*)",
            "(allow sysctl-read)",
            "(allow mach-lookup)",
            "(allow file-read*)",
        ]
        hidden = self._visible_hidden_paths()
        if hidden:
            clauses = " ".join(f'(subpath "{p}")' for p in hidden)
            lines.append(f"(deny file-read* {clauses})")
        lines.append(
            f'(allow file-write* (subpath "{workspace}") (subpath "/private/tmp") '
            '(literal "/dev/null"))'
        )
        lines.append("(allow network*)" if self.network else "(deny network*)")
        profile = " ".join(lines)
        return [executable, "-p", profile, self._bash, "-c", command]

    # -- environment --------------------------------------------------------

    def environment(self, source: Mapping[str, str] | None = None) -> dict[str, str]:
        """Return the environment with secret-like and bus variables removed."""
        env = dict(os.environ if source is None else source)
        for name in list(env):
            if name in _ENV_DROPPED_NAMES:
                del env[name]
                continue
            upper = name.upper()
            if any(marker in upper for marker in _ENV_SECRET_MARKERS):
                del env[name]
        env.setdefault("PATH", os.defpath)
        return env


__all__ = ["LocalSandbox", "SandboxKind", "SandboxStatus", "SandboxUnavailableError"]
