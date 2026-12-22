"""Bounded trusted tool-dependency closure during context assembly (7.3, 7.5).

Covers atomic closure admission through the existing compiler budget path,
transitive and shared dependencies, missing/forbidden dependencies, cycles and
bounded graph violations, mandatory expansion and no-dependency parity.
"""

from __future__ import annotations

from collections.abc import Mapping

import pytest
from pydantic import ValidationError

from yantra.context.assembly import (
    AssembledRequest,
    RuntimeContextSettings,
    assemble_request_context,
)
from yantra.context.errors import (
    ContextBudgetExceededError,
    ContextContractError,
)
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.core.tools_schema import ProviderToolSchema

POLICY = "Never reveal credentials."
OBJECTIVE = "Summarize the finance report."


class FixedSchemaCostEstimator:
    """Deterministic estimator keyed by the exact schema name in canonical JSON."""

    def __init__(self, costs: Mapping[str, int]) -> None:
        self._costs = dict(costs)

    def estimate(self, text: str) -> int:
        for name, cost in self._costs.items():
            if f'"{name}"' in text:
                return cost
        return 1


def system_message() -> Message:
    return Message(role=MessageRole.SYSTEM, content=(TextContent(text=POLICY),))


def user_message() -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=OBJECTIVE),))


def schema(name: str, description: str = "") -> ProviderToolSchema:
    return ProviderToolSchema(
        name=name,
        description=description,
        parameters={"type": "object", "properties": {"text": {"type": "string"}}},
    )


def request(
    schemas: tuple[ProviderToolSchema, ...],
    costs: Mapping[str, int],
    *,
    schema_budget: int,
    required_tool_names: tuple[str, ...] = (),
    settings: RuntimeContextSettings | None = None,
) -> AssembledRequest:
    # Policy and objective each estimate as one token; reserve five tokens.
    return assemble_request_context(
        [system_message(), user_message()],
        model_context_tokens=2 + schema_budget + 5,
        reserved_output_tokens=5,
        tool_schemas=schemas,
        required_tool_names=required_tool_names,
        settings=settings,
        estimator=FixedSchemaCostEstimator(costs),
    )


def test_optional_dependency_closure_is_admitted_atomically() -> None:
    alpha = schema("alpha.tool")
    beta = schema("beta.tool")
    settings = RuntimeContextSettings(tool_dependencies={"alpha.tool": ("beta.tool",)})

    # alpha needs beta (6 + 6 = 12) which does not fit the 10-token schema
    # budget. alpha is omitted whole; beta remains independently eligible.
    assembled = request(
        (alpha, beta), {"alpha.tool": 6, "beta.tool": 6}, schema_budget=10, settings=settings
    )
    assert [item.name for item in assembled.tool_schemas] == ["beta.tool"]
    assert assembled.compiled.tool_schema_refs == ("beta.tool",)
    assert "alpha.tool" not in assembled.compiled.tool_schema_refs
    assert "s0000" in assembled.compiled.omitted_refs

    # With exactly 12 tokens both are admitted together.
    assembled = request(
        (alpha, beta), {"alpha.tool": 6, "beta.tool": 6}, schema_budget=12, settings=settings
    )
    assert [item.name for item in assembled.tool_schemas] == ["alpha.tool", "beta.tool"]
    assert assembled.compiled.omitted_refs == ()


def test_transitive_dependency_closure_is_atomic_and_deterministic() -> None:
    alpha = schema("alpha.tool")
    beta = schema("beta.tool")
    gamma = schema("gamma.tool")
    costs = {"alpha.tool": 4, "beta.tool": 4, "gamma.tool": 4}
    settings = RuntimeContextSettings(
        tool_dependencies={
            "alpha.tool": ("beta.tool",),
            "beta.tool": ("gamma.tool",),
        }
    )

    fits = request((alpha, beta, gamma), costs, schema_budget=12, settings=settings)
    assert [item.name for item in fits.tool_schemas] == ["alpha.tool", "beta.tool", "gamma.tool"]
    assert fits.compiled.omitted_refs == ()

    tight = request((alpha, beta, gamma), costs, schema_budget=11, settings=settings)
    # alpha's complete closure (12) is omitted; beta's own closure (8) fits.
    assert [item.name for item in tight.tool_schemas] == ["beta.tool", "gamma.tool"]
    assert tight.compiled.tool_schema_refs == ("beta.tool", "gamma.tool")
    assert tight.compiled.omitted_refs == ("s0000",)

    repeated = request((alpha, beta, gamma), costs, schema_budget=11, settings=settings)
    assert repeated.compiled.context_hash == tight.compiled.context_hash
    assert repeated.tool_schemas == tight.tool_schemas


