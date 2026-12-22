"""Versioned in-memory fixtures for offline evaluation.

Evaluation never touches external services by default. External write effects
are confined to fixture storage so cases remain reproducible and disposable.
"""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import BaseModel, ConfigDict, Field

from yantra.evaluation.errors import EvaluationFixtureError


class EvaluationFixture(BaseModel):
    """Versioned fixture content referenced by evaluation cases."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    fixture_id: str = Field(min_length=1, max_length=256)
    version: str = Field(min_length=1, max_length=128)
    content: str


class FixtureStore:
    """In-memory store resolving ``fixture_id`` or ``fixture_id@version`` refs."""

    def __init__(self, fixtures: Iterable[EvaluationFixture] = ()) -> None:
        self._versions: dict[str, dict[str, EvaluationFixture]] = {}
        self._writes: list[tuple[str, str]] = []
        for fixture in fixtures:
            self.add(fixture)

    def add(self, fixture: EvaluationFixture) -> None:
        """Register one fixture version; duplicate ids are rejected."""
        versions = self._versions.setdefault(fixture.fixture_id, {})
        if fixture.version in versions:
            raise EvaluationFixtureError(
                f"fixture {fixture.fixture_id}@{fixture.version} is already registered"
            )
        versions[fixture.version] = fixture

    def resolve(self, ref: str) -> EvaluationFixture:
        """Resolve a fixture reference or raise a typed fixture error."""
        if not ref:
            raise EvaluationFixtureError("fixture reference must be non-empty")
        fixture_id, separator, version = ref.partition("@")
        versions = self._versions.get(fixture_id)
        if not versions:
            raise EvaluationFixtureError(f"unknown fixture: {fixture_id}")
        if separator:
            fixture = versions.get(version)
            if fixture is None:
                raise EvaluationFixtureError(f"unknown fixture version: {fixture_id}@{version}")
            return fixture
        if len(versions) != 1:
            raise EvaluationFixtureError(f"fixture {fixture_id} requires an explicit version")
        return next(iter(versions.values()))

    def record_external_write(self, ref: str, payload: str) -> str:
        """Record a fixture-only external write and return an evidence reference.

        No external system is contacted; the payload stays inside this store.
        """
        fixture = self.resolve(ref)
        index = len(self._writes)
        self._writes.append((f"{fixture.fixture_id}@{fixture.version}", payload))
        return f"fixture-write:{fixture.fixture_id}@{fixture.version}:{index}"

    @property
    def writes(self) -> tuple[tuple[str, str], ...]:
        """Immutable snapshot of fixture-only writes."""
        return tuple(self._writes)
