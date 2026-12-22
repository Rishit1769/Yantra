"""Benchmark profiles for the YANTRA performance harness.

Profiles encode duration/protocol presets. The targets in dream_build.md are
candidate thresholds, not claimed results; the profiles only decide how long
and how many trials a local run performs.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True, slots=True)
class Profile:
    name: str
    description: str
    cold_trials: int
    warm_trials: int
    warmup_seconds: float
    idle_seconds: float
    sample_interval_seconds: float
    active_seconds: float
    dag_repeats: int
    dag_fanout: int
    dag_task_seconds: float
    storage_events: int
    storage_latency_tasks: int
    soak_seconds: float

    def as_dict(self) -> dict[str, object]:
        return dict(asdict(self))


QUICK = Profile(
    name="quick",
    description="Short CI smoke profile; not a substitute for the initial protocol.",
    cold_trials=2,
    warm_trials=3,
    warmup_seconds=0.1,
    idle_seconds=1.0,
    sample_interval_seconds=0.2,
    active_seconds=0.5,
    dag_repeats=1,
    dag_fanout=4,
    dag_task_seconds=0.02,
    storage_events=40,
    storage_latency_tasks=8,
    soak_seconds=0.0,
)

INITIAL = Profile(
    name="initial",
    description=(
        "Initial protocol from dream_build.md §29.3: warmed five-minute idle "
        "window, five cold/warm trials, active mock-agent workload and bounded "
        "DAG/storage checks."
    ),
    cold_trials=5,
    warm_trials=5,
    warmup_seconds=5.0,
    idle_seconds=300.0,
    sample_interval_seconds=1.0,
    active_seconds=30.0,
    dag_repeats=3,
    dag_fanout=4,
    dag_task_seconds=0.1,
    storage_events=1000,
    storage_latency_tasks=100,
    soak_seconds=0.0,
)

EXTENDED = Profile(
    name="extended",
    description=(
        "Extended protocol from dream_build.md §29.7: 10 trials, 30-minute "
        "active window and 24-hour soak. Documented for dedicated hosts; not "
        "run by the unit test suite."
    ),
    cold_trials=10,
    warm_trials=10,
    warmup_seconds=5.0,
    idle_seconds=300.0,
    sample_interval_seconds=1.0,
    active_seconds=1800.0,
    dag_repeats=10,
    dag_fanout=4,
    dag_task_seconds=0.1,
    storage_events=10000,
    storage_latency_tasks=100,
    soak_seconds=86400.0,
)

PROFILES: dict[str, Profile] = {
    QUICK.name: QUICK,
    INITIAL.name: INITIAL,
    EXTENDED.name: EXTENDED,
}


def get_profile(name: str) -> Profile:
    """Return one built-in profile or raise ValueError for an unknown name."""
    profile = PROFILES.get(name)
    if profile is None:
        choices = ", ".join(sorted(PROFILES))
        raise ValueError(f"unknown profile {name!r}; choose one of: {choices}")
    return profile