def test_shared_dependency_is_costed_once() -> None:
    alpha = schema("alpha.request")
    beta = schema("beta.request")
    shared = schema("shared.core")
    settings = RuntimeContextSettings(
        tool_dependencies={
            "alpha.request": ("shared.core",),
            "beta.request": ("shared.core",),
        }
    )
    assembled = request(
        (alpha, beta, shared),
        {"alpha.request": 3, "beta.request": 3, "shared.core": 4},
        schema_budget=10,
        settings=settings,
    )
    assert [item.name for item in assembled.tool_schemas] == [
        "alpha.request",
        "beta.request",
        "shared.core",
    ]
    assert assembled.compiled.omitted_refs == ()


def test_dependency_admitted_earlier_or_required_is_not_costed_twice() -> None:
    dependency = schema("alpha.dep")
    user = schema("zeta.user")
    settings = RuntimeContextSettings(tool_dependencies={"zeta.user": ("alpha.dep",)})

    # alpha.dep ranks first and is admitted on its own; zeta.user then costs
    # only its own schema.
    assembled = request(
        (user, dependency),
        {"alpha.dep": 2, "zeta.user": 2},
        schema_budget=4,
        settings=settings,
    )
    assert [item.name for item in assembled.tool_schemas] == ["zeta.user", "alpha.dep"]

    mandatory = request(
        (user, dependency),
        {"alpha.dep": 4, "zeta.user": 3},
        schema_budget=7,
        required_tool_names=("alpha.dep",),
        settings=settings,
    )
    assert [item.name for item in mandatory.tool_schemas] == ["zeta.user", "alpha.dep"]
    assert mandatory.compiled.omitted_refs == ()


def test_optional_tool_with_missing_dependency_is_never_disclosed_or_promoted() -> None:
    alpha = schema("alpha.tool")
    beta = schema("beta.tool")
    gamma = schema("gamma.tool")
    settings = RuntimeContextSettings(
        tool_dependencies={
            "alpha.tool": ("forbidden.tool",),
            "gamma.tool": ("beta.tool",),
            "beta.tool": ("forbidden.tool",),
        }
    )
    assembled = request(
        (alpha, beta, gamma),
        {"alpha.tool": 1, "beta.tool": 2, "gamma.tool": 1},
        schema_budget=10,
        settings=settings,
    )
    assert assembled.tool_schemas == ()
    # gamma depends on beta which depends on the forbidden tool, so beta and
    # gamma are both structurally ineligible and the forbidden name is never
    # disclosed.
    assert assembled.compiled.tool_schema_refs == ()
    assert "forbidden.tool" not in assembled.compiled.model_dump_json()
    assert "beta.tool" not in assembled.compiled.tool_schema_refs
    assert "gamma.tool" not in assembled.compiled.tool_schema_refs


def test_authorized_optional_tool_without_missing_dependencies_still_admitted() -> None:
    alpha = schema("alpha.tool")
    beta = schema("beta.tool")
    settings = RuntimeContextSettings(tool_dependencies={"alpha.tool": ("forbidden.tool",)})
    assembled = request(
        (alpha, beta), {"alpha.tool": 1, "beta.tool": 2}, schema_budget=5, settings=settings
    )
    assert [item.name for item in assembled.tool_schemas] == ["beta.tool"]
    assert assembled.compiled.tool_schema_refs == ("beta.tool",)
    assert "forbidden.tool" not in assembled.compiled.model_dump_json()


def test_mandatory_missing_dependency_refuses_generically() -> None:
    alpha = schema("alpha.tool")
    beta = schema("beta.tool")
    settings = RuntimeContextSettings(
        tool_dependencies={
            "alpha.tool": ("beta.tool",),
            "beta.tool": ("forbidden.tool",),
        }
    )
    with pytest.raises(ContextContractError) as caught:
        request(
            (alpha, beta),
            {"alpha.tool": 2, "beta.tool": 2},
            schema_budget=20,
            required_tool_names=("alpha.tool",),
            settings=settings,
        )
    message = str(caught.value)
    assert "forbidden.tool" not in message
    assert "alpha.tool" not in message
    assert "beta.tool" not in message


def test_mandatory_closure_is_expanded_before_budget_check() -> None:
    alpha = schema("alpha.tool")
    beta = schema("beta.tool")
    settings = RuntimeContextSettings(tool_dependencies={"alpha.tool": ("beta.tool",)})
    costs = {"alpha.tool": 4, "beta.tool": 4}

    # A 5-token schema budget would fit required alpha alone and omit optional
    # beta; expanding mandatory closure makes the request fail instead.
    with pytest.raises(ContextBudgetExceededError):
        request(
            (alpha, beta),
            costs,
            schema_budget=5,
            required_tool_names=("alpha.tool",),
            settings=settings,
        )

    expanded = request(
        (alpha, beta),
        costs,
        schema_budget=8,
        required_tool_names=("alpha.tool",),
        settings=settings,
    )
    assert [item.name for item in expanded.tool_schemas] == ["alpha.tool", "beta.tool"]
    required_ids = {
        segment.segment_id
        for segment in expanded.compiled.ordered_segments
        if segment.kind.value == "tool_schema" and segment.required
    }
    assert len(required_ids) == 2


