"""Developer-facing command line interface for YANTRA."""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import os
import select
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from yantra._version import __version__

if TYPE_CHECKING:
    from yantra.app.settings import Settings
    from yantra.cli_runtime import ServiceClient

_PROVIDERS = ("ollama", "opencode-zen", "opencode-go")
_CREDENTIAL_ENV = {
    "opencode-zen": "OPENCODE_ZEN_API_KEY",
    "opencode-go": "OPENCODE_GO_API_KEY",
}
_REQUIRED_DISTRIBUTIONS = ("httpcore", "httpx", "pydantic")
_OPTIONAL_EXTRAS = {
    "broker": ("fastapi", "cryptography"),
    "remote": ("websockets", "cryptography"),
    "relay": ("fastapi", "cryptography"),
}
_CONNECT_PROVIDERS = ("gmail", "outlook", "google-calendar", "microsoft-calendar")
_REMOTE_CHANNELS = ("telegram", "discord")
_MODES = ("ask", "auto-edit", "plan", "full")


def __getattr__(name: str) -> object:
    if name == "httpx":
        import httpx

        globals()["httpx"] = httpx
        return httpx
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


async def connect_service(state_dir: Path | None = None) -> ServiceClient:
    """Connect to the local runtime service without importing it at CLI startup."""
    from yantra.cli_runtime import connect_service as _connect_service

    return await _connect_service(state_dir)


def run_smoke_cli(args: Sequence[str]) -> int:
    """Run the developer smoke CLI without importing it at CLI startup."""
    from yantra.devtools.smoke import run_cli as _run_cli

    return _run_cli(list(args))


def run_quickstart() -> int:
    """Run the offline demonstration without importing it at CLI startup."""
    from yantra.devtools.quickstart import run_quickstart as _run_quickstart

    return _run_quickstart()


