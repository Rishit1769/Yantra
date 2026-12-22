"""Red-first tests for the toolkit-neutral v1 desktop client core and benchmark."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

from yantra.cli_events import status_label
from yantra.desktop import DesktopClient, DesktopServiceError, EventInspector
from yantra.runtime.service.ipc import ServiceConnectionError

_SECRET = "desktop-secret-canary-9f3a"
_DIGEST = "a" * 64


class FakeDesktopClient:
    """Structural stand-in for RuntimeServiceClient covering only client calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.status_result: dict[str, object] = {
            "state": "waiting_for_approval",
            "done": False,
            "cursor": 4,
        }
        self.cancel_result: dict[str, object] = {"cancelled": True}
        self.accounts: dict[str, object] = {"accounts": []}
        self.account_detail: dict[str, object] = {}
        self.bindings: dict[str, object] = {"bindings": []}
        self.remote_status_result: dict[str, object] = {
            "bindings": [],
            "online": False,
        }
        self.approvals: dict[str, object] = {"approvals": []}
        self.approval_detail: dict[str, object] = {}
        self.resolve_result: dict[str, object] = {"decision": {"status": "approved"}}
        self.pages: list[dict[str, object] | Exception] = []
        self.closed = False

    async def aclose(self) -> None:
        self.calls.append(("aclose", None))
        self.closed = True

    async def shutdown(self) -> None:
        self.calls.append(("shutdown", None))
        raise AssertionError("desktop detach must never stop the host service")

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
        return self.cancel_result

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
        item = self.pages.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def resolve_approval(
        self,
        approval_id: UUID | str,
        *,
        expected_digest: str,
        decision: str,
    ) -> dict[str, object]:
        self.calls.append(("resolve_approval", (str(approval_id), expected_digest, decision)))
        return self.resolve_result

    async def call(self, method: str, params: dict[str, object] | None = None) -> dict[str, object]:
        self.calls.append(("call", (method, params)))
        if method == "approvals.list":
            return self.approvals
        if method == "approvals.show":
            return self.approval_detail
        return {}

    async def accounts_list(self) -> dict[str, object]:
        self.calls.append(("accounts_list", None))
        return self.accounts

    async def accounts_disconnect(self, account_id: str) -> dict[str, object]:
        self.calls.append(("accounts_disconnect", account_id))
        return {
            "account_id": account_id,
            "disconnected": True,
            "provider_revoked": False,
            "instructions": "remove app access manually",
            "secret_token": _SECRET,
        }

    async def accounts_begin_connect(
        self, provider: str, *, redirect_uri: str | None = None
    ) -> dict[str, object]:
        self.calls.append(("accounts_begin_connect", (provider, redirect_uri)))
        return {
            "attempt_id": "attempt-1",
            "authorization_url": "https://provider.example/auth?state=public",
            "expires_at": "2027-01-01T00:00:00Z",
            "verifier": _SECRET,
        }

    async def accounts_reauthorize(
        self, account_id: str, *, redirect_uri: str | None = None
    ) -> dict[str, object]:
        self.calls.append(("accounts_reauthorize", (account_id, redirect_uri)))
        return {
            "attempt_id": "attempt-2",
            "authorization_url": "https://provider.example/auth?state=public",
        }

    async def accounts_complete_connect(
        self, attempt_id: str, callback_url: str
    ) -> dict[str, object]:
        self.calls.append(("accounts_complete_connect", (attempt_id, callback_url)))
        return {
            "account_id": "acct-1",
            "provider": "gmail",
            "status": "connected",
            "alias": "work",
            "display_email": "work@example.test",
            "refresh_token": _SECRET,
        }

    async def remote_list(self) -> dict[str, object]:
        self.calls.append(("remote_list", None))
        return self.bindings

    async def remote_revoke(self, binding_id: str) -> dict[str, object]:
        self.calls.append(("remote_revoke", binding_id))
        return {"binding_id": binding_id, "revoked": True, "state": "revoked"}

    async def remote_status(self, binding_id: str | None = None) -> dict[str, object]:
        self.calls.append(("remote_status", binding_id))
        if binding_id is None:
            return self.remote_status_result
        return {
            "binding_id": binding_id,
            "channel": "telegram",
            "state": "active",
            "known": True,
            "online": True,
        }

    async def remote_begin_pair(self, channel: str) -> dict[str, object]:
        self.calls.append(("remote_begin_pair", channel))
        return {
            "challenge_id": "challenge-1",
            "code": "AB12CD",
            "expires_at": "2027-01-01T00:05:00Z",
        }


def test_status_labels_cover_all_canonical_states() -> None:
    expected = {
        "queued": "queued",
        "running": "running",
        "waiting_approval": "waiting approval",
        "completed": "completed",
        "partial": "partial",
        "cancelled": "cancelled",
        "outcome_unknown": "outcome unknown",
    }
    for raw, label in expected.items():
        assert status_label(raw) == label
    client = FakeDesktopClient()
    desktop = DesktopClient(client, model="offline-demo/calculator")
    assert desktop.setup_status().model == "offline-demo/calculator"


