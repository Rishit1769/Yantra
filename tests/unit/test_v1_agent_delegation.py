"""Tests for the bounded logical-agent delegation tree (§16.2-§16.5)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from yantra.agents import (
    AgentBudget,
    AgentCandidate,
    AgentDefinition,
    AgentFactory,
    AgentTemplate,
    BudgetReservationError,
    CycleError,
    Delegation,
    DelegationDepthError,
    DelegationTree,
    JoinMode,
    JoinOutcome,
    JoinPolicy,
    ParentAuthority,
    ReservationRejectedError,
    ScopeWideningError,
    TaskResult,
    TaskStatus,
    TreeLimits,
    UnknownTaskError,
    verify_claim,
)
from yantra.core.states import RunState


def _budget(**overrides: int) -> AgentBudget:
    values = {
        "max_steps": 10,
        "max_model_attempts": 5,
        "max_tool_attempts": 10,
        "max_cost_micros": 1000,
        "max_parallel": 4,
        "max_depth": 4,
    }
    values.update(overrides)
    return AgentBudget(**values)


def _limits(**overrides: int) -> TreeLimits:
    values = {
        "max_depth": 4,
        "max_children_per_node": 8,
        "max_total_descendants": 32,
        "max_concurrent": 8,
        "max_message_bytes": 64 * 1024,
    }
    values.update(overrides)
    return TreeLimits(**values)


def _template(
    template_id: str, tools: set[str], skills: set[str], scopes: set[str]
) -> AgentTemplate:
    return AgentTemplate(
        template_id=template_id,
        version="1.0.0",
        role="worker",
        instructions_ref=f"instructions://{template_id}",
        allowed_models=("provider/balanced",),
        allowed_tools=frozenset(tools),
        allowed_skills=frozenset(skills),
        allowed_scopes=frozenset(scopes),
        policy_ref="policy://default",
        max_budget=_budget(max_steps=6, max_depth=4),
    )


def _definition(
    template_id: str = "narrow",
    *,
    role: str = "worker",
    tools: set[str] | None = None,
    skills: set[str] | None = None,
    scopes: set[str] | None = None,
    steps: int = 6,
    max_depth: int = 4,
) -> AgentDefinition:
    narrow_tools = {"mail.read"}
    wide_tools = {"mail.read", "mail.draft"}
    factory = AgentFactory(
        {
            "narrow": _template("narrow", narrow_tools, {"summarize"}, {"mail:read"}),
            "wide": _template("wide", wide_tools, {"summarize"}, {"mail:read", "mail:send"}),
        }
    )
    chosen_tools = (
        tools if tools is not None else (wide_tools if template_id == "wide" else narrow_tools)
    )
    chosen_scopes = (
        scopes
        if scopes is not None
        else ({"mail:read", "mail:send"} if template_id == "wide" else {"mail:read"})
    )
    candidate = AgentCandidate(
        role=role,
        instructions_ref=f"instructions://{template_id}",
        model_preference="provider/balanced",
        requested_tools=frozenset(chosen_tools),
        requested_skills=frozenset(skills if skills is not None else {"summarize"}),
        requested_scopes=frozenset(chosen_scopes),
        output_schema={},
        estimated_budget=_budget(max_steps=steps, max_depth=max_depth),
    )
    parent = ParentAuthority(
        tools=frozenset(chosen_tools),
        skills=frozenset(skills if skills is not None else {"summarize"}),
        scopes=frozenset(chosen_scopes),
        models=frozenset({"provider/balanced"}),
        remaining_budget=_budget(max_steps=steps, max_depth=max_depth),
        depth=0,
    )
    return factory.build(candidate, template_id=template_id, parent=parent)


def _large_root() -> AgentBudget:
    return _budget(
        max_steps=30,
        max_model_attempts=20,
        max_tool_attempts=30,
        max_cost_micros=5000,
        max_parallel=12,
        max_depth=16,
    )


def _delegation(
    parent_id: str,
    child_id: str,
    definition: AgentDefinition,
    *,
    allocated: AgentBudget | None = None,
    objective: str = "summarize inbox",
    input_refs: tuple[str, ...] = (),
) -> Delegation:
    return Delegation(
        parent_task_id=parent_id,
        child_task_id=child_id,
        definition_snapshot=definition,
        objective=objective,
        input_refs=input_refs,
        granted_scope=definition.scopes,
        allocated_budget=allocated if allocated is not None else definition.budget,
        deadline=datetime.now(UTC) + timedelta(seconds=60),
    )


def _result(
    task_id: str,
    status: TaskStatus,
    *,
    usage: AgentBudget | None = None,
    output: object = None,
    evidence_refs: tuple[str, ...] = (),
    unresolved_effects: tuple[str, ...] = (),
) -> TaskResult:
    return TaskResult(
        task_id=task_id,
        status=status,
        output=output if output is not None else {},
        evidence_refs=evidence_refs,
        usage=usage
        if usage is not None
        else _budget(
            max_steps=0,
            max_model_attempts=0,
            max_tool_attempts=0,
            max_cost_micros=0,
            max_parallel=0,
            max_depth=0,
        ),
        unresolved_effects=unresolved_effects,
    )


async def test_parallel_reservations_cannot_overspend_parent() -> None:
    tree = DelegationTree("root", _budget(max_steps=5), _limits())
    definition = _definition(steps=6)
    alloc = _budget(
        max_steps=4,
        max_model_attempts=0,
        max_tool_attempts=0,
        max_cost_micros=0,
        max_parallel=0,
        max_depth=0,
    )
    first = _delegation("root", "child-a", definition, allocated=alloc)
    second = _delegation("root", "child-b", definition, allocated=alloc)

    outcomes = await asyncio.gather(
        tree.reserve_children("root", [first]),
        tree.reserve_children("root", [second]),
        return_exceptions=True,
    )
    successes = [o for o in outcomes if not isinstance(o, BaseException)]
    failures = [o for o in outcomes if isinstance(o, BaseException)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], BudgetReservationError)

    root = tree.snapshot("root")
    assert root.state is RunState.WAITING_FOR_CHILDREN
    assert root.holds_execution_permit is False
    assert root.budget_remaining.max_steps == 1
    assert len(root.children) == 1


async def test_batch_reservation_is_atomic() -> None:
    tree = DelegationTree("root", _budget(max_steps=5), _limits())
    definition = _definition(steps=6)
    alloc = _budget(
        max_steps=3,
        max_model_attempts=0,
        max_tool_attempts=0,
        max_cost_micros=0,
        max_parallel=0,
        max_depth=0,
    )
    with pytest.raises(BudgetReservationError):
        await tree.reserve_children(
            "root",
            [
                _delegation("root", "child-a", definition, allocated=alloc),
                _delegation("root", "child-b", definition, allocated=alloc),
            ],
        )
    assert tree.snapshot("root").children == ()
    assert tree.snapshot("root").budget_remaining == _budget(max_steps=5)
    assert tree.snapshot("root").state is RunState.RUNNING
    with pytest.raises(UnknownTaskError):
        tree.snapshot("child-a")


async def test_depth_overflow_rejected() -> None:
    tree = DelegationTree("root", _budget(), _limits(max_depth=1))
    parent_def = _definition(max_depth=4)
    child_def = _definition(max_depth=4, role="worker")
    reservations = await tree.reserve_children(
        "root", [_delegation("root", "child-1", parent_def, objective="first")]
    )
    assert reservations[0].child_task_id == "child-1"
    with pytest.raises(DelegationDepthError):
        await tree.reserve_children(
            "child-1", [_delegation("child-1", "grandchild-1", child_def, objective="second")]
        )
    assert tree.snapshot("child-1").children == ()


async def test_root_cancel_reaches_grandchildren_and_late_settle_is_stale() -> None:
    tree = DelegationTree("root", _budget(), _limits())
    definition = _definition()
    (root_res,) = await tree.reserve_children("root", [_delegation("root", "child-1", definition)])
    (grand_res,) = await tree.reserve_children(
        "child-1",
        [_delegation("child-1", "grandchild-1", definition, objective="summarize thread")],
    )

    async def never() -> None:
        await asyncio.Event().wait()

    child_task = asyncio.create_task(never())
    grand_task = asyncio.create_task(never())
    await tree.register_task("child-1", child_task)
    await tree.register_task("grandchild-1", grand_task)
    called: list[str] = []
    await tree.register_cancel_callback("child-1", lambda: called.append("child"))

    affected = await tree.cancel("root")
    assert set(affected) == {"root", "child-1", "grandchild-1"}
    assert tree.snapshot("root").state is RunState.CANCELLED
    assert tree.snapshot("child-1").state is RunState.CANCELLED
    assert tree.snapshot("grandchild-1").state is RunState.CANCELLED
    assert called == ["child"]
    assert child_task.cancelled()
    assert grand_task.cancelled()

    stale = await tree.settle(
        "grandchild-1",
        _result("grandchild-1", TaskStatus.SUCCEEDED),
        attempt_token=grand_res.attempt_token,
    )
    assert stale is False
    assert tree.snapshot("grandchild-1").state is RunState.CANCELLED
    assert tree.snapshot("grandchild-1").budget_remaining == definition.budget

    # A cancelled root rejects new reservations.
    with pytest.raises(ReservationRejectedError):
        await tree.reserve_children(
            "child-1", [_delegation("child-1", "greatgrandchild", definition)]
        )
    assert root_res.attempt_token


async def test_cancel_preserves_dispatched_effects_as_unknown_outcome() -> None:
    tree = DelegationTree("root", _budget(), _limits())
    definition = _definition()
    await tree.reserve_children("root", [_delegation("root", "child-1", definition)])
    await tree.mark_dispatched_effects("child-1", ["effect://mail-send"])
    await tree.cancel("root")
    snap = tree.snapshot("child-1")
    assert snap.state is RunState.OUTCOME_UNKNOWN
    assert snap.unresolved_effects == ("effect://mail-send",)
    joined = await tree.join("root", JoinPolicy(required=frozenset({"child-1"})))
    assert joined.results[0].status is TaskStatus.UNKNOWN_OUTCOME
    assert joined.results[0].unresolved_effects == ("effect://mail-send",)


async def test_unused_budget_returned_only_after_settle() -> None:
    tree = DelegationTree("root", _budget(max_steps=10), _limits())
    definition = _definition(steps=6)
    alloc = _budget(
        max_steps=6,
        max_model_attempts=0,
        max_tool_attempts=0,
        max_cost_micros=0,
        max_parallel=0,
        max_depth=0,
    )
    (res,) = await tree.reserve_children(
        "root", [_delegation("root", "child-1", definition, allocated=alloc)]
    )
    assert tree.snapshot("root").budget_remaining.max_steps == 4

    usage = _budget(
        max_steps=2,
        max_model_attempts=0,
        max_tool_attempts=0,
        max_cost_micros=0,
        max_parallel=0,
        max_depth=0,
    )
    assert await tree.settle(
        "child-1",
        _result("child-1", TaskStatus.SUCCEEDED, usage=usage),
        attempt_token=res.attempt_token,
    )
    assert tree.snapshot("root").budget_remaining.max_steps == 8
    assert tree.snapshot("child-1").state is RunState.COMPLETED
    assert (
        await tree.settle(
            "child-1",
            _result("child-1", TaskStatus.SUCCEEDED, usage=usage),
            attempt_token=res.attempt_token,
        )
        is False
    )
    assert tree.snapshot("root").budget_remaining.max_steps == 8


async def test_collect_partial_returns_partial_without_cancelling_siblings() -> None:
    tree = DelegationTree("root", _large_root(), _limits())
    definition = _definition()
    reservations = await tree.reserve_children(
        "root",
        [
            _delegation("root", "child-a", definition, objective="a"),
            _delegation("root", "child-b", definition, objective="b"),
        ],
    )
    await tree.settle(
        "child-a",
        _result("child-a", TaskStatus.FAILED),
        attempt_token=reservations[0].attempt_token,
    )
    await tree.settle(
        "child-b",
        _result("child-b", TaskStatus.SUCCEEDED, output={"ok": True}),
        attempt_token=reservations[1].attempt_token,
    )
    joined = await tree.join(
        "root",
        JoinPolicy(
            required=frozenset({"child-a"}),
            optional=frozenset({"child-b"}),
            mode=JoinMode.COLLECT_PARTIAL,
        ),
    )
    assert joined.outcome is JoinOutcome.PARTIAL
    assert joined.failed_required == frozenset({"child-a"})
    assert [result.task_id for result in joined.results] == ["child-a", "child-b"]
    assert tree.snapshot("child-b").state is RunState.COMPLETED
    assert tree.snapshot("root").state is RunState.READY


async def test_fail_fast_cancels_remaining_siblings() -> None:
    tree = DelegationTree("root", _large_root(), _limits())
    definition = _definition()
    reservations = await tree.reserve_children(
        "root",
        [
            _delegation("root", "child-a", definition, objective="a"),
            _delegation("root", "child-b", definition, objective="b"),
        ],
    )
    await tree.settle(
        "child-a",
        _result("child-a", TaskStatus.FAILED),
        attempt_token=reservations[0].attempt_token,
    )
    joined = await tree.join(
        "root",
        JoinPolicy(
            required=frozenset({"child-a"}),
            optional=frozenset({"child-b"}),
            mode=JoinMode.FAIL_FAST,
        ),
    )
    assert joined.outcome is JoinOutcome.PARTIAL
    assert tree.snapshot("child-b").state is RunState.CANCELLED
    assert [result.task_id for result in joined.results] == ["child-a", "child-b"]
    assert joined.results[1].status is TaskStatus.CANCELLED


async def test_verifier_approved_output_produces_no_approval() -> None:
    tree = DelegationTree("root", _budget(), _limits())
    definition = _definition()
    (res,) = await tree.reserve_children(
        "root", [_delegation("root", "verifier-1", definition, objective="verify")]
    )
    before = tree.snapshot("root")
    verifier_result = _result(
        "verifier-1",
        TaskStatus.SUCCEEDED,
        output={"approved": True},
        evidence_refs=("evidence://check-1",),
    )
    await tree.settle("verifier-1", verifier_result, attempt_token=res.attempt_token)

    refs = verify_claim(verifier_result)
    assert refs == ("evidence://check-1",)
    assert "approved" not in refs
    assert not hasattr(tree, "approve_effect")
    assert not hasattr(tree, "approvals")
    assert tree.snapshot("verifier-1").state is RunState.COMPLETED
    assert tree.snapshot("root").children == before.children
    failed = _result("verifier-1", TaskStatus.FAILED, evidence_refs=("evidence://check-1",))
    assert verify_claim(failed) == ()


async def test_grandchild_scope_widening_rejected() -> None:
    tree = DelegationTree("root", _budget(), _limits())
    narrow = _definition("narrow")
    await tree.reserve_children("root", [_delegation("root", "child-1", narrow)])
    before = tree.snapshot("child-1")
    wide = _definition("wide")
    with pytest.raises(ScopeWideningError):
        await tree.reserve_children(
            "child-1", [_delegation("child-1", "grandchild-1", wide, objective="widen")]
        )
    after = tree.snapshot("child-1")
    assert after.children == ()
    assert after.state is before.state
    assert after.budget_remaining == before.budget_remaining


async def test_recursive_cycle_rejected() -> None:
    tree = DelegationTree("root", _budget(), _limits())
    definition = _definition()
    await tree.reserve_children(
        "root", [_delegation("root", "child-1", definition, objective="same objective")]
    )
    with pytest.raises(CycleError):
        await tree.reserve_children(
            "child-1",
            [_delegation("child-1", "grandchild-1", definition, objective="same objective")],
        )
    assert tree.snapshot("child-1").children == ()


async def test_bounds_validation() -> None:
    definition = _definition()
    with pytest.raises(ValidationError):
        Delegation(
            parent_task_id="root",
            child_task_id="child-1",
            definition_snapshot=definition,
            objective="x" * (8 * 1024 + 1),
            granted_scope=definition.scopes,
            allocated_budget=definition.budget,
            deadline=datetime.now(UTC) + timedelta(seconds=10),
        )
    with pytest.raises(ValidationError):
        Delegation(
            parent_task_id="root",
            child_task_id="child-1",
            definition_snapshot=definition,
            objective="ok",
            granted_scope=definition.scopes,
            allocated_budget=definition.budget,
            deadline=datetime.now(),
        )
    big_output = {"data": "x" * (64 * 1024 + 1)}
    with pytest.raises(ValidationError):
        TaskResult(
            task_id="child-1", status=TaskStatus.SUCCEEDED, output=big_output, usage=_budget()
        )