def _uuid_argument(value: str) -> str:
    try:
        UUID(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a UUID") from exc
    return value


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return parsed


def _positive_int(value: str) -> int:
    parsed = _non_negative_int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be one or greater")
    return parsed


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if not parsed > 0 or parsed == float("inf"):
        raise argparse.ArgumentTypeError("must be a finite positive duration")
    return parsed


def _event_limit(value: str) -> int:
    parsed = _positive_int(value)
    if parsed > 256:
        raise argparse.ArgumentTypeError("must be between 1 and 256")
    return parsed


def _digest_argument(value: str) -> str:
    if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise argparse.ArgumentTypeError("must be a lowercase sha256 hex digest (64 characters)")
    return value


def _add_tui_selection(parser: argparse.ArgumentParser, *, prefix: str = "") -> None:
    parser.add_argument(
        "--workspace",
        dest=f"{prefix}workspace",
        metavar="PATH",
        help="workspace folder (default: current)",
    )
    parser.add_argument("--model", dest=f"{prefix}model", help="provider/model identifier")
    parser.add_argument(
        "--mode", dest=f"{prefix}mode", choices=_MODES, help="approval mode for the session"
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--continue",
        dest=f"{prefix}continue_session",
        action="store_true",
        help="continue the newest saved session for this folder",
    )
    group.add_argument(
        "--resume",
        dest=f"{prefix}resume",
        type=_uuid_argument,
        metavar="ID",
        help="resume a saved session by id",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="yantra",
        description=(
            "YANTRA coding harness. With no command it opens the terminal UI in the current "
            "folder. Use 'yantra run \"objective\"' for a headless one-turn run. Runtime "
            "commands are thin adapters over the local runtime service and never start "
            "background services."
        ),
    )
    parser.add_argument("--version", action="version", version=f"yantra {__version__}")
    _add_tui_selection(parser, prefix="default_")
    commands = parser.add_subparsers(dest="command")

    doctor = commands.add_parser("doctor", help="check the local Python installation and readiness")
    doctor.add_argument(
        "--check-ollama",
        action="store_true",
        help="make a bounded HTTP check to local Ollama at 127.0.0.1:11434",
    )
    commands.add_parser("providers", help="show supported provider configuration (no network)")

    models = commands.add_parser("models", help="show providers or fetch a live model catalog")
    models.add_argument("provider", nargs="?", choices=_PROVIDERS)
    models.add_argument(
        "--live",
        action="store_true",
        help="explicitly request the provider's live catalog (no inference)",
    )

    commands.add_parser("quickstart", help="run the deterministic offline agent demonstration")

    run = commands.add_parser("run", help="run one turn headless in this process")
    run.add_argument(
        "objective",
        nargs="*",
        help="objective for the turn; piped stdin is added to it",
    )
    run.add_argument("--model", help="provider/model identifier")
    run.add_argument("--mode", choices=_MODES, help="approval mode for the turn")
    run.add_argument("--workspace", metavar="PATH", help="workspace folder (default: current)")
    run.add_argument("--resume", type=_uuid_argument, metavar="ID", help="resume a saved session")
    run.add_argument(
        "--json",
        action="store_true",
        help="emit one JSON object per app event on stdout",
    )
    run.add_argument(
        "--yes",
        action="store_true",
        help="approve approval requests during this run",
    )

    service_run = commands.add_parser(
        "service-run", help="start a run through the local runtime service"
    )
    service_run.add_argument("--model", required=True, help="provider/model identifier")
    service_run.add_argument("--objective", required=True, help="task objective for the run")
    service_run.add_argument("--session", type=_uuid_argument, help="existing session UUID")
    service_run.add_argument("--max-steps", type=_positive_int, default=8)
    service_run.add_argument("--max-tool-calls", type=_non_negative_int, default=16)
    service_run.add_argument("--timeout", type=_positive_float, default=300.0, help="seconds")

    status = commands.add_parser("status", help="show one run's status from the runtime service")
    status.add_argument("run_id", type=_uuid_argument)
    status.add_argument("--session", type=_uuid_argument, required=True)

    cancel = commands.add_parser("cancel", help="request cancellation of one run")
    cancel.add_argument("run_id", type=_uuid_argument)
    cancel.add_argument("--session", type=_uuid_argument, required=True)

    events = commands.add_parser("events", help="read redacted events after a durable cursor")
    events.add_argument("run_id", type=_uuid_argument)
    events.add_argument("--session", type=_uuid_argument, required=True)
    events.add_argument("--after", type=_non_negative_int, default=0, dest="after")
    events.add_argument("--limit", type=_event_limit, default=100)

    approvals = commands.add_parser("approvals", help="review and resolve pending approvals")
    approval_commands = approvals.add_subparsers(dest="approval_command", required=True)
    approval_commands.add_parser("list", help="list pending approval previews (redacted)")
    approval_show = approval_commands.add_parser("show", help="show one approval preview")
    approval_show.add_argument("approval_id", type=_uuid_argument)
    for decision in ("approve", "deny"):
        resolve = approval_commands.add_parser(
            decision, help=f"{decision} one approval by exact preview digest"
        )
        resolve.add_argument("approval_id", type=_uuid_argument)
        resolve.add_argument(
            "--digest",
            "--expected-digest",
            dest="digest",
            type=_digest_argument,
            required=True,
            help="exact lowercase sha256 preview digest",
        )

    connect = commands.add_parser("connect", help="manage mail/calendar connector accounts")
    connect_commands = connect.add_subparsers(dest="connect_command", required=True)
    for provider in _CONNECT_PROVIDERS:
        provider_connect = connect_commands.add_parser(
            provider, help=f"connect a {provider} account"
        )
        provider_connect.add_argument(
            "--manual",
            action="store_true",
            help="paste the redirected URL instead of using the loopback callback",
        )
    connect_commands.add_parser("list", help="list connected accounts")
    connect_disconnect = connect_commands.add_parser("disconnect", help="disconnect an account")
    connect_disconnect.add_argument("account")
    connect_reauth = connect_commands.add_parser("reauthorize", help="reauthorize an account")
    connect_reauth.add_argument("account")
    connect_reauth.add_argument(
        "--manual",
        action="store_true",
        help="paste the redirected URL instead of using the loopback callback",
    )

    remote = commands.add_parser("remote", help="manage remote channel pairing (Telegram/Discord)")
    remote_commands = remote.add_subparsers(dest="remote_command", required=True)
    remote_pair = remote_commands.add_parser("pair", help="pair a remote channel")
    remote_pair.add_argument("channel", choices=_REMOTE_CHANNELS)
    remote_commands.add_parser("list", help="list remote bindings")
    remote_revoke = remote_commands.add_parser("revoke", help="revoke a remote binding")
    remote_revoke.add_argument("binding_id")
    remote_status = remote_commands.add_parser("status", help="show remote online state")
    remote_status.add_argument("binding_id", nargs="?")

    tui = commands.add_parser("tui", help="open the terminal UI (line mode with --line)")
    tui.add_argument(
        "--line",
        action="store_true",
        help="use the old line-mode TUI over the local runtime service",
    )
    tui.add_argument("--run-id", type=_uuid_argument)
    tui.add_argument("--session", type=_uuid_argument)
    tui.add_argument("--model")
    tui.add_argument("--account")
    tui.add_argument("--workspace", metavar="PATH")
    tui.add_argument("--mode", choices=_MODES)
    tui_group = tui.add_mutually_exclusive_group()
    tui_group.add_argument(
        "--continue",
        dest="continue_session",
        action="store_true",
        help="continue the newest saved session for this folder",
    )
    tui_group.add_argument(
        "--resume",
        dest="resume",
        type=_uuid_argument,
        metavar="ID",
        help="resume a saved session by id",
    )

    commands.add_parser(
        "init",
        help="write a starter config file (asks for provider, key env var and model)",
    )
    sessions = commands.add_parser("sessions", help="list saved sessions for this workspace")
    sessions.add_argument("--workspace", metavar="PATH", help="workspace folder (default: current)")
    config_command = commands.add_parser(
        "config", help="print merged settings with their source (no secrets)"
    )
    config_command.add_argument(
        "--workspace", metavar="PATH", help="workspace folder (default: current)"
    )

    inspect = commands.add_parser(
        "inspect", help="open the optional authenticated run inspector (loopback by default)"
    )
    inspect.add_argument("session_id", type=_uuid_argument)
    inspect.add_argument("run_id", type=_uuid_argument)
    inspect.add_argument("--host", default="127.0.0.1")
    inspect.add_argument("--port", type=_non_negative_int, default=8765)
    inspect.add_argument("--tls-cert")
    inspect.add_argument("--tls-key")
    return parser


def _distribution_installed(distribution: str) -> bool:
    try:
        importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return False
    return True


def _doctor(*, check_ollama: bool) -> int:
    failures = 0
    python_ok = sys.version_info >= (3, 12)
    python_version = f"{sys.version_info.major}.{sys.version_info.minor}"
    print(f"Python: {'OK' if python_ok else 'FAIL'} ({python_version})")
    if not python_ok:
        print("  YANTRA requires Python 3.12 or newer.")
        failures += 1

    print(f"YANTRA: {__version__}")
    for distribution in _REQUIRED_DISTRIBUTIONS:
        try:
            version = importlib.metadata.version(distribution)
        except importlib.metadata.PackageNotFoundError:
            print(f"Dependency {distribution}: FAIL (not installed)")
            failures += 1
        else:
            print(f"Dependency {distribution}: OK ({version})")
    try:
        keyring_version = importlib.metadata.version("keyring")
    except importlib.metadata.PackageNotFoundError:
        print("Optional dependency keyring: not installed (only needed for keyring:// references)")
    else:
        print(f"Optional dependency keyring: installed ({keyring_version})")

    for provider_id, variable in _CREDENTIAL_ENV.items():
        status = (
            "configured (value hidden)"
            if _environment_credential_present(variable)
            else "not configured"
        )
        print(f"Provider {provider_id} credential: {status}")
    print("Provider ollama: local endpoint; credentials not required")

    if check_ollama:
        import httpx

        try:
            with httpx.Client(
                timeout=httpx.Timeout(0.8, connect=0.5),
                trust_env=False,
                follow_redirects=False,
            ) as client:
                response = client.get("http://127.0.0.1:11434/api/tags")
                response.raise_for_status()
        except httpx.HTTPError:
            print("Ollama: unavailable at 127.0.0.1:11434 (optional)")
        else:
            print("Ollama: responding at 127.0.0.1:11434")
    else:
        print("Ollama: not probed (use --check-ollama for a bounded loopback check)")

    failures += _print_harness_readiness()

    _print_capability_readiness()

    print(
        "Doctor: "
        + ("installation checks passed" if not failures else "installation problems found")
    )
    return int(failures > 0)


def _print_harness_readiness() -> int:
    from yantra.core.errors import ConfigurationError

    try:
        from yantra.app.settings import load_settings

        settings = load_settings(Path.cwd())
    except ConfigurationError as exc:
        print(f"Configuration: FAIL ({exc})")
        return 1
    for warning in settings.warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    if settings.model:
        print(f"Model: {settings.model}")
    else:
        print("Model: not set (run 'yantra init' or pass --model)")

    from yantra.app.providers import provider_status

    print("Provider readiness (environment/keyring presence only; no network):")
    for provider_id, ready, hint in provider_status(settings):
        state = "ready" if ready else "not ready"
        print(f"  {provider_id}: {state} ({hint})")
    try:
        from yantra.tools.local_sandbox import LocalSandbox

        sandbox_status = LocalSandbox(
            Path.cwd(),
            enabled=settings.sandbox.enabled,
            network=settings.sandbox.network,
        ).status()
    except Exception as exc:  # noqa: BLE001
        print(f"Sandbox: unknown ({exc})")
    else:
        state = "available" if sandbox_status.available else "unavailable"
        print(f"Sandbox: {sandbox_status.kind} {state} ({sandbox_status.detail})")
    return 0


def _print_capability_readiness() -> None:
    """Print redacted capability readiness without network or paid inference."""
    print("Capability readiness (offline, redacted):")
    extras: list[str] = []
    for extra, distributions in _OPTIONAL_EXTRAS.items():
        present = all(_distribution_installed(name) for name in distributions)
        extras.append(f"{extra}={'installed' if present else 'not installed'}")
    print("Optional extras: " + ", ".join(extras))
    print(
        "Storage mode: local embedded (default); PostgreSQL is optional and "
        "not required for local execution"
    )
    from yantra.runtime.service.discovery import (
        DiscoveryError,
        default_state_dir,
        read_metadata,
    )

    try:
        metadata = read_metadata(default_state_dir())
    except (DiscoveryError, OSError):
        print("Runtime service: not discovered (no local service metadata; not started by doctor)")
    else:
        print(
            "Runtime service: discovered "
            f"(instance {metadata.instance_id}, protocol {metadata.protocol_version})"
        )


def _environment_credential_present(variable: str) -> bool:
    """Check only whether the configured environment variable is non-empty."""
    return bool(os.environ.get(variable))


def _has_terminal() -> bool:
    for stream in (sys.stdin, sys.stdout):
        try:
            if not stream.isatty():
                return False
        except (OSError, ValueError):
            return False
    return True


def _show_settings_warnings(settings: Settings) -> None:
    for warning in settings.warnings:
        print(f"Warning: {warning}", file=sys.stderr)


def _load_workspace_settings(workspace_arg: str | None) -> tuple[Path, Settings]:
    from yantra.app.settings import load_settings

    workspace = (
        Path(workspace_arg).expanduser().resolve() if workspace_arg else Path.cwd().resolve()
    )
    settings = load_settings(workspace)
    _show_settings_warnings(settings)
    return workspace, settings


def _apply_overrides(settings: Settings, *, model: str | None, mode: str | None) -> Settings:
    updates: dict[str, Any] = {}
    if model:
        updates["model"] = model
    if mode:
        from yantra.app.settings import Mode

        updates["mode"] = Mode(mode)
    if not updates:
        return settings
    return settings.model_copy(update=updates)


_STDIN_WAIT_SECONDS = 3.0


def _stdin_stays_silent() -> bool:
    """Whether stdin is an open pipe that delivers nothing within the wait."""
    try:
        ready, _, _ = select.select([sys.stdin], [], [], _STDIN_WAIT_SECONDS)
    except (OSError, ValueError):
        return False  # Not selectable (a test double or Windows): read it normally.
    return not ready


def _read_piped_stdin(*, optional: bool) -> str:
    try:
        if sys.stdin.isatty():
            return ""
        if optional and _stdin_stays_silent():
            print(
                f"warning: no input arrived on stdin within {_STDIN_WAIT_SECONDS:g}s; "
                "continuing without it (use < /dev/null to skip the wait)",
                file=sys.stderr,
            )
            return ""
        return sys.stdin.read()
    except (OSError, ValueError):
        return ""


def _compose_objective(parts: Sequence[str]) -> str | None:
    objective = " ".join(part for part in parts if part).strip()
    piped = _read_piped_stdin(optional=bool(objective)).strip()
    if piped:
        objective = f"{objective}\n\n{piped}" if objective else piped
    return objective or None


def _run_headless_command(args: argparse.Namespace) -> int:
    from yantra.core.errors import ConfigurationError

    try:
        workspace, settings = _load_workspace_settings(args.workspace)
    except ConfigurationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    settings = _apply_overrides(settings, model=args.model, mode=args.mode)
    objective = _compose_objective(args.objective)
    if objective is None:
        print("Error: run requires an objective argument or piped stdin", file=sys.stderr)
        return 2
    if not workspace.is_dir():
        print(f"Error: workspace is not a directory: {workspace}", file=sys.stderr)
        return 2

    from yantra.app.headless import run_headless

    try:
        return asyncio.run(
            run_headless(
                settings,
                workspace,
                objective,
                resume=args.resume,
                json_output=bool(args.json),
                yes=bool(args.yes),
            )
        )
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 130
    except ConfigurationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


def _run_terminal_ui(
    *,
    workspace_arg: str | None,
    model: str | None,
    mode: str | None,
    continue_session: bool,
    resume: UUID | None,
) -> int:
    if not _has_terminal():
        print(
            "Error: the terminal UI needs a terminal on stdin and stdout. "
            "Use 'yantra run \"objective\"' for a headless one-turn run, "
            "or 'yantra tui --line' for the line-mode TUI.",
            file=sys.stderr,
        )
        return 2

    from yantra.core.errors import ConfigurationError

    try:
        workspace, settings = _load_workspace_settings(workspace_arg)
    except ConfigurationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    settings = _apply_overrides(settings, model=model, mode=mode)
    target = resume
    if target is None and continue_session:
        from yantra.app.transcript import list_sessions

        sessions = list_sessions(workspace)
        if not sessions:
            print(f"Error: no saved sessions for {workspace}", file=sys.stderr)
            return 2
        target = sessions[0].id

    async def _main() -> int:
        try:
            from yantra.app.tui import run_tui
        except ImportError as exc:
            print(f"Error: terminal UI is not available: {exc}", file=sys.stderr)
            return 2
        return await run_tui(settings, workspace, resume=target)

    try:
        return asyncio.run(_main())
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 130
    except ConfigurationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


def _redact_settings(value: Any) -> Any:
    if isinstance(value, dict):
        mapping = cast(dict[object, object], value)
        result: dict[str, Any] = {}
        for key, item in mapping.items():
            name = str(key)
            lowered = name.lower()
            if lowered.endswith("_env"):
                result[name] = item
            elif lowered == "env" and isinstance(item, dict):
                env_mapping = cast(dict[object, object], item)
                result[name] = {str(env_key): "[redacted]" for env_key in env_mapping}
            elif any(
                marker in lowered for marker in ("key", "token", "secret", "password", "credential")
            ):
                result[name] = "[redacted]"
            else:
                result[name] = _redact_settings(item)
        return result
    if isinstance(value, list):
        items = cast(list[object], value)
        return [_redact_settings(item) for item in items]
    return value


def _run_config_command(args: argparse.Namespace) -> int:
    from yantra.core.errors import ConfigurationError

    try:
        _, settings = _load_workspace_settings(args.workspace)
    except ConfigurationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    data = cast(dict[str, Any], _redact_settings(settings.model_dump(mode="json")))
    for key, value in data.items():
        source = settings.sources.get(key, "default")
        rendered = json.dumps(value, ensure_ascii=False, sort_keys=True)
        print(f"{key} = {rendered}  # source: {source}")
    return 0


def _run_sessions_command(args: argparse.Namespace) -> int:
    workspace = (
        Path(args.workspace).expanduser().resolve() if args.workspace else Path.cwd().resolve()
    )
    from yantra.app.transcript import list_sessions

    sessions = list_sessions(workspace)
    if not sessions:
        print(f"No saved sessions for {workspace}.")
        return 0
    for item in sessions:
        model = item.model or "-"
        print(f"{item.id}  {item.updated.isoformat()}  {model}  {item.title}")
    return 0


def _run_init_command() -> int:
    from yantra.app.setup import run_init

    return run_init()


def _run_line_tui(args: argparse.Namespace) -> int:
    if (args.run_id is None) != (args.session is None):
        print("Error: --run-id and --session must be provided together")
        return 2

    from yantra.cli_runtime import CliServiceError

    async def _main() -> int:
        try:
            client = await connect_service()
        except CliServiceError as exc:
            print(f"Error: {exc.message}")
            return 1
        try:
            from yantra.tui.app import LineTui

            tui = LineTui(
                client,
                run_id=args.run_id,
                session_id=args.session,
                model=args.model,
                account=args.account,
            )
            return await tui.run()
        finally:
            await client.aclose()

    return asyncio.run(_main())


def run_cli(argv: Sequence[str] | None = None) -> int:
    """Run the public developer CLI and return its process status."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        return _run_terminal_ui(
            workspace_arg=args.default_workspace,
            model=args.default_model,
            mode=args.default_mode,
            continue_session=bool(args.default_continue_session),
            resume=UUID(args.default_resume) if args.default_resume else None,
        )
    if args.command == "doctor":
        return _doctor(check_ollama=args.check_ollama)
    if args.command == "providers":
        return run_smoke_cli(["providers"])
    if args.command == "models":
        if args.live:
            if args.provider is None:
                parser.error("models --live requires a provider")
            return run_smoke_cli(["models", args.provider])
        if args.provider is not None:
            print(f"No network request made. Re-run with --live to query {args.provider}.")
        else:
            print("Model discovery is live and opt-in. Available providers:")
            for provider in _PROVIDERS:
                print(f"- {provider}")
            print("Use: yantra models PROVIDER --live")
        return 0
    if args.command == "quickstart":
        return run_quickstart()
    if args.command == "run":
        return _run_headless_command(args)
    if args.command == "service-run":
        from yantra.cli_runtime import run_async_operation, run_command

        return run_async_operation(
            connect_service,
            lambda client: run_command(
                client,
                model=args.model,
                objective=args.objective,
                session_id=args.session,
                max_steps=args.max_steps,
                max_tool_calls=args.max_tool_calls,
                timeout_seconds=args.timeout,
            ),
        )
    if args.command == "status":
        from yantra.cli_runtime import run_async_operation, status_command

        return run_async_operation(
            connect_service,
            lambda client: status_command(client, run_id=args.run_id, session_id=args.session),
        )
    if args.command == "cancel":
        from yantra.cli_runtime import cancel_command, run_async_operation

        return run_async_operation(
            connect_service,
            lambda client: cancel_command(client, run_id=args.run_id, session_id=args.session),
        )
    if args.command == "events":
        from yantra.cli_runtime import events_command, run_async_operation

        return run_async_operation(
            connect_service,
            lambda client: events_command(
                client,
                run_id=args.run_id,
                session_id=args.session,
                after=args.after,
                limit=args.limit,
            ),
        )
    if args.command == "approvals":
        from yantra.cli_runtime import (
            approvals_list_command,
            approvals_resolve_command,
            approvals_show_command,
            run_async_operation,
        )

        if args.approval_command == "list":
            return run_async_operation(connect_service, approvals_list_command)
        if args.approval_command == "show":
            return run_async_operation(
                connect_service,
                lambda client: approvals_show_command(client, approval_id=args.approval_id),
            )
        decision = args.approval_command
        return run_async_operation(
            connect_service,
            lambda client: approvals_resolve_command(
                client,
                approval_id=args.approval_id,
                digest=args.digest,
                decision=decision,
            ),
        )
    if args.command == "connect":
        from yantra.cli_runtime import (
            connect_begin_command,
            connect_disconnect_command,
            connect_list_command,
            connect_reauthorize_command,
            run_async_operation,
        )

        if args.connect_command in _CONNECT_PROVIDERS:
            provider = args.connect_command
            manual = bool(args.manual)
            return run_async_operation(
                connect_service,
                lambda client: connect_begin_command(client, provider=provider, manual=manual),
            )
        if args.connect_command == "list":
            return run_async_operation(connect_service, connect_list_command)
        if args.connect_command == "disconnect":
            account = args.account
            return run_async_operation(
                connect_service,
                lambda client: connect_disconnect_command(client, account_id=account),
            )
        account = args.account
        manual = bool(args.manual)
        return run_async_operation(
            connect_service,
            lambda client: connect_reauthorize_command(client, account_id=account, manual=manual),
        )
    if args.command == "remote":
        from yantra.cli_runtime import (
            remote_list_command,
            remote_pair_command,
            remote_revoke_command,
            remote_status_command,
            run_async_operation,
        )

        if args.remote_command == "pair":
            channel = args.channel
            return run_async_operation(
                connect_service,
                lambda client: remote_pair_command(client, channel=channel),
            )
        if args.remote_command == "list":
            return run_async_operation(connect_service, remote_list_command)
        if args.remote_command == "revoke":
            binding_id = args.binding_id
            return run_async_operation(
                connect_service,
                lambda client: remote_revoke_command(client, binding_id=binding_id),
            )
        binding = args.binding_id
        return run_async_operation(
            connect_service,
            lambda client: remote_status_command(client, binding_id=binding),
        )
    if args.command == "tui":
        if args.line:
            return _run_line_tui(args)
        if args.run_id is not None or args.session is not None or args.account is not None:
            print(
                "Error: --run-id, --session and --account require --line",
                file=sys.stderr,
            )
            return 2
        return _run_terminal_ui(
            workspace_arg=args.workspace,
            model=args.model,
            mode=args.mode,
            continue_session=bool(args.continue_session),
            resume=UUID(args.resume) if args.resume else None,
        )
    if args.command == "init":
        return _run_init_command()
    if args.command == "sessions":
        return _run_sessions_command(args)
    if args.command == "config":
        return _run_config_command(args)
    if args.command == "inspect":
        from yantra.inspector.server import run_inspect_command

        return run_inspect_command(
            connect_service,
            session_id=args.session_id,
            run_id=args.run_id,
            host=args.host,
            port=args.port,
            tls_cert=args.tls_cert,
            tls_key=args.tls_key,
        )
    parser.error("unknown command")
    return 2


def main() -> None:
    """Console-script entry point."""
    raise SystemExit(run_cli())
