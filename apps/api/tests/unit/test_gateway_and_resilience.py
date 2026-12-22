"""LLM gateway (routing, local_only, fallback, structured repair, cache) and resilience primitives."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from app.core.resilience import CircuitBreaker, backoff_delay, retry_async
from app.llm.gateway import GatewayConfig, LLMGateway
from app.llm.providers.fake import FakeProvider, classify_intent, fake_embed
from app.llm.types import ChatMessage, ChatRequest, ChatResponse, LLMUnavailable


class Down:
    name = "down"
    is_local = True

    def __init__(self) -> None:
        self.calls = 0

    async def chat(self, req: ChatRequest) -> ChatResponse:
        self.calls += 1
        raise LLMUnavailable("down")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise LLMUnavailable("down")


class Cloud(FakeProvider):
    name = "cloud"
    is_local = False


def cfg(provider: str, fallback: list[str], local_only: bool = True, cache: bool = False) -> GatewayConfig:
    return GatewayConfig(
        providers={},
        profile={"default": {"provider": provider, "fallback": fallback}},
        tasks={"t": {"local_only": local_only, "cache": cache, "max_tokens": 100}},
        prices={"fake-1": {"in": 1.0, "out": 2.0}},
    )


async def no_sleep(_: float) -> None:
    return None


def req(text: str = "xin chào") -> ChatRequest:
    return ChatRequest(task="t", messages=[ChatMessage(role="user", content=text)])


async def test_fallback_chain_and_retries() -> None:
    down = Down()
    gw = LLMGateway(cfg("down", ["fake"]), {"down": down, "fake": FakeProvider()}, attempts=2, sleep=no_sleep)
    resp = await gw.chat(req())
    assert resp.provider == "fake" and down.calls == 2


async def test_local_only_task_never_reaches_cloud_provider() -> None:
    cloud = Cloud()
    gw = LLMGateway(cfg("cloud", ["fake"], local_only=True), {"cloud": cloud, "fake": FakeProvider()}, sleep=no_sleep)
    resp = await gw.chat(req())
    assert resp.provider == "fake" and cloud.calls == []
    gw2 = LLMGateway(cfg("cloud", [], local_only=True), {"cloud": cloud}, sleep=no_sleep)
    with pytest.raises(LLMUnavailable):
        await gw2.chat(req())


async def test_circuit_breaker_skips_failing_provider() -> None:
    down = Down()
    breaker = CircuitBreaker(threshold=2, reset_after=60)
    gw = LLMGateway(
        cfg("down", ["fake"]), {"down": down, "fake": FakeProvider()}, breaker=breaker, attempts=1, sleep=no_sleep
    )
    for _ in range(4):
        await gw.chat(req())
    assert down.calls == 2 and breaker.state("down") == "open"


class Out(BaseModel):
    intent: str


async def test_structured_output_one_repair_retry() -> None:
    script = [ChatResponse(text="không phải JSON"), ChatResponse(text='{"intent": "complaint"}')]
    fake = FakeProvider(script=script)
    gw = LLMGateway(cfg("fake", []), {"fake": fake}, sleep=no_sleep)
    out, _ = await gw.structured(req(), Out)
    assert out.intent == "complaint" and len(fake.calls) == 2


async def test_cost_estimated_from_price_table() -> None:
    gw = LLMGateway(cfg("fake", []), {"fake": FakeProvider()}, sleep=no_sleep)
    resp = await gw.chat(req("x" * 400))
    assert resp.cost_usd == pytest.approx((resp.usage.tokens_in * 1 + resp.usage.tokens_out * 2) / 1e6)


class DictCache:
    def __init__(self) -> None:
        self.d: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.d.get(key)

    async def set(self, key: str, value: str, ex: int) -> Any:
        self.d[key] = value


async def test_response_cache_for_deterministic_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import config

    monkeypatch.setattr(config.get_settings(), "llm_cache_enabled", True)
    fake = FakeProvider()
    gw = LLMGateway(cfg("fake", [], cache=True), {"fake": fake}, cache=DictCache(), sleep=no_sleep)
    a = await gw.chat(req())
    b = await gw.chat(req())
    assert not a.cached and b.cached and len(fake.calls) == 1


def test_fake_provider_rules_are_deterministic() -> None:
    assert classify_intent("Shop ơi đơn của mình đang ở đâu rồi?") == "where_is_order"
    assert classify_intent("Mình muốn trả hàng và hoàn tiền") == "refund_request"
    assert fake_embed("chính sách đổi trả") == fake_embed("chính sách đổi trả")
    assert len(fake_embed("x")) == 1024


def test_backoff_and_breaker() -> None:
    import random

    rng = random.Random(1)
    assert all(0 <= backoff_delay(a, 0.1, 1.0, rng) <= min(1.0, 0.1 * 2**a) for a in range(10))
    now = [0.0]
    br = CircuitBreaker(threshold=2, reset_after=10, clock=lambda: now[0])
    br.record_failure("p")
    assert br.allow("p")
    br.record_failure("p")
    assert not br.allow("p")
    now[0] = 11
    assert br.state("p") == "half_open"
    br.record_success("p")
    assert br.state("p") == "closed"


async def test_retry_async() -> None:
    n = {"c": 0}

    async def flaky() -> str:
        n["c"] += 1
        if n["c"] < 3:
            raise ConnectionError
        return "ok"

    assert await retry_async(flaky, retry_on=(ConnectionError,), attempts=3, sleep=no_sleep) == "ok"


async def test_openai_compatible_provider_sends_configured_extra_body() -> None:
    import json as _json

    import httpx

    from app.llm.providers.openai_compatible import OpenAICompatibleProvider

    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(_json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1},
            },
        )

    p = OpenAICompatibleProvider(
        name="openrouter",
        base_url="http://llm.test/v1",
        default_model="qwen/qwen3.5-9b",
        extra_body={"reasoning": {"enabled": False}},
        transport=httpx.MockTransport(handler),
    )
    r = await p.chat(ChatRequest(task="cs_reply", messages=[ChatMessage(role="user", content="hi")], max_tokens=50))
    assert r.text == "ok"
    assert seen["reasoning"] == {"enabled": False} and seen["model"] == "qwen/qwen3.5-9b" and seen["max_tokens"] == 50


async def test_openai_compatible_stream_parses_text_and_tool_call_deltas() -> None:
    import json as _json

    import httpx

    from app.llm.providers.openai_compatible import OpenAICompatibleProvider

    chunks = [
        {"choices": [{"delta": {"content": "Xin "}}]},
        {"choices": [{"delta": {"content": "chào"}}]},
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "id": "c1", "function": {"name": "get_order", "arguments": '{"platform_'}}
                        ]
                    }
                }
            ]
        },
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'order_id": "X1"}'}}]}}]},
        {"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 4}},
    ]
    sse = "".join(f"data: {_json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(_json.loads(request.content))
        return httpx.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"})

    p = OpenAICompatibleProvider(
        name="x", base_url="http://llm.test/v1", default_model="m", transport=httpx.MockTransport(handler)
    )
    deltas: list[str] = []

    async def on_delta(t: str) -> None:
        deltas.append(t)

    r = await p.chat_stream(
        ChatRequest(task="operator_chat", messages=[ChatMessage(role="user", content="hi")]), on_delta
    )
    assert seen["stream"] is True
    assert deltas == ["Xin ", "chào"] and r.text == "Xin chào"
    assert r.tool_calls[0].name == "get_order" and r.tool_calls[0].arguments == {"platform_order_id": "X1"}
    assert (r.usage.tokens_in, r.usage.tokens_out) == (9, 4)


async def test_gateway_delivers_one_delta_for_non_streaming_providers() -> None:
    class Plain:
        name = "plain"
        is_local = True

        async def chat(self, req: ChatRequest) -> ChatResponse:
            return ChatResponse(text="toàn bộ câu trả lời", model="m")

        async def embed(self, texts: list[str]) -> list[list[float]]:
            return []

    cfg = GatewayConfig(
        providers={"plain": {"type": "x", "local": True}},
        profile={"default": {"provider": "plain"}},
        tasks={"operator_chat": {"local_only": True}},
    )
    gw = LLMGateway(cfg, {"plain": Plain()})
    deltas: list[str] = []

    async def on_delta(t: str) -> None:
        deltas.append(t)

    r = await gw.chat(ChatRequest(task="operator_chat", messages=[ChatMessage(role="user", content="hi")]), on_delta)
    assert deltas == ["toàn bộ câu trả lời"] and r.text == deltas[0]
