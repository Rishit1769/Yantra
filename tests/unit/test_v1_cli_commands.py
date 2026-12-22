"""Red-first tests for service-backed v1 CLI adapters using a fake client."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest

import yantra.cli as cli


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
                "run",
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

    async def accounts_begin_connect(self, provider: str) -> dict[str, object]:
        self.calls.append(("accounts_begin_connect", provider))
        return self.connect_result

    async def accounts_reauthorize(self, account_id: str) -> dict[str, object]:
        self.calls.append(("accounts_reauthorize", account_id))
        return self.reauth_result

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


def test_connect_commands_use_service_and_hide_secret_fields(capability_client, capsys) -> None:
    secret = capability_client.secret
    assert cli.run_cli(["connect", "gmail"]) == 0
    captured = capsys.readouterr()
    assert ("accounts_begin_connect", "gmail") in capability_client.calls
    assert "Authorization URL:" in captured.out
    assert "https://accounts.google.com/o/oauth2/v2/auth" in captured.out
    assert "attempt-1" in captured.out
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

    assert cli.run_cli(["connect", "reauthorize", "acct-1"]) == 0
    captured = capsys.readouterr()
    assert ("accounts_reauthorize", "acct-1") in capability_client.calls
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
        async def accounts_begin_connect(self, provider: str) -> dict[str, object]:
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