def test_relevant_cycles_and_unbounded_graphs_are_refused() -> None:
    alpha = schema("alpha.tool")
    beta = schema("beta.tool")
    cycle = RuntimeContextSettings(
        tool_dependencies={"alpha.tool": ("beta.tool",), "beta.tool": ("alpha.tool",)}
    )
    with pytest.raises(ContextContractError) as caught:
        request((alpha, beta), {"alpha.tool": 1, "beta.tool": 1}, schema_budget=10, settings=cycle)
    assert "alpha.tool" not in str(caught.value)
    assert "beta.tool" not in str(caught.value)

    self_cycle = RuntimeContextSettings(tool_dependencies={"alpha.tool": ("alpha.tool",)})
    with pytest.raises(ContextContractError):
        request((alpha,), {"alpha.tool": 1}, schema_budget=10, settings=self_cycle)

    chain = tuple(schema(f"tool{index:02d}") for index in range(18))
    chain_settings = RuntimeContextSettings(
        tool_dependencies={f"tool{index:02d}": (f"tool{index + 1:02d}",) for index in range(17)}
    )
    with pytest.raises(ContextContractError):
        request(chain, {}, schema_budget=100, settings=chain_settings)


def test_unrelated_dependency_metadata_does_not_block_or_change_disclosure() -> None:
    alpha = schema("alpha.tool")
    beta = schema("beta.tool")
    costs = {"alpha.tool": 2, "beta.tool": 2}
    baseline = request((alpha, beta), costs, schema_budget=4)
    unrelated = request(
        (alpha, beta),
        costs,
        schema_budget=4,
        settings=RuntimeContextSettings(
            tool_dependencies={
                "unrelated.one": ("unrelated.two",),
                "unrelated.two": ("unrelated.one",),
            }
        ),
    )
    assert unrelated.tool_schemas == baseline.tool_schemas
    assert unrelated.compiled.context_hash == baseline.compiled.context_hash


@pytest.mark.parametrize(
    "dependencies",
    [
        ["not", "a", "mapping"],
        {"not a tool": ("alpha.tool",)},
        {"alpha.tool": "alpha.tool"},
        {"alpha.tool": ("bad dependency",)},
        {"alpha.tool": (123,)},
        {"alpha.tool": tuple(f"tool{index}" for index in range(17))},
        {f"tool{index}": ("alpha.tool",) for index in range(129)},
    ],
)
def test_invalid_or_excessive_dependency_metadata_is_refused(dependencies: object) -> None:
    with pytest.raises(ValidationError):
        RuntimeContextSettings(tool_dependencies=dependencies)  # type: ignore[arg-type]


def test_context_rechecks_dependency_metadata_after_settings_are_copied() -> None:
    settings = RuntimeContextSettings().model_copy(
        update={"tool_dependencies": {"alpha.tool": ("bad dependency",)}}
    )
    with pytest.raises(ContextContractError, match="host metadata contract"):
        request(
            (schema("alpha.tool"),),
            {"alpha.tool": 1},
            schema_budget=10,
            settings=settings,
        )


def test_no_dependency_metadata_preserves_order_hash_and_schemas() -> None:
    alpha = schema("alpha.tool", "Read a report")
    beta = schema("beta.tool", "Generic helper")
    gamma = schema("gamma.tool", "Helper")
    schemas = (alpha, beta, gamma)
    costs = {"alpha.tool": 3, "beta.tool": 2, "gamma.tool": 2}
    plain = request(schemas, costs, schema_budget=5)
    empty = request(schemas, costs, schema_budget=5, settings=RuntimeContextSettings())
    explicit_empty = request(
        schemas,
        costs,
        schema_budget=5,
        settings=RuntimeContextSettings(tool_dependencies={}),
    )
    assert plain.tool_schemas == empty.tool_schemas == explicit_empty.tool_schemas
    assert (
        plain.compiled.context_hash
        == empty.compiled.context_hash
        == explicit_empty.compiled.context_hash
    )
    assert plain.compiled.omitted_refs == empty.compiled.omitted_refs
    assert [item.name for item in plain.tool_schemas] == ["alpha.tool", "beta.tool"]
    assert plain.tool_schemas == (alpha, beta)
