"""Safe, typed predicate AST for workflow conditions (§15.1-§15.2).

Predicates are an explicit data structure, never a string language. There is
no ``eval``, no regular expression compiled from user input and no code
execution: a condition is only a bounded tree of comparisons over fields of
previously completed task results. Construction enforces the nesting depth
(``MAX_PREDICATE_DEPTH``) and node count (``MAX_PREDICATE_NODES``) bounds.

Evaluation uses three-valued-ish conservative rules: a missing field yields
``False`` for the leaf comparison and a type mismatch also yields ``False``.
Composite nodes are ordinary boolean combinations of their children.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

MAX_PREDICATE_DEPTH = 8
MAX_PREDICATE_NODES = 64
MAX_FIELD_PATH_SEGMENTS = 8

_TASK_ID_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
_SEGMENT_PATTERN = r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$"


class PredicateOp(StrEnum):
    """Comparison operator for a single predicate leaf."""

    EQ = "eq"
    NE = "ne"
    LT = "lt"
    LE = "le"
    GT = "gt"
    GE = "ge"
    IN = "in"


class FieldRef(BaseModel):
    """Reference to a bounded field path of a prior task's output."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(pattern=_TASK_ID_PATTERN)
    path: tuple[str, ...] = Field(min_length=1, max_length=MAX_FIELD_PATH_SEGMENTS)

    @field_validator("path")
    @classmethod
    def segments_are_bounded(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        pattern = re.compile(_SEGMENT_PATTERN)
        for segment in values:
            if pattern.fullmatch(segment) is None:
                raise ValueError("invalid field path segment")
        return values


class ComparePredicate(BaseModel):
    """Compare one field reference against a literal JSON value."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["compare"] = "compare"
    op: PredicateOp
    left: FieldRef
    right: JsonValue


class AllPredicate(BaseModel):
    """Logical conjunction over one or more child predicates."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["all"] = "all"
    items: tuple[PredicateNode, ...] = Field(min_length=1, max_length=MAX_PREDICATE_NODES)

    @model_validator(mode="after")
    def within_bounds(self) -> AllPredicate:
        _check_bounds(self)
        return self


class AnyPredicate(BaseModel):
    """Logical disjunction over one or more child predicates."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["any"] = "any"
    items: tuple[PredicateNode, ...] = Field(min_length=1, max_length=MAX_PREDICATE_NODES)

    @model_validator(mode="after")
    def within_bounds(self) -> AnyPredicate:
        _check_bounds(self)
        return self


class NotPredicate(BaseModel):
    """Logical negation of a single child predicate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["not"] = "not"
    item: PredicateNode

    @model_validator(mode="after")
    def within_bounds(self) -> NotPredicate:
        _check_bounds(self)
        return self


type PredicateNode = Annotated[
    ComparePredicate | AllPredicate | AnyPredicate | NotPredicate,
    Field(discriminator="kind"),
]

AllPredicate.model_rebuild()
AnyPredicate.model_rebuild()
NotPredicate.model_rebuild()


def _shape(pred: PredicateNode) -> tuple[int, int]:
    """Return (node_count, depth) for the predicate tree."""
    if isinstance(pred, ComparePredicate):
        return 1, 1
    if isinstance(pred, NotPredicate):
        count, depth = _shape(pred.item)
        return count + 1, depth + 1
    total = 1
    depth = 0
    for item in pred.items:
        child_count, child_depth = _shape(item)
        total += child_count
        depth = max(depth, child_depth)
    return total, depth + 1


def _check_bounds(pred: PredicateNode) -> None:
    count, depth = _shape(pred)
    if count > MAX_PREDICATE_NODES:
        raise ValueError("predicate exceeds the node bound")
    if depth > MAX_PREDICATE_DEPTH:
        raise ValueError("predicate exceeds the nesting bound")


def validate_predicate_bounds(pred: PredicateNode) -> None:
    """Raise ValueError when the predicate tree exceeds depth or node bounds."""
    _check_bounds(pred)


def predicate_field_refs(pred: PredicateNode) -> tuple[FieldRef, ...]:
    """Return every field reference in the predicate tree in traversal order."""
    if isinstance(pred, ComparePredicate):
        return (pred.left,)
    if isinstance(pred, NotPredicate):
        return predicate_field_refs(pred.item)
    refs: list[FieldRef] = []
    for item in pred.items:
        refs.extend(predicate_field_refs(item))
    return tuple(refs)


_MISSING = object()


def _resolve_field(ref: FieldRef, results: Mapping[str, JsonValue]) -> object:
    if ref.task_id not in results:
        return _MISSING
    current: object = results[ref.task_id]
    for segment in ref.path:
        if isinstance(current, Mapping):
            mapping: Mapping[str, object] = current
            if segment not in mapping:
                return _MISSING
            current = mapping[segment]
        else:
            return _MISSING
    return current


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _type_family(value: object) -> str | None:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if _is_number(value):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (list, tuple)):
        return "array"
    if isinstance(value, Mapping):
        return "object"
    return None


