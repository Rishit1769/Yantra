"""Red-first tests for the stdlib line-mode v1 TUI."""

from __future__ import annotations

import asyncio
import io
from uuid import UUID, uuid4

from yantra.runtime.service.ipc import ServiceConnectionError
from yantra.tui.app import LineTui


class FakeTuiClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.status_result: dict[str, object] = {
            "run_id": str(uuid4()),
            "state": "outcome_unknown",
            "done": True,
            "cursor": 2,
        }
        self.pages: list[dict[str, object] | Exception] = []
        self.approvals: dict[str, object] = {"approvals": []}
        self.approval_detail: dict[str, object] = {}
        self.resolve_result: dict[str, object] = {"decision": {"status": "approved"}}

    async def aclose(self) -> None:
        return None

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
        if not self.pages:
            return {"events": [], "cursor": after_sequence, "has_more": False}
        next_item = self.pages.pop(0)
        if isinstance(next_item, Exception):
            raise next_item
        return next_item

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
            return self.approvals
        if method == "approvals.show":
            return self.approval_detail
        return {}


def _run_tui(tui: LineTui, script: str) -> str:
    output = io.StringIO()
    tui._output = output  # noqa: SLF001
    tui._input = io.StringIO(script)  # noqa: SLF001
    asyncio.run(tui.run())
    return output.getvalue()


def test_header_shows_active_context() -> None:
    client = FakeTuiClient()
    run_id = uuid4()
    session_id = uuid4()
    tui = LineTui(
        client,
        run_id=run_id,
        session_id=session_id,
        model="offline-demo/calculator",
        account="work@example.test",
        host="local runtime service",
        storage_mode="local embedded",
        input_stream=io.StringIO("quit\n"),
        output_stream=io.StringIO(),
    )
    output = _run_tui(tui, "quit\n")
    assert "Model: offline-demo/calculator" in output
    assert "Account: work@example.test" in output
    assert f"Session: {session_id}" in output
    assert "Host: local runtime service" in output
    assert "Storage mode: local embedded" in output


def test_status_labels_unknown_outcome_and_waiting_approval() -> None:
    client = FakeTuiClient()
    run_id = uuid4()
    session_id = uuid4()
    tui = LineTui(
        client,
        run_id=run_id,
        session_id=session_id,
        input_stream=io.StringIO("status\nquit\n"),
        output_stream=io.StringIO(),
    )
    output = _run_tui(tui, "status\nquit\n")
    assert "outcome unknown" in output

    client.status_result = {"state": "waiting_for_approval", "done": False, "cursor": 1}
    output = _run_tui(tui, "status\nquit\n")
    assert "waiting approval" in output


def test_events_reconnect_dedup_by_cursor_and_redaction() -> None:
    client = FakeTuiClient()
    secret = "tui-secret-canary"
    client.pages = [
        ServiceConnectionError("connection lost"),
        {
            "events": [
                {
                    "sequence": 1,
                    "event_type": "run.started",
                    "state": "running",
                    "payload": {"api_key": secret},
                },
                {"sequence": 2, "event_type": "token.delta", "payload": {"text": secret}},
            ],
            "cursor": 2,
            "has_more": True,
        },
        {
            "events": [
                {"sequence": 2, "event_type": "run.started", "state": "running"},
                {
                    "sequence": 3,
                    "event_type": "run.completed",
                    "state": "outcome_unknown",
                    "raw_result": secret,
                },
            ],
            "cursor": 3,
            "has_more": False,
        },
    ]
    tui = LineTui(
        client,
        run_id=uuid4(),
        session_id=uuid4(),
        input_stream=io.StringIO("events\nevents\nquit\n"),
        output_stream=io.StringIO(),
    )
    output = _run_tui(tui, "events\nevents\nquit\n")
    assert secret not in output
    assert "reconnect" in output.lower()
    assert output.count("[1]") == 1
    assert output.count("[2]") == 1
    assert output.count("[3]") == 1
    assert "stream delta (not completion)" in output
    assert "status=outcome unknown" in output
    page_calls = [payload for name, payload in client.calls if name == "events_page"]
    assert page_calls[0] == (str(tui.run_id), str(tui.session_id), 0, 100)
    assert page_calls[-1][2] == 2


def test_approval_preview_and_approve_deny_require_explicit_digest() -> None:
    client = FakeTuiClient()
    approval_id = str(uuid4())
    digest = "c" * 64
    secret = "approval-tui-secret"
    client.approvals = {
        "approvals": [
            {
                "approval_id": approval_id,
                "status": "pending",
                "payload": {"token": secret},
            }
        ]
    }
    client.approval_detail = {
        "approval_id": approval_id,
        "status": "pending",
        "digest": digest,
        "preview": {"summary": "Send draft", "arguments": {"token": secret}},
    }
    script = (
        "approvals\n"
        f"show {approval_id}\n"
        f"approve {approval_id}\n"
        f"approve {approval_id} {digest}\n"
        f"deny {approval_id} {digest}\n"
        "quit\n"
    )
    tui = LineTui(
        client,
        run_id=uuid4(),
        session_id=uuid4(),
        input_stream=io.StringIO(script),
        output_stream=io.StringIO(),
    )
    output = _run_tui(tui, script)
    assert secret not in output
    assert "Send draft" in output
    resolves = [payload for name, payload in client.calls if name == "resolve_approval"]
    assert resolves == [
        (approval_id, digest, "approve"),
        (approval_id, digest, "deny"),
    ]


def test_cancel_invokes_client_and_labels_result() -> None:
    client = FakeTuiClient()
    tui = LineTui(
        client,
        run_id=uuid4(),
        session_id=uuid4(),
        input_stream=io.StringIO("cancel\nquit\n"),
        output_stream=io.StringIO(),
    )
    output = _run_tui(tui, "cancel\nquit\n")
    assert any(name == "cancel_run" for name, _ in client.calls)
    assert "cancelled" in output.lower()
