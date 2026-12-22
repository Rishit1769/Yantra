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