def test_setup_status_sessions_and_task_flow() -> None:
    async def scenario() -> None:
        client = FakeDesktopClient()
        desktop = DesktopClient(
            client,
            model="offline-demo/calculator",
            account="work@example.test",
            host="local runtime service",
            storage_mode="local embedded",
        )
        setup = desktop.setup_status()
        assert setup.model == "offline-demo/calculator"
        assert setup.account == "work@example.test"
        assert setup.session is None
        assert setup.host == "local runtime service"
        assert setup.storage_mode == "local embedded"

        session = await desktop.create_session()
        assert desktop.list_sessions() == (session,)
        task = await desktop.start_task("review repository")
        assert task.label == "queued"
        assert task.state == "queued"
        starts = [payload for name, payload in client.calls if name == "start_run"]
        assert len(starts) == 1
        session_text, config = starts[0]
        assert isinstance(session_text, str)
        assert isinstance(config, dict)
        assert config["model"] == "offline-demo/calculator"
        assert desktop.setup_status().session == session.session_id

        refreshed = await desktop.refresh_task(task.run_id)
        assert refreshed.label == "waiting approval"
        assert refreshed.done is False
        assert refreshed.cursor == 4

        cancelled = await desktop.cancel_task()
        assert cancelled.label == "cancelled"
        assert cancelled.state == "cancelled"

        client.cancel_result = {"cancelled": False}
        unknown = await desktop.cancel_task()
        assert unknown.label == "outcome unknown"
        assert unknown.state == "outcome_unknown"

    asyncio.run(scenario())


def test_approval_view_preview_redaction_and_deny_on_ambiguity() -> None:
    async def scenario() -> None:
        client = FakeDesktopClient()
        approval_id = str(uuid4())
        client.approval_detail = {
            "approval_id": approval_id,
            "status": "pending",
            "digest": _DIGEST,
            "preview": {"summary": "Send draft", "arguments": {"token": _SECRET}},
            "raw_payload": _SECRET,
        }
        desktop = DesktopClient(client)
        view = await desktop.show_approval(approval_id)
        assert view.approval_id == approval_id
        assert view.digest == _DIGEST
        assert "Send draft" in view.rendered
        assert _SECRET not in view.rendered

        refused = await desktop.resolve_approval(approval_id, digest=None, decision="approve")
        assert refused.submitted is False
        assert refused.decision == "deny"
        assert not any(name == "resolve_approval" for name, _ in client.calls)

        bad_digest = await desktop.resolve_approval(
            approval_id, digest="not-a-digest", decision="approve"
        )
        assert bad_digest.submitted is False
        assert not any(name == "resolve_approval" for name, _ in client.calls)

        mismatch = await desktop.resolve_approval(
            approval_id, digest="b" * 64, decision="approve", preview_digest=_DIGEST
        )
        assert mismatch.submitted is False
        assert not any(name == "resolve_approval" for name, _ in client.calls)

        ambiguous = await desktop.resolve_approval(
            approval_id, digest=_DIGEST, decision="approved maybe", preview_digest=_DIGEST
        )
        assert ambiguous.submitted is True
        assert ambiguous.decision == "deny"

        approved = await desktop.resolve_approval(
            approval_id, digest=_DIGEST, decision="approve", preview_digest=_DIGEST
        )
        assert approved.submitted is True
        assert approved.decision == "approve"
        resolves = [payload for name, payload in client.calls if name == "resolve_approval"]
        assert resolves == [
            (approval_id, _DIGEST, "deny"),
            (approval_id, _DIGEST, "approve"),
        ]

    asyncio.run(scenario())


def test_connect_and_remote_actions_reuse_client_methods_and_redact() -> None:
    async def scenario() -> None:
        client = FakeDesktopClient()
        client.accounts = {
            "accounts": [
                {
                    "account_id": "acct-1",
                    "provider": "gmail",
                    "status": "connected",
                    "alias": "work",
                    "display_email": "work@example.test",
                    "refresh_token": _SECRET,
                }
            ]
        }
        client.bindings = {
            "bindings": [
                {
                    "binding_id": "bind-1",
                    "channel": "telegram",
                    "state": "active",
                    "token": _SECRET,
                }
            ]
        }
        desktop = DesktopClient(client)
        accounts = await desktop.list_accounts()
        assert len(accounts) == 1
        assert accounts[0].display_email == "work@example.test"
        assert _SECRET not in repr(accounts)

        started = await desktop.begin_connect("gmail", redirect_uri="http://127.0.0.1:4321/cb")
        assert started.attempt_id == "attempt-1"
        assert _SECRET not in repr(started)

        connected = await desktop.complete_connect("attempt-1", "http://127.0.0.1:4321/cb?code=x")
        assert connected.account_id == "acct-1"
        assert _SECRET not in repr(connected)

        reauth = await desktop.reauthorize_account("acct-1")
        assert reauth.attempt_id == "attempt-2"

        disconnected = await desktop.disconnect_account("acct-1")
        assert disconnected.disconnected is True
        assert disconnected.provider_revoked is False
        assert _SECRET not in repr(disconnected)

        bindings = await desktop.list_remote_bindings()
        assert bindings[0].binding_id == "bind-1"
        assert _SECRET not in repr(bindings)

        pairing = await desktop.pair_remote("telegram")
        assert pairing.code == "AB12CD"
        status = await desktop.remote_status("bind-1")
        assert status.online is True
        revoked = await desktop.revoke_remote("bind-1")
        assert revoked.revoked is True

        names = [name for name, _ in client.calls]
        assert "accounts_list" in names
        assert "accounts_begin_connect" in names
        assert "accounts_complete_connect" in names
        assert "accounts_reauthorize" in names
        assert "accounts_disconnect" in names
        assert "remote_list" in names
        assert "remote_begin_pair" in names
        assert "remote_status" in names
        assert "remote_revoke" in names

    asyncio.run(scenario())


