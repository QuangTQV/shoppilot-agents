"""Webhook sender with chaos knobs: duplicate, out-of-order, delay, drop, burst, invalid signature, retry on 5xx."""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from mock_marketplace.signing import shopee_webhook_sign, tiktok_webhook_sign

Sink = Callable[[str, dict[str, str], bytes], Awaitable[int]]


@dataclass
class ChaosConfig:
    p_duplicate: float = 0.0
    shuffle_window: int = 0
    p_drop: float = 0.0
    p_invalid_signature: float = 0.0
    delay_ms_max: int = 0
    burst: int = 8  # max concurrent deliveries
    max_retries_on_5xx: int = 3


@dataclass
class Delivery:
    platform: str
    url: str
    payload: dict[str, Any]
    kind: str = "order"


@dataclass
class DeliveryStats:
    generated: int = 0
    sent: int = 0
    duplicates: int = 0
    dropped: int = 0
    invalid_signature: int = 0
    retried: int = 0
    statuses: dict[str, int] = field(default_factory=dict)


def http_sink(timeout: float = 5.0) -> Sink:
    client = httpx.AsyncClient(timeout=timeout)

    async def _send(url: str, headers: dict[str, str], body: bytes) -> int:
        try:
            resp = await client.post(url, content=body, headers=headers)
            return resp.status_code
        except httpx.HTTPError:
            return 599

    return _send


class WebhookSender:
    def __init__(
        self, *, shopee_key: str, tiktok_app_key: str, tiktok_secret: str, sink: Sink, rng: random.Random
    ) -> None:
        self.shopee_key = shopee_key
        self.tiktok_app_key = tiktok_app_key
        self.tiktok_secret = tiktok_secret
        self.sink = sink
        self.rng = rng

    def sign(self, d: Delivery, body: bytes) -> dict[str, str]:
        if d.platform == "shopee":
            sig = shopee_webhook_sign(self.shopee_key, d.url, body)
        else:
            sig = tiktok_webhook_sign(self.tiktok_secret, self.tiktok_app_key, body)
        return {"Authorization": sig, "content-type": "application/json"}

    def plan(self, deliveries: list[Delivery], chaos: ChaosConfig, stats: DeliveryStats) -> list[tuple[Delivery, bool]]:
        """Apply drop/duplicate/forgery/shuffle. Returns (delivery, forged) in send order."""
        stats.generated += len(deliveries)
        out: list[tuple[Delivery, bool]] = []
        for d in deliveries:
            if chaos.p_drop and self.rng.random() < chaos.p_drop:
                stats.dropped += 1
                continue
            out.append((d, False))
            if chaos.p_duplicate and self.rng.random() < chaos.p_duplicate:
                out.append((d, False))
                stats.duplicates += 1
            if chaos.p_invalid_signature and self.rng.random() < chaos.p_invalid_signature:
                out.append((d, True))
                stats.invalid_signature += 1
        w = chaos.shuffle_window
        if w > 1:
            for start in range(0, len(out), w):
                window = out[start : start + w]
                self.rng.shuffle(window)
                out[start : start + w] = window
        return out

    async def deliver(self, deliveries: list[Delivery], chaos: ChaosConfig, stats: DeliveryStats) -> None:
        planned = self.plan(deliveries, chaos, stats)
        sem = asyncio.Semaphore(max(1, chaos.burst))

        async def one(d: Delivery, forged: bool) -> None:
            body = json.dumps(d.payload, separators=(",", ":"), ensure_ascii=False).encode()
            headers = self.sign(d, body)
            if forged:
                headers["Authorization"] = "0" * 64
            if chaos.delay_ms_max:
                await asyncio.sleep(self.rng.uniform(0, chaos.delay_ms_max) / 1000)
            async with sem:
                for attempt in range(chaos.max_retries_on_5xx + 1):
                    status = await self.sink(d.url, headers, body)
                    stats.sent += 1
                    stats.statuses[str(status)] = stats.statuses.get(str(status), 0) + 1
                    if status < 500 or forged:
                        return
                    stats.retried += 1
                    await asyncio.sleep(min(2.0, 0.05 * 2**attempt))

        # Preserve planned order for the first send of each delivery while allowing bounded concurrency.
        await asyncio.gather(*(one(d, f) for d, f in planned))