def _as_sequence(value: object) -> tuple[object, ...]:
    if isinstance(value, list):
        list_value: list[object] = cast(list[object], value)
        return tuple(list_value)
    if isinstance(value, tuple):
        tuple_value: tuple[object, ...] = cast(tuple[object, ...], value)
        return tuple_value
    return ()


def _as_mapping(value: object) -> Mapping[str, object]:
    if isinstance(value, Mapping):
        mapping: Mapping[object, object] = cast(Mapping[object, object], value)
        items: dict[str, object] = {}
        for key, item in mapping.items():
            if isinstance(key, str):
                items[key] = item
        return items
    return {}


def _json_equal(left: object, right: object) -> bool:
    left_family = _type_family(left)
    right_family = _type_family(right)
    if left_family is None or right_family is None or left_family != right_family:
        return False
    if left_family in ("null", "bool", "number", "string"):
        return bool(left == right)
    if left_family == "array":
        left_seq = _as_sequence(left)
        right_seq = _as_sequence(right)
        if len(left_seq) != len(right_seq):
            return False
        return all(_json_equal(a, b) for a, b in zip(left_seq, right_seq, strict=True))
    left_map = _as_mapping(left)
    right_map = _as_mapping(right)
    if set(left_map.keys()) != set(right_map.keys()):
        return False
    return all(_json_equal(left_map[key], right_map[key]) for key in left_map)


def _evaluate_compare(pred: ComparePredicate, results: Mapping[str, JsonValue]) -> bool:
    value = _resolve_field(pred.left, results)
    if value is _MISSING:
        return False
    literal: object = pred.right
    value_family = _type_family(value)
    literal_family = _type_family(literal)
    if value_family is None or literal_family is None:
        return False
    op = pred.op
    if op in (PredicateOp.EQ, PredicateOp.NE):
        if value_family != literal_family:
            return False
        equal = _json_equal(value, literal)
        return equal if op is PredicateOp.EQ else not equal
    if op in (PredicateOp.LT, PredicateOp.LE, PredicateOp.GT, PredicateOp.GE):
        if value_family not in ("number", "string") or value_family != literal_family:
            return False
        if value_family == "number":
            if not _is_number(value) or not _is_number(literal):
                return False
            left_num = float(value) if isinstance(value, (int, float)) else 0.0
            right_num = float(literal) if isinstance(literal, (int, float)) else 0.0
            if op is PredicateOp.LT:
                return left_num < right_num
            if op is PredicateOp.LE:
                return left_num <= right_num
            if op is PredicateOp.GT:
                return left_num > right_num
            return left_num >= right_num
        if not isinstance(value, str) or not isinstance(literal, str):
            return False
        if op is PredicateOp.LT:
            return value < literal
        if op is PredicateOp.LE:
            return value <= literal
        if op is PredicateOp.GT:
            return value > literal
        return value >= literal
    if op is PredicateOp.IN:
        if literal_family != "array":
            return False
        items = _as_sequence(literal)
        return any(_json_equal(value, item) for item in items)
    return False


def evaluate_predicate(pred: PredicateNode, results: Mapping[str, JsonValue]) -> bool:
    """Evaluate a validated predicate against prior task results.

    Missing fields and type mismatches evaluate to ``False``; no exception is
    raised for absent or incompatible data.
    """
    if isinstance(pred, ComparePredicate):
        return _evaluate_compare(pred, results)
    if isinstance(pred, AllPredicate):
        return all(evaluate_predicate(item, results) for item in pred.items)
    if isinstance(pred, AnyPredicate):
        return any(evaluate_predicate(item, results) for item in pred.items)
    return not evaluate_predicate(pred.item, results)
