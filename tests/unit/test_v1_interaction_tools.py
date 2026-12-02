"""Red-first tests for registered controller-backed observation tools.

Every backend in this suite is a fixture. The tests prove the registration and
tool contract only: no browser, desktop driver, screen, app, subprocess or
external write is touched. A normal engine run delivers bounded text through an
exact admitted target; every other case fails closed before text is exposed.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import pytest

from yantra.core.contracts import ProviderCapabilities
from yantra.core.errors import ToolValidationError
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent, ToolCall
from yantra.providers.base import FinishReason, ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import AgentExecutionEngine, AgentRunConfig
from yantra.tools import PolicyContext, SideEffect, ToolDefinition, ToolRegistry
from yantra.tools.interaction import (
    REQUIRED_CONTROLS_BY_SURFACE,
    EvidenceStatus,
    InteractionBackend,
    InteractionControl,
    InteractionSurface,
    InteractionTarget,
    TrustedInteractionHost,
)
from yantra.tools.interaction_tools import (
    BROWSER_OBSERVE_SCOPE,
    BROWSER_OBSERVE_TOOL_NAME,
    DESKTOP_OBSERVE_SCOPE,
    DESKTOP_OBSERVE_TOOL_NAME,
    BackendObservation,
    InteractionObservationDenialCode,
    InteractionObservationLimits,
    InteractionObservationStatus,
    InteractionToolConfigurationError,
    ObservationModeId,
    build_interaction_observation_tool,
    register_interaction_observation_tool,
)

OWNER = UUID("123e4567-e89b-12d3-a456-426614174000")
CONTEXT = UUID("aaaaaaaa-1111-4111-8111-111111111111")
TARGET = UUID("cccccccc-3333-4333-8333-333333333333")
OTHER_TARGET = UUID("dddddddd-4444-4444-8444-444444444444")
STATE_A = "a" * 64
STATE_B = "b" * 64
EVIDENCE_DIGEST = "c" * 64
TEXT = "first line\nsecond line\n"

BROWSER_TARGET = InteractionTarget(
    surface=InteractionSurface.BROWSER,
    context_id=CONTEXT,
    target_id=TARGET,
    state_sha256=STATE_A,
)
DESKTOP_TARGET = InteractionTarget(
    surface=InteractionSurface.DESKTOP,
    context_id=CONTEXT,
    target_id=TARGET,
    state_sha256=STATE_A,
    application_id="com.example.editor",
)

_TARGETS: dict[InteractionSurface, InteractionTarget] = {
    InteractionSurface.BROWSER: BROWSER_TARGET,
    InteractionSurface.DESKTOP: DESKTOP_TARGET,
}
_SCOPES: dict[InteractionSurface, str] = {
    InteractionSurface.BROWSER: BROWSER_OBSERVE_SCOPE,
    InteractionSurface.DESKTOP: DESKTOP_OBSERVE_SCOPE,
}
_TOOL_NAMES: dict[InteractionSurface, str] = {
    InteractionSurface.BROWSER: BROWSER_OBSERVE_TOOL_NAME,
    InteractionSurface.DESKTOP: DESKTOP_OBSERVE_TOOL_NAME,
}
_MODES: dict[InteractionSurface, ObservationModeId] = {
    InteractionSurface.BROWSER: ObservationModeId.BROWSER_PAGE,
    InteractionSurface.DESKTOP: ObservationModeId.DESKTOP_WINDOW,
}


# ---------------------------------------------------------------------------
# Fixtures.
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class FakeBackend:
    """Scripted trusted backend that reports the target it claims to observe."""

    surface: InteractionSurface
    results: list[BackendObservation] = field(default_factory=list)
    error: BaseException | None = None
    after: Callable[[], None] | None = None
    raw_result: object | None = None
    calls: list[tuple[InteractionTarget, int, float]] = field(default_factory=list)

    def observe(
        self,
        *,
        target: InteractionTarget,
        max_text_bytes: int,
        deadline: float,
    ) -> BackendObservation:
        self.calls.append((target, max_text_bytes, deadline))
        if self.after is not None:
            self.after()
        if self.error is not None:
            raise self.error
        if self.raw_result is not None:
            return self.raw_result  # type: ignore[return-value]
        if not self.results:
            raise AssertionError("unexpected extra observation")
        return self.results.pop(0)


def _host(surface: InteractionSurface, *, ttl_seconds: float = 60.0) -> TrustedInteractionHost:
    clock = FakeClock()
    host = TrustedInteractionHost(clock=clock)
    _record(host, surface, ttl_seconds=ttl_seconds)
    return host


def _record(
    host: TrustedInteractionHost,
    surface: InteractionSurface,
    *,
    target: InteractionTarget | None = None,
    controls: frozenset[InteractionControl] | None = None,
    status: EvidenceStatus = EvidenceStatus.VERIFIED,
    owner_id: UUID = OWNER,
    ttl_seconds: float = 60.0,
) -> None:
    resolved = target if target is not None else _TARGETS[surface]
    evidence = host.record_evidence(
        surface=surface,
        backend=(
            InteractionBackend.ISOLATED_BROWSER_CONTEXT
            if surface is InteractionSurface.BROWSER
            else InteractionBackend.CONTROLLED_DESKTOP_TARGET
        ),
        owner_id=owner_id,
        target=resolved,
        controls=(
            frozenset(REQUIRED_CONTROLS_BY_SURFACE[surface]) if controls is None else controls
        ),
        evidence_sha256=EVIDENCE_DIGEST,
        status=status,
        ttl_seconds=ttl_seconds,
    )
    host.activate(evidence.evidence_id)


def _backend(
    surface: InteractionSurface,
    *results: BackendObservation,
    **kwargs: Any,
) -> FakeBackend:
    return FakeBackend(surface=surface, results=list(results), **kwargs)


def _ok(target: InteractionTarget, text: str = TEXT) -> BackendObservation:
    return BackendObservation(target=target, text=text)


def _build(
    host: TrustedInteractionHost,
    backend: FakeBackend,
    surface: InteractionSurface,
    *,
    owner_id: UUID = OWNER,
    limits: InteractionObservationLimits | None = None,
) -> ToolDefinition:
    return build_interaction_observation_tool(
        host,
        backend,
        mode=_MODES[surface],
        owner_id=owner_id,
        limits=limits,
    )


def as_mapping(value: object) -> dict[str, Any]:
    assert isinstance(value, dict)
    return value


def invoke(tool: ToolDefinition, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    assert tool.executor is not None
    validated = tool.validate_input(arguments or {})
    output = tool.validate_output(tool.executor(validated))
    assert hasattr(output, "model_dump")
    return as_mapping(output.model_dump(mode="json"))


# ---------------------------------------------------------------------------
# Engine harness.
# ---------------------------------------------------------------------------


class SequenceProvider:
    """Return one scripted tool call, then a final text answer."""

    provider_id = "interaction-tools-test"
    capabilities = ProviderCapabilities(tool_calling=True, token_usage=True)

    def __init__(self, calls: Sequence[ToolCall]) -> None:
        self.calls = calls
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        observed = any(message.role == MessageRole.TOOL for message in request.messages)
        message = (
            Message(role=MessageRole.ASSISTANT, content=(TextContent(text="done"),))
            if observed
            else Message(role=MessageRole.ASSISTANT, tool_calls=tuple(self.calls))
        )
        return ModelResponse(
            request_id=request.request_id,
            provider_id=self.provider_id,
            model_id=request.model_id,
            message=message,
            finish_reason=FinishReason.STOP if observed else FinishReason.TOOL_CALLS,
        )


def principal(owner_id: UUID = OWNER) -> Principal:
    return Principal(
        owner_id=owner_id,
        tenant_id=uuid4(),
        instance_id=uuid4(),
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def run_config(
    name: str,
    scope: str,
    *,
    granted: bool = True,
) -> AgentRunConfig:
    return AgentRunConfig(
        model="interaction-tools-test/model",
        messages=(Message(role=MessageRole.USER, content=(TextContent(text="observe"),)),),
        max_steps=3,
        max_tool_calls=2,
        timeout_seconds=5,
        tool_names=(name,),
        permission_context=PolicyContext(
            granted_scopes=frozenset({scope}) if granted else frozenset()
        ),
        allow_legacy_unscoped_tools=False,
    )


def make_engine(
    provider: SequenceProvider,
    registry: ToolRegistry,
    owner: Principal | None = None,
) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(ModelGateway(providers), registry, principal=owner or principal())


def call(name: str) -> ToolCall:
    return ToolCall(call_id="call-1", name=name, arguments={})


# ---------------------------------------------------------------------------
# Normal dispatch through the engine.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("surface", [InteractionSurface.BROWSER, InteractionSurface.DESKTOP])
async def test_engine_delivers_bounded_observation(surface: InteractionSurface) -> None:
    host = _host(surface)
    backend = _backend(surface, _ok(_TARGETS[surface]))
    registry = ToolRegistry()
    register_interaction_observation_tool(
        registry,
        host,
        backend,
        mode=_MODES[surface],
        owner_id=OWNER,
    )
    name = _TOOL_NAMES[surface]
    provider = SequenceProvider((call(name),))

    result = await make_engine(provider, registry).run(run_config(name, _SCOPES[surface]))

    assert result.tool_results
    observation = result.tool_results[0]
    assert observation.is_error is False
    payload = as_mapping(observation.result)
    assert payload["status"] == InteractionObservationStatus.OK.value
    assert payload["surface"] == surface.value
    assert payload["text"] == TEXT
    assert payload["sha256"] == hashlib.sha256(TEXT.encode("utf-8")).hexdigest()
    assert payload["byte_count"] == len(TEXT.encode("utf-8"))
    assert payload["denial"] is None
    assert backend.calls and backend.calls[0][0] == _TARGETS[surface]
    # Host facts never appear in the observation or the advertised schema.
    rendered = json.dumps(payload)
    assert str(OWNER) not in rendered
    assert str(CONTEXT) not in rendered
    assert str(TARGET) not in rendered
    schema = provider.requests[0].tools[0].parameters
    assert schema["properties"] == {}
    assert str(OWNER) not in json.dumps(schema)


# ---------------------------------------------------------------------------
# Fail-closed denials before the backend runs.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("surface", [InteractionSurface.BROWSER, InteractionSurface.DESKTOP])
def test_absent_backend_denies_before_backend_runs(surface: InteractionSurface) -> None:
    host = _host(surface)
    backend = _backend(surface, _ok(_TARGETS[surface]))
    tool = _build(host, backend, surface)
    host.deactivate(surface)

    payload = invoke(tool)

    assert payload["status"] == InteractionObservationStatus.DENIED.value
    assert as_mapping(payload["denial"])["code"] == (
        InteractionObservationDenialCode.NO_ACTIVE_BACKEND.value
    )
    assert backend.calls == []


def test_changed_target_denies_before_backend_runs() -> None:
    host = _host(InteractionSurface.BROWSER)
    backend = _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET, "secret page"))
    tool = _build(host, backend, InteractionSurface.BROWSER)
    _record(
        host,
        InteractionSurface.BROWSER,
        target=BROWSER_TARGET.model_copy(update={"target_id": OTHER_TARGET}),
    )

    payload = invoke(tool)

    assert as_mapping(payload["denial"])["code"] == (
        InteractionObservationDenialCode.TARGET_CHANGED.value
    )
    assert backend.calls == []
    assert "secret page" not in json.dumps(payload)


def test_changed_state_denies_before_backend_runs() -> None:
    host = _host(InteractionSurface.BROWSER)
    backend = _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET))
    tool = _build(host, backend, InteractionSurface.BROWSER)
    _record(
        host,
        InteractionSurface.BROWSER,
        target=BROWSER_TARGET.model_copy(update={"state_sha256": STATE_B}),
    )

    payload = invoke(tool)

    assert as_mapping(payload["denial"])["code"] == (
        InteractionObservationDenialCode.TARGET_CHANGED.value
    )
    assert backend.calls == []


def test_missing_control_denies_before_backend_runs() -> None:
    host = _host(InteractionSurface.BROWSER)
    backend = _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET))
    tool = _build(host, backend, InteractionSurface.BROWSER)
    _record(host, InteractionSurface.BROWSER, controls=frozenset())

    payload = invoke(tool)

    assert as_mapping(payload["denial"])["code"] == (
        InteractionObservationDenialCode.MISSING_CONTROL.value
    )
    assert backend.calls == []


def test_expired_evidence_denies_before_backend_runs() -> None:
    host = _host(InteractionSurface.BROWSER, ttl_seconds=5.0)
    backend = _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET))
    tool = _build(host, backend, InteractionSurface.BROWSER)
    assert isinstance(host._clock, FakeClock)  # pyright: ignore[reportPrivateUsage]
    host._clock.advance(6.0)  # pyright: ignore[reportPrivateUsage]

    payload = invoke(tool)

    assert as_mapping(payload["denial"])["code"] == (
        InteractionObservationDenialCode.STALE_SCOPE.value
    )
    assert backend.calls == []


def test_authority_rotation_denies_before_backend_runs() -> None:
    host = _host(InteractionSurface.BROWSER)
    backend = _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET))
    tool = _build(host, backend, InteractionSurface.BROWSER)
    host.rotate_authority()

    payload = invoke(tool)

    assert as_mapping(payload["denial"])["code"] == (
        InteractionObservationDenialCode.STALE_SCOPE.value
    )
    assert backend.calls == []


# ---------------------------------------------------------------------------
# Owner and scope are host facts, not model arguments.
# ---------------------------------------------------------------------------


async def test_foreign_owner_cannot_advertise_or_dispatch() -> None:
    host = _host(InteractionSurface.BROWSER)
    backend = _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET))
    registry = ToolRegistry()
    register_interaction_observation_tool(
        registry,
        host,
        backend,
        mode=ObservationModeId.BROWSER_PAGE,
        owner_id=OWNER,
    )
    provider = SequenceProvider((call(BROWSER_OBSERVE_TOOL_NAME),))
    foreign = principal(uuid4())

    result = await make_engine(provider, registry, foreign).run(
        run_config(BROWSER_OBSERVE_TOOL_NAME, BROWSER_OBSERVE_SCOPE)
    )

    assert provider.requests[0].tools == ()
    assert result.tool_results[0].is_error is True
    assert result.tool_results[0].result["error_code"] == "tool_not_permitted"
    assert backend.calls == []


async def test_missing_scope_denies_before_backend_runs() -> None:
    host = _host(InteractionSurface.BROWSER)
    backend = _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET))
    registry = ToolRegistry()
    register_interaction_observation_tool(
        registry,
        host,
        backend,
        mode=ObservationModeId.BROWSER_PAGE,
        owner_id=OWNER,
    )
    provider = SequenceProvider((call(BROWSER_OBSERVE_TOOL_NAME),))

    result = await make_engine(provider, registry).run(
        run_config(BROWSER_OBSERVE_TOOL_NAME, BROWSER_OBSERVE_SCOPE, granted=False)
    )

    assert provider.requests[0].tools == ()
    assert result.tool_results[0].result["error_code"] == "tool_not_permitted"
    assert backend.calls == []


def test_input_schema_exposes_no_authority_fields() -> None:
    host = _host(InteractionSurface.BROWSER)
    tool = _build(
        host,
        _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET)),
        InteractionSurface.BROWSER,
    )

    schema = tool.input_model.model_json_schema()

    assert schema["properties"] == {}
    assert tool.owner_id == OWNER
    assert tool.permission_scopes == frozenset({BROWSER_OBSERVE_SCOPE})
    assert tool.side_effect is SideEffect.READ_ONLY


# ---------------------------------------------------------------------------
# Backend results are checked against the admitted target.
# ---------------------------------------------------------------------------


def test_backend_target_mismatch_is_rejected_without_text() -> None:
    host = _host(InteractionSurface.BROWSER)
    changed = BROWSER_TARGET.model_copy(update={"state_sha256": STATE_B})
    backend = _backend(
        InteractionSurface.BROWSER,
        BackendObservation(target=changed, text="must not leak"),
    )
    tool = _build(host, backend, InteractionSurface.BROWSER)

    payload = invoke(tool)

    assert as_mapping(payload["denial"])["code"] == (
        InteractionObservationDenialCode.TARGET_CHANGED.value
    )
    assert "must not leak" not in json.dumps(payload)
    assert payload["text"] is None


def test_invalid_backend_result_type_is_rejected() -> None:
    host = _host(InteractionSurface.BROWSER)
    backend = _backend(InteractionSurface.BROWSER, raw_result="not an observation")
    tool = _build(host, backend, InteractionSurface.BROWSER)

    payload = invoke(tool)

    assert as_mapping(payload["denial"])["code"] == (
        InteractionObservationDenialCode.BACKEND_RESULT_REJECTED.value
    )
    assert payload["text"] is None


def test_backend_failure_hides_raw_details() -> None:
    host = _host(InteractionSurface.BROWSER)
    backend = _backend(InteractionSurface.BROWSER, error=RuntimeError("raw OS detail: C:\\secret"))
    tool = _build(host, backend, InteractionSurface.BROWSER)

    payload = invoke(tool)

    denial = as_mapping(payload["denial"])
    assert denial["code"] == InteractionObservationDenialCode.OBSERVATION_FAILED.value
    rendered = json.dumps(payload)
    assert "raw OS detail" not in rendered
    assert "C:\\secret" not in rendered


def test_oversized_text_is_denied_without_prefix() -> None:
    host = _host(InteractionSurface.BROWSER)
    limits = InteractionObservationLimits(max_text_bytes=16, max_output_bytes=4096)
    backend = _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET, "x" * 32))
    tool = _build(host, backend, InteractionSurface.BROWSER, limits=limits)

    payload = invoke(tool)

    assert as_mapping(payload["denial"])["code"] == (
        InteractionObservationDenialCode.LIMIT_EXCEEDED.value
    )
    assert payload["text"] is None
    assert "xxxx" not in json.dumps(payload)


@pytest.mark.parametrize("text", ["bad\x00text", "bad\x01text", "bad\x7ftext"])
def test_control_characters_are_not_text(text: str) -> None:
    host = _host(InteractionSurface.BROWSER)
    backend = _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET, text))
    tool = _build(host, backend, InteractionSurface.BROWSER)

    payload = invoke(tool)

    assert as_mapping(payload["denial"])["code"] == (
        InteractionObservationDenialCode.NON_TEXT_CONTENT.value
    )
    assert payload["text"] is None


def test_output_ceiling_denies_text_that_would_exceed_it() -> None:
    host = _host(InteractionSurface.BROWSER)
    limits = InteractionObservationLimits(max_text_bytes=64, max_output_bytes=128)
    backend = _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET, '"' * 60))
    tool = _build(host, backend, InteractionSurface.BROWSER, limits=limits)

    payload = invoke(tool)

    assert as_mapping(payload["denial"])["code"] == (
        InteractionObservationDenialCode.LIMIT_EXCEEDED.value
    )


def test_deadline_is_enforced_around_the_backend_call() -> None:
    host = _host(InteractionSurface.BROWSER)
    limits = InteractionObservationLimits(
        max_text_bytes=64, max_output_bytes=4096, max_observation_seconds=1.0
    )

    def advance() -> None:
        assert isinstance(host._clock, FakeClock)  # pyright: ignore[reportPrivateUsage]
        host._clock.advance(2.0)  # pyright: ignore[reportPrivateUsage]

    backend = _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET, "late text"), after=advance)
    tool = _build(host, backend, InteractionSurface.BROWSER, limits=limits)

    payload = invoke(tool)

    assert as_mapping(payload["denial"])["code"] == (
        InteractionObservationDenialCode.DEADLINE_EXCEEDED.value
    )
    assert "late text" not in json.dumps(payload)


def test_evidence_change_during_backend_call_denies_without_text() -> None:
    host = _host(InteractionSurface.BROWSER)

    def replace() -> None:
        _record(
            host,
            InteractionSurface.BROWSER,
            target=BROWSER_TARGET.model_copy(update={"target_id": OTHER_TARGET}),
        )

    backend = _backend(
        InteractionSurface.BROWSER, _ok(BROWSER_TARGET, "must not leak"), after=replace
    )
    tool = _build(host, backend, InteractionSurface.BROWSER)

    payload = invoke(tool)

    assert as_mapping(payload["denial"])["code"] == (
        InteractionObservationDenialCode.TARGET_CHANGED.value
    )
    assert "must not leak" not in json.dumps(payload)


# ---------------------------------------------------------------------------
# Construction and registration behavior.
# ---------------------------------------------------------------------------


def test_builder_requires_active_verified_owner_matched_evidence() -> None:
    empty = TrustedInteractionHost(clock=FakeClock())
    backend = _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET))
    with pytest.raises(InteractionToolConfigurationError):
        _build(empty, backend, InteractionSurface.BROWSER)

    candidate_host = TrustedInteractionHost(clock=FakeClock())
    _record(candidate_host, InteractionSurface.BROWSER, status=EvidenceStatus.CANDIDATE)
    with pytest.raises(InteractionToolConfigurationError):
        _build(candidate_host, backend, InteractionSurface.BROWSER)

    host = _host(InteractionSurface.BROWSER)
    with pytest.raises(InteractionToolConfigurationError):
        _build(host, backend, InteractionSurface.BROWSER, owner_id=uuid4())


def test_builder_rejects_backend_for_the_other_surface() -> None:
    host = _host(InteractionSurface.BROWSER)
    backend = _backend(InteractionSurface.DESKTOP, _ok(DESKTOP_TARGET))

    with pytest.raises(InteractionToolConfigurationError):
        _build(host, backend, InteractionSurface.BROWSER)


def test_builder_rejects_an_object_without_the_backend_contract() -> None:
    host = _host(InteractionSurface.BROWSER)

    with pytest.raises(InteractionToolConfigurationError):
        build_interaction_observation_tool(
            host,
            object(),  # type: ignore[arg-type]
            mode=ObservationModeId.BROWSER_PAGE,
            owner_id=OWNER,
        )


def test_registration_is_explicit_and_adds_only_observation_tools() -> None:
    host = _host(InteractionSurface.BROWSER)
    backend = _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET))
    registry = ToolRegistry()

    tool = _build(host, backend, InteractionSurface.BROWSER)
    assert registry.list() == ()

    register_interaction_observation_tool(
        registry,
        host,
        backend,
        mode=ObservationModeId.BROWSER_PAGE,
        owner_id=OWNER,
    )
    assert [registered.name for registered in registry.list()] == [BROWSER_OBSERVE_TOOL_NAME]
    assert tool.side_effect is SideEffect.READ_ONLY
    assert tool.risk_level.value == "low"


def test_only_observation_modes_are_registered() -> None:
    names = set()
    for surface in (InteractionSurface.BROWSER, InteractionSurface.DESKTOP):
        host = _host(surface)
        tool = _build(
            host,
            _backend(surface, _ok(_TARGETS[surface])),
            surface,
        )
        names.add(tool.name)
        assert tool.side_effect is SideEffect.READ_ONLY
        assert tool.permission_scopes == frozenset({_SCOPES[surface]})
        assert tool.input_model.model_json_schema()["properties"] == {}

    assert names == {BROWSER_OBSERVE_TOOL_NAME, DESKTOP_OBSERVE_TOOL_NAME}


def test_unknown_mode_and_incoherent_limits_are_rejected() -> None:
    host = _host(InteractionSurface.BROWSER)
    backend = _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET))
    with pytest.raises(InteractionToolConfigurationError):
        build_interaction_observation_tool(
            host,
            backend,
            mode="desktop_window",  # type: ignore[arg-type]
            owner_id=OWNER,
        )
    with pytest.raises(InteractionToolConfigurationError):
        InteractionObservationLimits(max_text_bytes=0)
    with pytest.raises(InteractionToolConfigurationError):
        InteractionObservationLimits(max_text_bytes=1024, max_output_bytes=512)
    with pytest.raises(InteractionToolConfigurationError):
        InteractionObservationLimits(
            max_text_bytes=1024, max_output_bytes=4096, max_observation_seconds=0
        )
    with pytest.raises(InteractionToolConfigurationError):
        InteractionObservationLimits(
            max_text_bytes=1024,
            max_output_bytes=4096,
            max_observation_seconds=float("inf"),
        )


def test_non_object_arguments_are_rejected_by_the_declared_schema() -> None:
    host = _host(InteractionSurface.BROWSER)
    tool = _build(
        host,
        _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET)),
        InteractionSurface.BROWSER,
    )

    with pytest.raises(ToolValidationError):
        tool.validate_input({"target_id": str(OTHER_TARGET)})


def test_replaced_evidence_does_not_authorize_an_existing_controller() -> None:
    host = _host(InteractionSurface.BROWSER)
    backend = _backend(InteractionSurface.BROWSER, _ok(BROWSER_TARGET))
    tool = _build(host, backend, InteractionSurface.BROWSER)
    _record(host, InteractionSurface.BROWSER)

    payload = invoke(tool)

    assert (
        as_mapping(payload["denial"])["code"] == InteractionObservationDenialCode.STALE_SCOPE.value
    )
    assert backend.calls == []
