"""Provider-agnostic LLM gateway: routing, local_only policy, retries + fallback, circuit breaker,
response cache, structured output with one repair retry, and per-call metrics/cost."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol, TypeVar

import yaml
from pydantic import BaseModel, ValidationError

from app.core.config import get_settings
from app.core.crypto import canonical_json, sha256_hex
from app.core.logging import get_logger
from app.core.resilience import CircuitBreaker, backoff_delay
from app.llm.types import ChatMessage, ChatRequest, ChatResponse, DeltaCallback, LLMError, LLMUnavailable
from app.observability import metrics

log = get_logger(__name__)
M = TypeVar("M", bound=BaseModel)


class LLMProvider(Protocol):
    name: str
    is_local: bool

    async def chat(self, req: ChatRequest) -> ChatResponse: ...
    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class ResponseCache(Protocol):
    async def get(self, key: str) -> str | None: ...
    async def set(self, key: str, value: str, ex: int) -> Any: ...


@dataclass
class Route:
    provider: str
    model: str | None
    fallback: list[str]
    local_only: bool
    cache: bool
    max_tokens: int


@dataclass
class GatewayConfig:
    providers: dict[str, dict[str, Any]]
    profile: dict[str, Any]
    tasks: dict[str, dict[str, Any]]
    prices: dict[str, dict[str, float]] = field(default_factory=dict)

    def route(self, task: str) -> Route:
        t = self.tasks.get(task, {})
        default = self.profile.get("default", {})
        spec = {**default, **self.profile.get(task, {})}
        return Route(
            provider=spec["provider"],
            model=spec.get("model"),
            fallback=list(spec.get("fallback", [])),
            local_only=bool(t.get("local_only", True)),
            cache=bool(t.get("cache", False)),
            max_tokens=int(t.get("max_tokens", 600)),
        )


def load_config(path: Path | None = None, prices_path: Path | None = None, profile: str | None = None) -> GatewayConfig:
    s = get_settings()
    raw = yaml.safe_load((path or s.llm_config_path).read_text())
    prices = yaml.safe_load((prices_path or s.prices_path).read_text()) or {}
    prof = profile or os.environ.get("SHOPPILOT_LLM_PROFILE", "offline")
    return GatewayConfig(raw["providers"], raw["profiles"][prof], raw["tasks"], prices)


def build_providers(cfg: GatewayConfig) -> dict[str, LLMProvider]:
    from app.llm.providers.fake import FakeProvider
    from app.llm.providers.openai_compatible import OpenAICompatibleProvider

    out: dict[str, LLMProvider] = {}
    for name, p in cfg.providers.items():
        if p["type"] == "fake":
            out[name] = FakeProvider()
        elif p["type"] == "openai_compatible":
            base = os.environ.get(p.get("base_url_env", ""), p.get("default_base_url", ""))
            key = os.environ.get(p.get("api_key_env", ""), "")
            model = os.environ.get(p.get("model_env", ""), "") or p.get("model", "")
            out[name] = OpenAICompatibleProvider(
                name=name,
                base_url=base,
                api_key=key,
                default_model=model,
                is_local=bool(p.get("local")),
                extra_body=p.get("extra_body"),
            )
    return out


class LLMGateway:
    def __init__(
        self,
        config: GatewayConfig,
        providers: dict[str, LLMProvider],
        *,
        cache: ResponseCache | None = None,
        breaker: CircuitBreaker | None = None,
        attempts: int = 2,
        sleep: Any = None,
    ) -> None:
        self.config = config
        self.providers = providers
        self.cache = cache if get_settings().llm_cache_enabled else None
        self.breaker = breaker or CircuitBreaker(threshold=5, reset_after=30)
        self.attempts = attempts
        import asyncio

        self._sleep = sleep or asyncio.sleep

    def _chain(self, route: Route) -> list[str]:
        chain = [route.provider, *route.fallback]
        allowed = []
        for name in chain:
            p = self.providers.get(name)
            if p is None:
                continue
            if route.local_only and not p.is_local:
                log.info("skipping non-local provider for local_only task", extra={"task": name})
                continue
            allowed.append(name)
        if not allowed:
            raise LLMUnavailable("no provider allowed for this task")
        return allowed

    def _cost(self, model: str, tokens_in: int, tokens_out: int) -> float:
        p = self.config.prices.get(model, {})
        return (tokens_in * p.get("in", 0.0) + tokens_out * p.get("out", 0.0)) / 1_000_000

    async def chat(self, req: ChatRequest, on_delta: DeltaCallback | None = None) -> ChatResponse:
        """Route, call, account. With on_delta, providers that support it stream text deltas; others deliver the
        final text in one delta. Once any delta was emitted, a failure is raised instead of silently switching
        provider mid-answer."""
        route = self.config.route(req.task)
        emitted = False

        async def relay(text: str) -> None:
            nonlocal emitted
            emitted = True
            if on_delta is not None:
                await on_delta(text)

        req = req.model_copy(update={"max_tokens": min(req.max_tokens, route.max_tokens) or route.max_tokens})
        cache_key = None
        if on_delta is None and self.cache is not None and route.cache and req.temperature == 0 and not req.tools:
            cache_key = "llm:" + sha256_hex(canonical_json(req.model_dump(exclude={"metadata"})))
            hit = await self.cache.get(cache_key)
            if hit:
                resp = ChatResponse.model_validate_json(hit)
                resp.cached = True
                return resp
        last_exc: Exception | None = None
        for name in self._chain(route):
            provider = self.providers[name]
            if not self.breaker.allow(name):
                continue
            model = route.model if name == route.provider else None
            for attempt in range(self.attempts):
                started = time.perf_counter()
                call_req = req.model_copy(update={"model": req.model or model})
                streams = on_delta is not None and hasattr(provider, "chat_stream")
                try:
                    if streams:
                        resp = await provider.chat_stream(call_req, relay)  # type: ignore[attr-defined]
                    else:
                        resp = await provider.chat(call_req)
                except LLMUnavailable as exc:
                    if emitted:
                        raise
                    last_exc = exc
                    self.breaker.record_failure(name)
                    metrics.LLM_REQUESTS.labels(name, model or "default", req.task, "error").inc()
                    if attempt + 1 < self.attempts:
                        await self._sleep(backoff_delay(attempt, 0.2, 2.0))
                    continue
                except LLMError as exc:
                    last_exc = exc
                    metrics.LLM_REQUESTS.labels(name, model or "default", req.task, "error").inc()
                    break
                self.breaker.record_success(name)
                if on_delta is not None and not streams and resp.text and not resp.tool_calls:
                    await relay(resp.text)
                elapsed = time.perf_counter() - started
                resp.cost_usd = self._cost(resp.model, resp.usage.tokens_in, resp.usage.tokens_out)
                metrics.LLM_REQUESTS.labels(name, resp.model, req.task, "ok").inc()
                metrics.LLM_TOKENS.labels(name, resp.model, req.task, "in").inc(resp.usage.tokens_in)
                metrics.LLM_TOKENS.labels(name, resp.model, req.task, "out").inc(resp.usage.tokens_out)
                metrics.LLM_COST.labels(name, resp.model, req.task).inc(resp.cost_usd)
                metrics.LLM_LATENCY.labels(name, req.task).observe(elapsed)
                if cache_key and self.cache is not None:
                    await self.cache.set(cache_key, resp.model_dump_json(), ex=3600)
                return resp
        raise LLMUnavailable(f"all providers failed for task {req.task}") from last_exc

    async def structured(self, req: ChatRequest, schema: type[M]) -> tuple[M, ChatResponse]:
        req = req.model_copy(update={"response_schema": schema.model_json_schema()})
        resp = await self.chat(req)
        try:
            return schema.model_validate(_parse_json(resp.text)), resp
        except (ValueError, ValidationError):
            repair = req.model_copy(
                update={
                    "messages": [
                        *req.messages,
                        ChatMessage(role="assistant", content=resp.text[:2000]),
                        ChatMessage(
                            role="user",
                            content="Chỉ trả về JSON hợp lệ đúng schema: "
                            + json.dumps(schema.model_json_schema(), ensure_ascii=False),
                        ),
                    ]
                }
            )
            resp2 = await self.chat(repair)
            return schema.model_validate(_parse_json(resp2.text)), resp2

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return await get_embedder().embed(texts)


def _parse_json(text: str) -> Any:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{") :]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError("no JSON object in response")
    return json.loads(text[start : end + 1])


class _Embedder(Protocol):
    async def embed(self, texts: list[str]) -> list[list[float]]: ...


@lru_cache
def get_embedder() -> _Embedder:
    s = get_settings()
    if s.embedding_backend == "sentence_transformers":
        from app.llm.providers.sentence_transformers_embed import SentenceTransformerEmbedding

        return SentenceTransformerEmbedding(s.embedding_model)
    from app.llm.providers.fake import FakeProvider

    return FakeProvider()


_gateway: LLMGateway | None = None


def get_gateway() -> LLMGateway:
    global _gateway
    if _gateway is None:
        cfg = load_config()
        from app.core.redis import get_redis

        _gateway = LLMGateway(cfg, build_providers(cfg), cache=get_redis())  # type: ignore[arg-type]
    return _gateway


def set_gateway(gw: LLMGateway | None) -> None:
    global _gateway
    _gateway = gw
