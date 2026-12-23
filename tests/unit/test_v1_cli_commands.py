"""Red-first tests for service-backed v1 CLI adapters using a fake client."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest

import yantra.cli as cli
import yantra.cli_runtime as cli_runtime


class FakeClient:
    def __init__(self) -> None:
        self.closed = False
        self.calls: list[tuple[str, object]] = []
        self.status_result: dict[str, object] = {
            "run_id": str(uuid4()),
            "state": "waiting_for_approval",
            "done": False,
            "cursor": 4,
        }
        self.events_result: dict[str, object] = {
            "events": [],
            "cursor": 0,
            "has_more": False,
        }
        self.resolve_result: dict[str, object] = {
            "decision": {"status": "approved", "approval_id": str(uuid4())}
        }
        self.list_result: dict[str, object] = {"approvals": []}
        self.show_result: dict[str, object] = {}

    async def aclose(self) -> None:
        self.closed = True

    async def create_session(self) -> UUID:
        session_id = uuid4()
        self.calls.append(("create_session", str(session_id)))
        return session_id

    async def start_run(self, session_id: UUID | str, config: object) -> UUID:
        run_id = uuid4()
        self.calls.append(("start_run", (str(session_id), config)))
        return run_id

    async def run_status(self, run_id: UUID | str, session_id: UUID | str) -> dict[str, object]:
        self.calls.append(("run_status", (str(run_id), str(session_id))))
        return self.status_result

    async def cancel_run(self, run_id: UUID | str, session_id: UUID | str) -> dict[str, object]:
        self.calls.append(("cancel_run", (str(run_id), str(session_id))))
        return {"cancelled": True}

    async def events_page(
        self,
        run_id: UUID | str,
        session_id: UUID | str,
        *,
        after_sequence: int = 0,
        limit: int = 256,
    ) -> dict[str, object]:
        self.calls.append(("events_page", (str(run_id), str(session_id), after_sequence, limit)))
        return self.events_result

    async def resolve_approval(
        self,
        approval_id: UUID | str,
        *,
        expected_digest: str,
        decision: str,
    ) -> dict[str, object]:
        self.calls.append(("resolve_approval", (str(approval_id), expected_digest, decision)))
        return self.resolve_result

    async def call(self, method: str, params: object = None) -> dict[str, object]:
        self.calls.append(("call", (method, params)))
        if method == "approvals.list":
            return self.list_result
        if method == "approvals.show":
            return self.show_result
        return {}


@pytest.fixture
def fake_client(monkeypatch) -> FakeClient:
    client = FakeClient()

    async def connect() -> FakeClient:
        return client

    monkeypatch.setattr(cli, "connect_service", connect)
    return client


def test_status_renders_canonical_label(fake_client, capsys) -> None:
    assert cli.run_cli(["status", str(uuid4()), "--session", str(uuid4())]) == 0
    output = capsys.readouterr().out
    assert "waiting approval" in output
    assert fake_client.closed is True


def test_cancel_calls_service_client(fake_client, capsys) -> None:
    run_id = str(uuid4())
    session_id = str(uuid4())
    assert cli.run_cli(["cancel", run_id, "--session", session_id]) == 0
    assert ("cancel_run", (run_id, session_id)) in fake_client.calls
    assert "cancelled" in capsys.readouterr().out.lower()


def test_events_pages_by_cursor_and_redacts_payloads(fake_client, capsys) -> None:
    secret = "event-payload-secret-canary"
    fake_client.events_result = {
        "events": [
            {
                "sequence": 4,
                "event_type": "tool.completed",
                "state": "running",
                "tool_name": "calculator.add",
                "payload": {"api_key": secret},
                "raw_result": {"text": secret},
            },
            {
                "sequence": 5,
                "event_type": "run.completed",
                "state": "outcome_unknown",
            },
        ],
        "cursor": 5,
        "has_more": True,
    }
    run_id = str(uuid4())
    session_id = str(uuid4())
    assert (
        cli.run_cli(
            [
                "events",
                run_id,
                "--session",
                session_id,
                "--after",
                "3",
                "--limit",
                "2",
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert ("events_page", (run_id, session_id, 3, 2)) in fake_client.calls
    assert secret not in output
    assert "sequence=4" in output
    assert "status=running" in output
    assert "status=outcome unknown" in output
    assert "cursor" in output.lower()


def test_run_starts_configured_run(fake_client, capsys) -> None:
    assert (
        cli.run_cli(
            [
                "service-run",
                "--model",
                "offline-demo/calculator",
                "--objective",
                "Calculate 12 + 8",
            ]
        )
        == 0
    )
    start_calls = [payload for name, payload in fake_client.calls if name == "start_run"]
    assert len(start_calls) == 1
    session_id, config = start_calls[0]
    assert isinstance(session_id, str)
    assert isinstance(config, dict)
    assert config["model"] == "offline-demo/calculator"
    assert isinstance(config["session_id"], str)
    output = capsys.readouterr().out
    assert "Run started:" in output
    assert session_id in output


def test_approvals_approve_and_deny_use_expected_digest(fake_client, capsys) -> None:
    approval_id = str(uuid4())
    digest = "a" * 64
    assert cli.run_cli(["approvals", "approve", approval_id, "--digest", digest]) == 0
    assert (
        "resolve_approval",
        (approval_id, digest, "approve"),
    ) in fake_client.calls

    assert cli.run_cli(["approvals", "deny", approval_id, "--digest", digest]) == 0
    assert (
        "resolve_approval",
        (approval_id, digest, "deny"),
    ) in fake_client.calls
    capsys.readouterr()


def test_approvals_list_and_show_redact_preview_payloads(fake_client, capsys) -> None:
    secret = "approval-secret-canary"
    approval_id = str(uuid4())
    fake_client.list_result = {
        "approvals": [
            {
                "approval_id": approval_id,
                "status": "pending",
                "tool_name": "mail.draft",
                "payload": {"token": secret},
            }
        ]
    }
    fake_client.show_result = {
        "approval_id": approval_id,
        "status": "pending",
        "digest": "b" * 64,
        "tool_name": "mail.draft",
        "preview": {
            "summary": "Create a draft",
            "arguments": {"token": secret},
        },
        "raw_payload": {"token": secret},
    }
    assert cli.run_cli(["approvals", "list"]) == 0
    output = capsys.readouterr().out
    assert secret not in output
    assert approval_id in output

    assert cli.run_cli(["approvals", "show", approval_id]) == 0
    output = capsys.readouterr().out
    assert secret not in output
    assert approval_id in output
    assert "Create a draft" in output


def test_events_unknown_outcome_is_labelled(fake_client, capsys) -> None:
    fake_client.events_result = {
        "events": [{"sequence": 1, "event_type": "run.failed", "state": "failed"}],
        "cursor": 1,
    }
    assert cli.run_cli(["events", str(uuid4()), "--session", str(uuid4())]) == 0
    output = capsys.readouterr().out
    assert "outcome unknown" in output


class FakeCapabilityClient(FakeClient):
    """Fake client exposing the optional accounts/remote adapter methods."""

    def __init__(self) -> None:
        super().__init__()
        self.secret = "cli-fake-secret-canary-918273"
        self.connect_result: dict[str, object] = {
            "attempt_id": "attempt-1",
            "provider": "gmail",
            "authorization_url": "https://accounts.google.com/o/oauth2/v2/auth?state=public-state",
            "expires_at": "2026-12-22T12:10:00+00:00",
            "access_token": self.secret,
            "refresh_token": self.secret,
            "code_verifier": self.secret,
        }
        self.reauth_result: dict[str, object] = {
            "attempt_id": "attempt-2",
            "account_id": "acct-1",
            "provider": "google",
            "authorization_url": "https://accounts.google.com/o/oauth2/v2/auth?state=public-state-2",
            "expires_at": "2026-12-22T12:10:00+00:00",
            "client_secret": self.secret,
        }
        self.complete_result: dict[str, object] = {
            "account_id": "acct-1",
            "provider": "google",
            "status": "CONNECTED",
            "alias": "Work",
            "display_email": "owner@example.com",
            "granted_scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
            "local_tool_grants": [],
            "last_verified_at": None,
            "grant_version": 1,
            "refresh_token": self.secret,
            "code_verifier": self.secret,
        }
        self.last_redirect_uri: str | None = None
        self.last_callback_url: str | None = None
        self.accounts: list[dict[str, object]] = [
            {
                "account_id": "acct-1",
                "provider": "google",
                "status": "CONNECTED",
                "alias": "Work",
                "display_email": "owner@example.com",
                "granted_scopes": ["scope.read"],
                "credential_ref": "keyring://yantra-accounts/acct-1",
                "raw_token": self.secret,
            }
        ]
        self.disconnect_result: dict[str, object] = {
            "account_id": "acct-1",
            "disconnected": True,
            "provider_revoked": False,
            "instructions": "Remove app access manually.",
            "refresh_token": self.secret,
        }
        self.pair_result: dict[str, object] = {
            "challenge_id": "challenge-1",
            "channel": "telegram",
            "code": "ABCD2345",
            "expires_at": "2026-12-22T12:10:00+00:00",
            "link_token": self.secret,
        }
        self.bindings: list[dict[str, object]] = [
            {
                "binding_id": "binding-1",
                "channel": "telegram",
                "state": "ACTIVE",
                "user_id": "user-1",
                "allowed_chat_id": "chat-1",
                "granted_remote_scopes": ["remote.read"],
                "secret": self.secret,
            }
        ]
        self.revoke_result: dict[str, object] = {
            "binding_id": "binding-1",
            "state": "REVOKED",
            "revoked": True,
            "token": self.secret,
        }
        self.remote_status_result: dict[str, object] = {
            "binding_id": "binding-1",
            "known": True,
            "state": "ACTIVE",
            "channel": "telegram",
            "online": False,
        }

    async def accounts_list(self) -> dict[str, object]:
        self.calls.append(("accounts_list", None))
        return {"accounts": self.accounts, "secret": self.secret}

    async def accounts_disconnect(self, account_id: str) -> dict[str, object]:
        self.calls.append(("accounts_disconnect", account_id))
        return self.disconnect_result

    async def accounts_begin_connect(
        self, provider: str, *, redirect_uri: str | None = None
    ) -> dict[str, object]:
        self.calls.append(("accounts_begin_connect", provider))
        self.last_redirect_uri = redirect_uri
        return self.connect_result

    async def accounts_reauthorize(
        self, account_id: str, *, redirect_uri: str | None = None
    ) -> dict[str, object]:
        self.calls.append(("accounts_reauthorize", account_id))
        self.last_redirect_uri = redirect_uri
        return self.reauth_result

    async def accounts_complete_connect(
        self, attempt_id: str, callback_url: str
    ) -> dict[str, object]:
        self.calls.append(("accounts_complete_connect", attempt_id))
        self.last_callback_url = callback_url
        return self.complete_result

    async def remote_list(self) -> dict[str, object]:
        self.calls.append(("remote_list", None))
        return {"bindings": self.bindings, "secret": self.secret}

    async def remote_revoke(self, binding_id: str) -> dict[str, object]:
        self.calls.append(("remote_revoke", binding_id))
        return self.revoke_result

    async def remote_status(self, binding_id: str | None = None) -> dict[str, object]:
        self.calls.append(("remote_status", binding_id))
        if binding_id is None:
            return {"bindings": self.bindings, "online": False}
        return self.remote_status_result

    async def remote_begin_pair(self, channel: str) -> dict[str, object]:
        self.calls.append(("remote_begin_pair", channel))
        return self.pair_result


@pytest.fixture
def capability_client(monkeypatch) -> FakeCapabilityClient:
    client = FakeCapabilityClient()

    async def connect() -> FakeCapabilityClient:
        return client

    monkeypatch.setattr(cli, "connect_service", connect)
    return client


def test_connect_commands_use_service_and_hide_secret_fields(
    capability_client, monkeypatch, capsys
) -> None:
    secret = capability_client.secret
    callback_url = (
        "http://127.0.0.1:43210/callback?code=CALLBACK-CODE-CANARY&state=CALLBACK-STATE-CANARY"
    )

    def fake_getpass(prompt: str = "") -> str:
        del prompt
        return callback_url

    monkeypatch.setattr(cli_runtime.getpass, "getpass", fake_getpass)
    assert cli.run_cli(["connect", "gmail", "--manual"]) == 0
    captured = capsys.readouterr()
    assert ("accounts_begin_connect", "gmail") in capability_client.calls
    assert capability_client.last_redirect_uri is not None
    assert capability_client.last_redirect_uri.startswith("http://127.0.0.1:")
    assert ("accounts_complete_connect", "attempt-1") in capability_client.calls
    assert capability_client.last_callback_url == callback_url
    assert "Authorization URL:" in captured.out
    assert "https://accounts.google.com/o/oauth2/v2/auth" in captured.out
    assert "attempt-1" in captured.out
    assert "Account connected: acct-1" in captured.out
    assert "CALLBACK-CODE-CANARY" not in captured.out
    assert "CALLBACK-STATE-CANARY" not in captured.out
    assert secret not in captured.out and secret not in captured.err

    assert cli.run_cli(["connect", "list"]) == 0
    captured = capsys.readouterr()
    assert ("accounts_list", None) in capability_client.calls
    assert "acct-1" in captured.out
    assert "status=CONNECTED" in captured.out
    assert "keyring://" not in captured.out
    assert secret not in captured.out and secret not in captured.err

    assert cli.run_cli(["connect", "disconnect", "acct-1"]) == 0
    captured = capsys.readouterr()
    assert ("accounts_disconnect", "acct-1") in capability_client.calls
    assert "acct-1" in captured.out
    assert "disconnected" in captured.out.lower()
    assert secret not in captured.out and secret not in captured.err

    assert cli.run_cli(["connect", "reauthorize", "acct-1", "--manual"]) == 0
    captured = capsys.readouterr()
    assert ("accounts_reauthorize", "acct-1") in capability_client.calls
    assert ("accounts_complete_connect", "attempt-2") in capability_client.calls
    assert "Authorization URL:" in captured.out
    assert "attempt-2" in captured.out
    assert secret not in captured.out and secret not in captured.err


def test_remote_commands_use_service_and_hide_secret_fields(capability_client, capsys) -> None:
    secret = capability_client.secret
    assert cli.run_cli(["remote", "pair", "telegram"]) == 0
    captured = capsys.readouterr()
    assert ("remote_begin_pair", "telegram") in capability_client.calls
    assert "ABCD2345" in captured.out
    assert "Pairing code:" in captured.out
    assert secret not in captured.out and secret not in captured.err

    assert cli.run_cli(["remote", "list"]) == 0
    captured = capsys.readouterr()
    assert ("remote_list", None) in capability_client.calls
    assert "binding-1" in captured.out
    assert "state=ACTIVE" in captured.out
    assert secret not in captured.out and secret not in captured.err

    assert cli.run_cli(["remote", "status"]) == 0
    captured = capsys.readouterr()
    assert ("remote_status", None) in capability_client.calls
    assert "binding-1" in captured.out
    assert secret not in captured.out and secret not in captured.err

    assert cli.run_cli(["remote", "status", "binding-1"]) == 0
    captured = capsys.readouterr()
    assert ("remote_status", "binding-1") in capability_client.calls
    assert "binding-1" in captured.out
    assert "online=no" in captured.out
    assert secret not in captured.out and secret not in captured.err

    assert cli.run_cli(["remote", "revoke", "binding-1"]) == 0
    captured = capsys.readouterr()
    assert ("remote_revoke", "binding-1") in capability_client.calls
    assert "binding-1" in captured.out
    assert "revoked" in captured.out.lower()
    assert secret not in captured.out and secret not in captured.err


def test_unconfigured_connect_and_remote_fail_clearly_nonzero(monkeypatch, capsys) -> None:
    from yantra.runtime.service.ipc import UnknownMethodError

    class UnconfiguredClient(FakeClient):
        async def accounts_begin_connect(
            self, provider: str, *, redirect_uri: str | None = None
        ) -> dict[str, object]:
            raise UnknownMethodError("accounts capability is not configured for this service")

        async def remote_begin_pair(self, channel: str) -> dict[str, object]:
            raise UnknownMethodError("remote capability is not configured for this service")

    client = UnconfiguredClient()

    async def connect() -> UnconfiguredClient:
        return client

    monkeypatch.setattr(cli, "connect_service", connect)
    assert cli.run_cli(["connect", "gmail"]) == 1
    output = capsys.readouterr().out
    assert "not configured" in output

    assert cli.run_cli(["remote", "pair", "telegram"]) == 1
    output = capsys.readouterr().out
    assert "not configured" in output
    assert client.closed is True


async def test_connect_loopback_listener_completes_without_printing_code_or_state() -> None:
    import asyncio
    import io
    from contextlib import redirect_stdout
    from urllib.parse import urlsplit

    client = FakeCapabilityClient()
    code_canary = "AUTH-CODE-CANARY-918273"
    state_canary = "AUTH-STATE-CANARY-918273"
    buffer = io.StringIO()

    async def driver() -> str:
        for _ in range(500):
            if "Authorization URL:" in buffer.getvalue() and client.last_redirect_uri:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("authorization URL was not printed")
        assert client.last_redirect_uri is not None
        parsed = urlsplit(client.last_redirect_uri)
        assert parsed.hostname == "127.0.0.1"
        assert parsed.port is not None
        reader, writer = await asyncio.open_connection(parsed.hostname, parsed.port)
        request = (
            f"GET {parsed.path}?code={code_canary}&state={state_canary} HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\nConnection: close\r\n\r\n"
        )
        writer.write(request.encode("ascii"))
        await writer.drain()
        response = await reader.read()
        writer.close()
        await writer.wait_closed()
        return response.decode("utf-8", errors="replace")

    with redirect_stdout(buffer):
        task = asyncio.create_task(
            cli_runtime.connect_begin_command(
                client, provider="gmail", callback_timeout_seconds=5.0
            )
        )
        response = await driver()
        result = await task
    output = buffer.getvalue()
    assert result == 0
    assert "close this window" in response
    assert code_canary not in output
    assert state_canary not in output
    assert ("accounts_complete_connect", "attempt-1") in client.calls
    assert client.last_callback_url is not None
    assert f"code={code_canary}" in client.last_callback_url
    assert "Account connected: acct-1" in output


def test_connect_loopback_timeout_exits_nonzero(monkeypatch, capsys) -> None:
    client = FakeCapabilityClient()

    async def connect() -> FakeCapabilityClient:
        return client

    monkeypatch.setattr(cli, "connect_service", connect)
    monkeypatch.setattr(cli_runtime, "_CALLBACK_TIMEOUT_SECONDS", 0.2)
    assert cli.run_cli(["connect", "gmail"]) == 1
    output = capsys.readouterr().out
    assert "timed out" in output.lower()
    assert not any(name == "accounts_complete_connect" for name, _ in client.calls)
    assert client.closed is True


def test_connect_and_remote_subcommands_have_no_secret_flags() -> None:
    import argparse

    parser = cli._build_parser()  # noqa: SLF001
    for command in ("connect", "remote"):
        for action in parser._actions:  # noqa: SLF001
            if isinstance(action, argparse._SubParsersAction) and command in action.choices:  # noqa: SLF001
                subparser = action.choices[command]
                for sub_action in subparser._actions:  # noqa: SLF001
                    if isinstance(sub_action, argparse._SubParsersAction):  # noqa: SLF001
                        for leaf in sub_action.choices.values():
                            names = {
                                name.lower()
                                for leaf_action in leaf._actions  # noqa: SLF001
                                for name in [*leaf_action.option_strings, leaf_action.dest]
                            }
                            assert not any(
                                marker in name
                                for name in names
                                for marker in ("token", "secret", "password", "credential")
                            )
