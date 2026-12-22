"""Retry with exponential backoff + full jitter, and a small per-key circuit breaker."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TypeVar

T = TypeVar("T")


def backoff_delay(attempt: int, base: float = 0.2, cap: float = 10.0, rng: random.Random | None = None) -> float:
    """Full-jitter exponential backoff: uniform(0, min(cap, base * 2**attempt))."""
    r = rng or random
    return r.uniform(0, min(cap, base * (2**attempt)))


async def retry_async(
    fn: Callable[[], Awaitable[T]],
    *,
    retry_on: tuple[type[BaseException], ...],
    attempts: int = 3,
    base: float = 0.2,
    cap: float = 5.0,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> T:
    last: BaseException | None = None
    for attempt in range(attempts):
        try:
            return await fn()
        except retry_on as exc:
            last = exc
            if attempt == attempts - 1:
                break
            await sleep(backoff_delay(attempt, base, cap))
    assert last is not None
    raise last


class CircuitOpen(Exception):
    pass


@dataclass
class CircuitBreaker:
    """Closed -> open after ``threshold`` consecutive failures; half-open after ``reset_after`` s."""

    threshold: int = 5
    reset_after: float = 30.0
    clock: Callable[[], float] = time.monotonic
    _failures: dict[str, int] = field(default_factory=dict)
    _opened_at: dict[str, float] = field(default_factory=dict)

    def allow(self, key: str) -> bool:
        opened = self._opened_at.get(key)
        if opened is None:
            return True
        if self.clock() - opened >= self.reset_after:
            return True  # half-open: let one probe through
        return False

    def check(self, key: str) -> None:
        if not self.allow(key):
            raise CircuitOpen(key)

    def record_success(self, key: str) -> None:
        self._failures.pop(key, None)
        self._opened_at.pop(key, None)

    def record_failure(self, key: str) -> None:
        n = self._failures.get(key, 0) + 1
        self._failures[key] = n
        if n >= self.threshold:
            self._opened_at[key] = self.clock()

    def state(self, key: str) -> str:
        if key not in self._opened_at:
            return "closed"
        return "half_open" if self.allow(key) else "open"
