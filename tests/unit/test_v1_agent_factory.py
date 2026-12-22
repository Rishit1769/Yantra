"""Tests for the dynamic specialist agent factory (dream_build §16.1-16.4)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from yantra.agents import (
    AgentBudget,
    AgentCandidate,
    AgentCandidateRejectedError,
    AgentDepthLimitError,
    AgentFactory,
    AgentTemplate,
    ParentAuthority,
    UnknownAgentTemplateError,
)


def _budget(**overrides: int) -> AgentBudget:
    values = {
        "max_steps": 10,
        "max_model_attempts": 5,
        "max_tool_attempts": 20,
        "max_cost_micros": 1000,
        "max_parallel": 2,
        "max_depth": 4,
    }
    values.update(overrides)
    return AgentBudget(**values)


def _template(**overrides: object) -> AgentTemplate:
    values: dict[str, object] = {
        "template_id": "mail-triage",
        "version": "1.0.0",
        "role": "triage",
        "instructions_ref": "instructions://mail-triage",
        "allowed_models": ("provider/balanced",),
        "allowed_tools": frozenset({"mail.read", "mail.draft"}),
        "allowed_skills": frozenset({"summarize"}),
        "allowed_scopes": frozenset({"mail:read"}),
        "policy_ref": "policy://default",
        "max_budget": _budget(),
    }
    values.update(overrides)
    return AgentTemplate(**values)  # type: ignore[arg-type]


def _candidate(**overrides: object) -> AgentCandidate:
    values: dict[str, object] = {
        "role": "triage",
        "instructions_ref": "instructions://mail-triage",
        "model_preference": "provider/balanced",
        "requested_tools": frozenset({"mail.read"}),
        "requested_skills": frozenset({"summarize"}),
        "requested_scopes": frozenset({"mail:read"}),
        "output_schema": {"type": "object", "properties": {"summary": {"type": "string"}}},
        "estimated_budget": _budget(max_steps=4),
    }
    values.update(overrides)
    return AgentCandidate(**values)  # type: ignore[arg-type]


def _parent(**overrides: object) -> ParentAuthority:
    values: dict[str, object] = {
        "tools": frozenset({"mail.read", "mail.draft"}),
        "skills": frozenset({"summarize"}),
        "scopes": frozenset({"mail:read"}),
        "models": frozenset({"provider/balanced"}),
        "remaining_budget": _budget(),
        "depth": 0,
    }
    values.update(overrides)
    return ParentAuthority(**values)  # type: ignore[arg-type]


def _factory(**overrides: object) -> AgentFactory:
    return AgentFactory({"mail-triage": _template(**overrides)})


def test_unauthorized_mail_scope_rejected_by_default() -> None:
    candidate = _candidate(requested_scopes=frozenset({"mail:read", "mail:send"}))
    with pytest.raises(AgentCandidateRejectedError) as excinfo:
        _factory().build(candidate, template_id="mail-triage", parent=_parent())
    assert "mail:send" not in str(excinfo.value)


def test_unauthorized_mail_scope_reduced_in_reduce_mode() -> None:
    candidate = _candidate(requested_scopes=frozenset({"mail:read", "mail:send"}))
    definition = _factory().build(
        candidate, template_id="mail-triage", parent=_parent(), mode="reduce"
    )
    assert definition.scopes == frozenset({"mail:read"})


def test_tool_outside_parent_authority_excluded() -> None:
    candidate = _candidate(requested_tools=frozenset({"mail.read", "mail.draft"}))
    with pytest.raises(AgentCandidateRejectedError):
        _factory().build(
            candidate, template_id="mail-triage", parent=_parent(tools=frozenset({"mail.read"}))
        )
    definition = _factory().build(
        candidate,
        template_id="mail-triage",
        parent=_parent(tools=frozenset({"mail.read"})),
        mode="reduce",
    )
    assert definition.tools == frozenset({"mail.read"})


def test_budget_clamped_to_parent_remaining() -> None:
    parent = _parent(remaining_budget=_budget(max_steps=2, max_parallel=1, max_cost_micros=50))
    definition = _factory().build(
        _candidate(estimated_budget=_budget(max_steps=9, max_cost_micros=900)),
        template_id="mail-triage",
        parent=parent,
    )
    assert definition.budget.max_steps == 2
    assert definition.budget.max_parallel == 1
    assert definition.budget.max_cost_micros == 50


def test_depth_overflow_rejected() -> None:
    template = _template(max_budget=_budget(max_depth=2))
    factory = AgentFactory({"mail-triage": template})
    with pytest.raises(AgentDepthLimitError):
        factory.build(
            _candidate(), template_id="mail-triage", parent=_parent(depth=2), mode="reduce"
        )
    definition = factory.build(_candidate(), template_id="mail-triage", parent=_parent(depth=1))
    assert definition.budget.max_depth <= 2


def test_unknown_template_rejected() -> None:
    with pytest.raises(UnknownAgentTemplateError):
        _factory().build(_candidate(), template_id="missing", parent=_parent())


def test_digest_is_deterministic_and_changes_with_tools() -> None:
    first = _factory().build(_candidate(), template_id="mail-triage", parent=_parent())
    second = _factory().build(_candidate(), template_id="mail-triage", parent=_parent())
    assert first.digest == second.digest
    assert first.definition_id == second.definition_id
    changed = _factory().build(
        _candidate(requested_tools=frozenset({"mail.read", "mail.draft"})),
        template_id="mail-triage",
        parent=_parent(),
    )
    assert changed.digest != first.digest


def test_model_not_allowed_rejected() -> None:
    with pytest.raises(AgentCandidateRejectedError):
        _factory().build(
            _candidate(model_preference="provider/expensive"),
            template_id="mail-triage",
            parent=_parent(models=frozenset({"provider/balanced", "provider/expensive"})),
            mode="reduce",
        )


def test_instructions_outside_template_rejected() -> None:
    with pytest.raises(AgentCandidateRejectedError):
        _factory().build(
            _candidate(instructions_ref="instructions://freeform"),
            template_id="mail-triage",
            parent=_parent(),
            mode="reduce",
        )
    allowed = _factory(allowed_instructions_refs=frozenset({"instructions://alt"}))
    definition = allowed.build(
        _candidate(instructions_ref="instructions://alt"),
        template_id="mail-triage",
        parent=_parent(),
    )
    assert definition.instructions_ref == "instructions://alt"


def test_reduce_mode_rejects_definition_without_tools_or_skills() -> None:
    with pytest.raises(AgentCandidateRejectedError):
        _factory().build(
            _candidate(
                requested_tools=frozenset({"mail.delete"}),
                requested_skills=frozenset(),
            ),
            template_id="mail-triage",
            parent=_parent(),
            mode="reduce",
        )


def test_bounds_validation() -> None:
    with pytest.raises(ValidationError):
        _candidate(role="Bad Role")
    with pytest.raises(ValidationError):
        _candidate(
            output_schema={"description": "x" * (16 * 1024 + 1)},
        )
    with pytest.raises(ValidationError):
        _candidate(requested_tools=frozenset({f"tool{i}" for i in range(65)}))
    with pytest.raises(ValidationError):
        _budget(max_depth=17)
    with pytest.raises(ValidationError):
        _candidate(unexpected="field")
    with pytest.raises(ValidationError):
        _template(version="Bad Version")
    with pytest.raises(ValueError):
        AgentFactory({"different-key": _template()})