def test_event_inspector_reconnects_dedups_and_redacts() -> None:
    async def scenario() -> None:
        first = FakeDesktopClient()
        second = FakeDesktopClient()
        first.pages = [ServiceConnectionError("connection lost")]
        second.pages = [
            {
                "events": [
                    {
                        "sequence": 1,
                        "event_type": "run.started",
                        "state": "running",
                        "payload": {"api_key": _SECRET},
                    },
                    {"sequence": 2, "event_type": "token.delta", "payload": {"text": _SECRET}},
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
                        "raw_result": _SECRET,
                    },
                ],
                "cursor": 3,
                "has_more": False,
            },
        ]
        clients = iter([second])

        async def reconnect() -> FakeDesktopClient:
            return next(clients)

        inspector = EventInspector(first, reconnect=reconnect, page_limit=50)
        inspector.attach(str(uuid4()), str(uuid4()))

        page_one = await inspector.poll()
        assert page_one.reconnected is True
        assert [entry.sequence for entry in page_one.entries] == [1, 2]
        texts = "\n".join(entry.text for entry in page_one.entries)
        assert _SECRET not in texts
        assert "stream delta (not completion)" in texts
        assert inspector.cursor == 2
        assert inspector.seen_sequences == frozenset({1, 2})

        page_two = await inspector.poll()
        assert [entry.sequence for entry in page_two.entries] == [3]
        page_text = page_two.entries[0].text
        assert "status=outcome unknown" in page_text
        assert _SECRET not in page_text
        assert inspector.cursor == 3
        page_calls = [payload for name, payload in second.calls if name == "events_page"]
        assert [call[2] for call in page_calls] == [0, 2]

    asyncio.run(scenario())


def test_detach_does_not_stop_host_service_and_blocks_further_use() -> None:
    async def scenario() -> None:
        client = FakeDesktopClient()
        desktop = DesktopClient(client)
        await desktop.detach()
        assert client.closed is True
        assert desktop.attached is False
        assert [name for name, _ in client.calls] == ["aclose"]
        await desktop.detach()
        assert [name for name, _ in client.calls] == ["aclose"]
        try:
            await desktop.create_session()
        except DesktopServiceError:
            pass
        else:  # pragma: no cover - defensive assertion
            raise AssertionError("detached client should reject further operations")
        assert "shutdown" not in [name for name, _ in client.calls]

    asyncio.run(scenario())


def test_desktop_core_is_toolkit_neutral_and_core_does_not_import_desktop() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    desktop_dir = repo_root / "src" / "yantra" / "desktop"
    forbidden_gui = ("tkinter", "PyQt", "PySide", "webview", "wx", "kivy", "gi.repository")
    for path in desktop_dir.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for token in forbidden_gui:
            assert token not in text, f"{path} references GUI toolkit {token}"
    src_dir = repo_root / "src" / "yantra"
    for path in src_dir.rglob("*.py"):
        if desktop_dir in path.parents:
            continue
        text = path.read_text(encoding="utf-8")
        assert "yantra.desktop" not in text, f"core module {path} imports yantra.desktop"


def test_benchmark_self_test_produces_expected_json() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "scripts" / "desktop_toolkit_benchmark.py"
    completed = subprocess.run(
        [sys.executable, str(script), "--self-test"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    for key in ("schema_version", "candidate", "startup", "memory", "bundle", "environment"):
        assert key in report
    assert report["schema_version"] == 1
    assert report["startup"]["cold_seconds"] is not None
    assert report["startup"]["warm_seconds"] is not None
    assert report["memory"]["idle"]["sample_count"] >= 1
    assert report["memory"]["idle"]["peak_bytes"] is not None
    assert report["bundle"]["size_bytes"] is not None
    assert report["bundle"]["size_bytes"] > 0
    assert isinstance(report["claims"], str)
    assert "no" in report["claims"].lower()
