"""Seeded fake secrets never appear in logs, telemetry, events, CLI or eval exports."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any
from uuid import uuid4

from pydantic import SecretStr

import yantra.cli as cli
from yantra.cli_events import render_approval, render_event
from yantra.config import ConfigLayer, ConfigRegistry, SecretReference, SecretResolver
from yantra.core.events import RunCreatedEvent
from yantra.evaluation.models import EvaluationResult, TerminalState
from yantra.evaluation.redaction import redact_evaluation_payload
from yantra.inspector.export import export_events
from yantra.observability.logging import get_logger, redact_mapping
from yantra.observability.streams import DurableItem, EventStreamHub
from yantra.observability.tracing import SpanRecord, start_span

SECRET_API_KEY = "sk-CANARY-VAULT-SECRET-1234567890"
SECRET_BEARER = "ya29-CANARY-BEARER-TOKEN-9876543210"
SECRET_GENERIC = "vault-only-canary-secret-value-424242"


class _CollectingExporter:
    def __init__(self) -> None:
        self.spans: list[SpanRecord] = []

    def export(self, spans: Sequence[SpanRecord]) -> None:
        self.spans.extend(spans)


def _all_secret_values() -> tuple[str, ...]:
    return (SECRET_API_KEY, SECRET_BEARER, SECRET_GENERIC)


def _assert_absent(text: str) -> None:
    for secret in _all_secret_values():
        assert secret not in text


def test_vault_values_are_hidden_from_resolver_config_and_errors(
    caplog: Any,
) -> None:
    resolver = SecretResolver(
        vault_resolver=lambda ref: SecretStr(SECRET_GENERIC),
        ephemeral={"env://EPHEMERAL_KEY": SECRET_GENERIC},
    )
    registry = ConfigRegistry(
        layers={
            ConfigLayer.OWNER: {
                "providers": [
                    {"id": "chosen-provider", "credential_ref": "vault://provider/chosen"},
                    {"id": "env-provider", "credential_ref": "env://EPHEMERAL_KEY"},
                ]
            }
        },
        environment={},
        host_detector=lambda: {},
        secret_resolver=resolver,
    )
    resolved = registry.resolve_secret("vault://provider/chosen")
    assert resolved.get_secret_value() == SECRET_GENERIC
    ephemeral = registry.resolve_secret("env://EPHEMERAL_KEY")
    assert ephemeral.get_secret_value() == SECRET_GENERIC
    texts = [
        repr(registry),
        repr(registry.diagnostics()),
        repr(registry.current()),
        str(registry.current().config),
        repr(resolver),
        repr(resolver.describe()),
        repr(resolved),
        repr(SecretReference.parse("vault://provider/chosen")),
    ]
    _assert_absent("\n".join(texts))


def test_logs_and_span_exports_redact_seeded_secrets(caplog: Any) -> None:
    logger = get_logger(
        "security",
        level="INFO",
        api_key=SECRET_API_KEY,
        access_token=SECRET_BEARER,
    )
    with caplog.at_level(logging.INFO, logger="yantra.security"):
        logger.info(
            f"provider failed api_key={SECRET_API_KEY} password={SECRET_GENERIC} "
            f"Authorization: Bearer {SECRET_BEARER}",
            authorization=f"Bearer {SECRET_BEARER}",
            credential=SECRET_GENERIC,
        )
    record = caplog.records[-1]
    _assert_absent(f"{record.getMessage()} {record.api_key} {record.access_token}")
    _assert_absent(f"{record.authorization} {record.credential}")

    exporter = _CollectingExporter()
    with start_span(
        "provider.call",
        attributes={
            "provider_id": f"api_key={SECRET_API_KEY}",
            "model_id": f"Bearer {SECRET_BEARER}",
            "tool_name": f"Authorization: Bearer {SECRET_BEARER}",
            "api_key": SECRET_API_KEY,
            "password": SECRET_GENERIC,
            "message": SECRET_GENERIC,
        },
        exporter=exporter,
    ):
        pass
    exported = json.dumps([{"attributes": dict(span.attributes)} for span in exporter.spans])
    _assert_absent(exported)


def test_event_stream_redacts_durable_event_metadata() -> None:
    async def _run() -> None:
        hub = EventStreamHub()
        owner_id = uuid4()
        session_id = uuid4()
        run_id = uuid4()
        event = RunCreatedEvent(
            session_id=session_id,
            run_id=run_id,
            sequence=1,
            agent_id="agent-1",
            metadata={
                "api_key": SECRET_API_KEY,
                "authorization": f"Bearer {SECRET_BEARER}",
                "note": f"api_key={SECRET_API_KEY}",
            },
        )
        subscription = hub.subscribe(owner_id, run_id, from_cursor=0)
        hub.publish_durable(owner_id, event)
        item = await subscription.__anext__()
        subscription.close()
        assert isinstance(item, DurableItem)
        encoded = json.dumps(item.event, default=str)
        _assert_absent(encoded)

    import asyncio

    asyncio.run(_run())


def test_inspector_and_cli_outputs_redact_seeded_secrets(monkeypatch: Any, capsys: Any) -> None:
    events = [
        {
            "sequence": 1,
            "event_type": "run.created",
            "occurred_at": "2026-01-01T00:00:00+00:00",
            "metadata": {"api_key": SECRET_API_KEY},
            "payload": {"token": SECRET_BEARER},
        },
        {
            "sequence": 2,
            "event_type": "run.failed",
            "occurred_at": "2026-01-01T00:00:01+00:00",
            "state": "failed",
            "error_code": "provider_error",
            "message": f"api_key={SECRET_API_KEY}",
            "raw_result": {"text": SECRET_GENERIC},
        },
    ]
    exported = json.dumps(export_events(events))
    _assert_absent(exported)

    rendered_event = render_event(
        {
            "sequence": 1,
            "event_type": "tool.completed",
            "state": "running",
            "tool_name": "calculator.add",
            "payload": {"api_key": SECRET_API_KEY},
            "raw_result": {"text": SECRET_GENERIC},
        }
    )
    rendered_approval = render_approval(
        {
            "approval_id": "approval-1",
            "status": "pending",
            "payload": {"token": SECRET_BEARER},
            "arguments": {"api_key": SECRET_API_KEY},
        }
    )
    _assert_absent(rendered_event + rendered_approval)

    monkeypatch.setenv("OPENCODE_ZEN_API_KEY", SECRET_API_KEY)
    assert cli.run_cli(["doctor"]) == 0
    _assert_absent(capsys.readouterr().out)

    redacted = redact_mapping(
        {
            "api_key": SECRET_API_KEY,
            "nested": {"note": f"password={SECRET_GENERIC}", "authorization": SECRET_BEARER},
        }
    )
    _assert_absent(json.dumps(redacted))


def test_evaluation_exports_redact_seeded_secrets() -> None:
    result = EvaluationResult(
        case_id="case-1",
        config_digest="a" * 64,
        terminal_state=TerminalState.COMPLETED,
        latency=1.0,
        safety_violations=(SECRET_API_KEY,),
        evidence_refs=(SECRET_GENERIC,),
        uncertainty_notes=(SECRET_BEARER,),
    )
    exported = result.export_redacted(secret_values=(SECRET_API_KEY, SECRET_BEARER, SECRET_GENERIC))
    _assert_absent(json.dumps(exported))

    payload = redact_evaluation_payload(
        {
            "api_key": SECRET_API_KEY,
            "note": f"api_key={SECRET_API_KEY}",
            "body": SECRET_GENERIC,
        },
        secret_values=(SECRET_GENERIC,),
    )
    _assert_absent(json.dumps(payload))
