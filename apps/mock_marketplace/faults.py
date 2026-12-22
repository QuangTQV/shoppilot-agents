"""API-side fault injection and per-app rate limiting for the mock."""

from __future__ import annotations

import asyncio
import time

from fastapi.responses import JSONResponse

from mock_marketplace.state import MockState


class AppRateLimiter:
    def __init__(self) -> None:
        self.buckets: dict[str, tuple[float, float]] = {}

    def allow(self, key: str, rate: float, burst: float) -> bool:
        now = time.monotonic()
        tokens, ts = self.buckets.get(key, (burst, now))
        tokens = min(burst, tokens + (now - ts) * rate)
        if tokens < 1:
            self.buckets[key] = (tokens, now)
            return False
        self.buckets[key] = (tokens - 1, now)
        return True


async def inject(state: MockState, limiter: AppRateLimiter, app_key: str, *, platform: str) -> JSONResponse | None:
    """Return an error response to short-circuit the handler, or None to continue."""
    f = state.faults
    if not limiter.allow(f"{platform}:{app_key}", f.rate_limit_per_sec, f.rate_limit_burst) or (
        f.p_429 and state.rng.random() < f.p_429
    ):
        return JSONResponse(
            {"error": "error_too_many_request", "code": 36009004, "message": "rate limited"},
            status_code=429,
            headers={"Retry-After": f"{f.retry_after}"},
        )
    if f.p_5xx and state.rng.random() < f.p_5xx:
        return JSONResponse({"error": "error_server", "code": 50000, "message": "internal"}, status_code=503)
    if f.p_timeout and state.rng.random() < f.p_timeout:
        await asyncio.sleep(f.timeout_seconds)
    if f.p_expire_token and state.rng.random() < f.p_expire_token:
        state.expire_all_access_tokens()
    return None


def page_size(state: MockState, requested: int) -> int:
    if state.faults.partial_page_size:
        return max(1, min(requested, state.faults.partial_page_size))
    return requested
