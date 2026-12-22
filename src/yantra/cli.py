"""Developer-facing command line interface for YANTRA."""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import os
import sys
from collections.abc import Sequence
from uuid import UUID

import httpx

from yantra import __version__
from yantra.cli_runtime import (
    CliServiceError,
    ServiceClient,
    approvals_list_command,
    approvals_resolve_command,
    approvals_show_command,
    cancel_command,
    connect_begin_command,
    connect_disconnect_command,
    connect_list_command,
    connect_reauthorize_command,
    connect_service,
    events_command,
    remote_list_command,
    remote_pair_command,
    remote_revoke_command,
    remote_status_command,
    run_async_operation,
    run_command,
    status_command,
)
from yantra.devtools.quickstart import run_quickstart
from yantra.devtools.smoke import run_cli as run_smoke_cli
from yantra.runtime.service.discovery import (
    DiscoveryError,
    default_state_dir,
    read_metadata,
)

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


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="yantra",
        description=(
            "Install, inspect, and try YANTRA locally. Model discovery is offline by default; "
            "the quickstart never contacts a provider. Runtime commands are thin adapters over "
            "the local runtime service and never start background services."
        ),
    )
    parser.add_argument("--version", action="version", version=f"yantra {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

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

    run = commands.add_parser("run", help="start a run through the local runtime service")
    run.add_argument("--model", required=True, help="provider/model identifier")
    run.add_argument("--objective", required=True, help="task objective for the run")
    run.add_argument("--session", type=_uuid_argument, help="existing session UUID")
    run.add_argument("--max-steps", type=_positive_int, default=8)
    run.add_argument("--max-tool-calls", type=_non_negative_int, default=16)
    run.add_argument("--timeout", type=_positive_float, default=300.0, help="seconds")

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

    tui = commands.add_parser("tui", help="open the line-mode terminal interface")
    tui.add_argument("--run-id", type=_uuid_argument)
    tui.add_argument("--session", type=_uuid_argument)
    tui.add_argument("--model")
    tui.add_argument("--account")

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

    _print_capability_readiness()

    print(
        "Doctor: "
        + ("installation checks passed" if not failures else "installation problems found")
    )
    return int(failures > 0)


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


def _run_tui(args: argparse.Namespace) -> int:
    if (args.run_id is None) != (args.session is None):
        print("Error: --run-id and --session must be provided together")
        return 2

    async def _main() -> int:
        try:
            client: ServiceClient = await connect_service()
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
        return run_async_operation(
            connect_service,
            lambda client: status_command(client, run_id=args.run_id, session_id=args.session),
        )
    if args.command == "cancel":
        return run_async_operation(
            connect_service,
            lambda client: cancel_command(client, run_id=args.run_id, session_id=args.session),
        )
    if args.command == "events":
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
    if args.command == "tui":
        return _run_tui(args)
    parser.error("unknown command")
    return 2


def main() -> None:
    """Console-script entry point."""
    raise SystemExit(run_cli())
