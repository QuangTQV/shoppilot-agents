"""Redis client, token-bucket rate limiter and single-flight lock."""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from redis.asyncio import Redis

from app.core.config import get_settings

_client: Redis | None = None


def get_redis() -> Redis:
    global _client
    if _client is None:
        _client = Redis.from_url(get_settings().redis_url, decode_responses=True)
    return _client


def set_redis(client: Redis | None) -> None:
    """Test hook (fakeredis)."""
    global _client
    _client = client


# Token bucket: KEYS[1]=bucket, ARGV = capacity, refill_per_sec, now, cost.
# Returns {allowed(0/1), retry_after_ms}.
_TOKEN_BUCKET_LUA = """
local cap = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])
local data = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(data[1]) or cap
local ts = tonumber(data[2]) or now
tokens = math.min(cap, tokens + (now - ts) * rate)
local allowed = 0
local retry_ms = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  retry_ms = math.ceil((cost - tokens) / rate * 1000)
end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', KEYS[1], math.ceil(cap / rate) + 1)
return {allowed, retry_ms}
"""


class TokenBucket:
    """Per-key token bucket stored in Redis, so all workers share one budget per connection."""

    def __init__(self, redis: Redis, capacity: float, refill_per_sec: float, prefix: str = "rl") -> None:
        self.redis = redis
        self.capacity = capacity
        self.rate = refill_per_sec
        self.prefix = prefix

    async def try_acquire(self, key: str, cost: float = 1.0) -> tuple[bool, float]:
        result: Any = await self.redis.eval(
            _TOKEN_BUCKET_LUA, 1, f"{self.prefix}:{key}", self.capacity, self.rate, time.time(), cost
        )
        allowed, retry_ms = int(result[0]), int(result[1])
        return allowed == 1, retry_ms / 1000.0

    async def acquire(self, key: str, cost: float = 1.0, max_wait: float = 10.0) -> None:
        waited = 0.0
        while True:
            ok, retry_after = await self.try_acquire(key, cost)
            if ok:
                return
            if waited + retry_after > max_wait:
                raise TimeoutError(f"rate limit wait exceeded for {key}")
            await asyncio.sleep(retry_after)
            waited += retry_after


_RELEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) else return 0 end
"""


@asynccontextmanager
async def redis_lock(
    redis: Redis, name: str, *, ttl: float = 30.0, wait: float = 30.0, poll: float = 0.05
) -> AsyncIterator[None]:
    """Mutual exclusion across processes. Owner token prevents releasing someone else's lock."""
    token = secrets.token_hex(16)
    deadline = time.monotonic() + wait
    key = f"lock:{name}"
    while not await redis.set(key, token, nx=True, px=int(ttl * 1000)):
        if time.monotonic() > deadline:
            raise TimeoutError(f"could not acquire lock {name}")
        await asyncio.sleep(poll)
    try:
        yield
    finally:
        await redis.eval(_RELEASE_LUA, 1, key, token)
