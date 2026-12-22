"""Summary statistics used by the benchmark harness.

All percentile calculations use the nearest-rank definition so a small sample
still has a deterministic worst-case value: the p95 of a five-element sample is
the fifth ordered element, never an interpolated value between neighbours.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence


def percentile(values: Sequence[float], q: float) -> float:
    """Return the nearest-rank percentile ``q`` (0..100) of non-empty values."""
    if not values:
        raise ValueError("percentile requires at least one value")
    if not 0.0 <= q <= 100.0 or math.isnan(q):
        raise ValueError("percentile q must be between 0 and 100")
    ordered = sorted(float(value) for value in values)
    rank = math.ceil((q / 100.0) * len(ordered))
    index = min(max(rank - 1, 0), len(ordered) - 1)
    return ordered[index]


def summarize(values: Sequence[float | int]) -> dict[str, float | int | None]:
    """Return count, median, p95, worst and best for a sample series."""
    if not values:
        return {"count": 0, "median": None, "p95": None, "worst": None, "best": None}
    floats = [float(value) for value in values]
    return {
        "count": len(floats),
        "median": float(statistics.median(floats)),
        "p95": percentile(floats, 95.0),
        "worst": max(floats),
        "best": min(floats),
    }


def summarize_optional(values: Sequence[float | int | None]) -> dict[str, float | int | None]:
    """Summarize only the non-null values; an all-null series has no statistics."""
    present = [value for value in values if value is not None]
    return summarize(present)
