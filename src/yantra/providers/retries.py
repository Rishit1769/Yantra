"""Bounded retry policy for provider calls; defaults to no paid retries."""

from __future__ import annotations

import asyncio
import math
import random
import time
from collections.abc import Callable
from dataclasses import dataclass

from yantra.core.errors import ProviderError, ProviderRateLimitError

RandomSource = Callable[[float, float], float]


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Retry budget, backoff and server-directed delays for one provider attempt.

    `retry_accepted` is opt-in because a timeout or transport failure after the
    request may have been accepted is an ambiguous duplicate-charge risk.
    `random_source` is an injectable `uniform(low, high)` seam for tests.
    """

    max_attempts: int = 1
    base_delay_seconds: float = 0.25
    max_delay_seconds: float = 4.0
    retry_accepted: bool = False
    random_source: RandomSource | None = None

    def __post_init__(self) -> None:
        if not 1 <= self.max_attempts <= 5:
            raise ValueError("max_attempts must be in [1, 5]")
        for name, value in (
            ("base_delay_seconds", self.base_delay_seconds),
            ("max_delay_seconds", self.max_delay_seconds),
        ):
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and non-negative")
        if self.max_delay_seconds < self.base_delay_seconds:
            raise ValueError("retry delays must satisfy max_delay_seconds >= base_delay_seconds")

    def can_retry(
        self,
        error: ProviderError,
        attempt: int,
        *,
        remaining_seconds: float | None = None,
    ) -> bool:
        """Allow only explicit retryable, pre-acceptance errors within budget."""
        if attempt >= self.max_attempts or not error.retryable:
            return False
        if error.accepted and not self.retry_accepted:
            return False
        return remaining_seconds is None or remaining_seconds > 0

    def delay_for(self, error: ProviderError, attempt: int) -> float:
        """Return the wait before the next attempt without truncating Retry-After."""
        exponent = max(attempt, 1) - 1
        backoff = min(self.base_delay_seconds * (2**exponent), self.max_delay_seconds)
        delay = self._uniform(backoff / 2, backoff) if backoff > 0 else 0.0
        if isinstance(error, ProviderRateLimitError) and error.retry_after_seconds is not None:
            # A server Retry-After is a minimum, even beyond the local backoff cap.
            return max(delay, error.retry_after_seconds)
        return delay

    def _uniform(self, low: float, high: float) -> float:
        source = self.random_source or random.uniform
        value = float(source(low, high))
        if not math.isfinite(value):
            raise ValueError("random source must return a finite value")
        return min(max(value, low), high)

    async def wait(
        self,
        error: ProviderError,
        attempt: int,
        *,
        remaining_seconds: float | None = None,
    ) -> bool:
        """Sleep before the next attempt; return False when it cannot fit the deadline."""
        delay = self.delay_for(error, attempt)
        if remaining_seconds is not None and delay >= remaining_seconds:
            return False
        if delay > 0:
            # A timer may fire up to one clock tick early (about 16 ms on Windows).
            # The delay is a minimum, notably for a server's Retry-After, so wait it out.
            loop = asyncio.get_running_loop()
            resolution = time.get_clock_info("monotonic").resolution
            deadline = loop.time() + delay
            await asyncio.sleep(delay)
            while (short := deadline - loop.time()) > 0:
                await asyncio.sleep(max(short, resolution))
        return True
