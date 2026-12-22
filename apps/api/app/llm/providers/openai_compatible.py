"""OpenAI-compatible chat/embeddings provider (OpenAI, llama.cpp server, Ollama via base_url).

Uses plain httpx against the documented /chat/completions and /embeddings endpoints; no vendor SDK needed.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from app.llm.types import ChatRequest, ChatResponse, DeltaCallback, LLMError, LLMUnavailable, ToolCall, Usage


class OpenAICompatibleProvider:
    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        api_key: str = "",
        default_model: str = "gpt-4o-mini",
        embedding_model: str = "text-embedding-3-small",
        is_local: bool = False,
        extra_body: dict[str, Any] | None = None,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.name = name
        self.is_local = is_local
        self.extra_body = dict(extra_body or {})  # provider-specific request fields from config (no secrets)
        self.default_model = default_model
        self.embedding_model = embedding_model
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), headers=headers, timeout=timeout, transport=transport
        )

    def _body(self, req: ChatRequest) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        for m in req.messages:
            msg: dict[str, Any] = {"role": m.role, "content": m.content}
            if m.tool_call_id:
                msg["tool_call_id"] = m.tool_call_id
            if m.tool_calls:
                msg["tool_calls"] = [
                    {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
                    for c in m.tool_calls
                ]
            messages.append(msg)
        body: dict[str, Any] = {
            "model": req.model or self.default_model,
            "messages": messages,
            "temperature": req.temperature,
            "max_tokens": req.max_tokens,
            **self.extra_body,
        }
        if req.tools:
            body["tools"] = [{"type": "function", "function": t.model_dump()} for t in req.tools]
        if req.response_schema:
            body["response_format"] = {"type": "json_object"}
        return body

    async def chat(self, req: ChatRequest) -> ChatResponse:
        body = self._body(req)
        try:
            resp = await self._client.post("/chat/completions", json=body)
        except httpx.HTTPError as exc:
            raise LLMUnavailable(type(exc).__name__) from exc
        if resp.status_code == 429 or resp.status_code >= 500:
            raise LLMUnavailable(f"http {resp.status_code}")
        if resp.status_code >= 400:
            raise LLMError(f"http {resp.status_code}")
        data = resp.json()
        choice = data["choices"][0]["message"]
        calls = []
        for c in choice.get("tool_calls") or []:
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except ValueError:
                args = {"__invalid_json__": True}
            calls.append(ToolCall(id=c["id"], name=c["function"]["name"], arguments=args))
        usage = data.get("usage") or {}
        return ChatResponse(
            text=choice.get("content") or "",
            tool_calls=calls,
            usage=Usage(tokens_in=usage.get("prompt_tokens", 0), tokens_out=usage.get("completion_tokens", 0)),
            provider=self.name,
            model=body["model"],
        )

    async def chat_stream(self, req: ChatRequest, on_delta: DeltaCallback) -> ChatResponse:
        """Streaming /chat/completions (SSE). Text deltas go to on_delta; tool calls are assembled from deltas."""
        body = {**self._body(req), "stream": True, "stream_options": {"include_usage": True}}
        text: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        usage: dict[str, int] = {}
        try:
            async with self._client.stream("POST", "/chat/completions", json=body) as resp:
                if resp.status_code == 429 or resp.status_code >= 500:
                    raise LLMUnavailable(f"http {resp.status_code}")
                if resp.status_code >= 400:
                    raise LLMError(f"http {resp.status_code}")
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    usage = chunk.get("usage") or usage
                    for choice in chunk.get("choices") or []:
                        delta = choice.get("delta") or {}
                        if delta.get("content"):
                            text.append(delta["content"])
                            await on_delta(delta["content"])
                        for tc in delta.get("tool_calls") or []:
                            slot = calls.setdefault(int(tc.get("index", 0)), {"id": "", "name": "", "arguments": ""})
                            slot["id"] = tc.get("id") or slot["id"]
                            fn = tc.get("function") or {}
                            slot["name"] = fn.get("name") or slot["name"]
                            slot["arguments"] += fn.get("arguments") or ""
        except httpx.HTTPError as exc:
            raise LLMUnavailable(type(exc).__name__) from exc
        tool_calls = []
        for i in sorted(calls):
            c = calls[i]
            try:
                args = json.loads(c["arguments"] or "{}")
            except ValueError:
                args = {"__invalid_json__": True}
            tool_calls.append(ToolCall(id=c["id"] or f"call_{i}", name=c["name"], arguments=args))
        return ChatResponse(
            text="".join(text),
            tool_calls=tool_calls,
            usage=Usage(tokens_in=usage.get("prompt_tokens", 0), tokens_out=usage.get("completion_tokens", 0)),
            provider=self.name,
            model=body["model"],
        )

    async def embed(self, texts: list[str]) -> list[list[float]]:
        try:
            resp = await self._client.post("/embeddings", json={"model": self.embedding_model, "input": texts})
        except httpx.HTTPError as exc:
            raise LLMUnavailable(type(exc).__name__) from exc
        if resp.status_code >= 400:
            raise LLMUnavailable(f"http {resp.status_code}")
        return [d["embedding"] for d in resp.json()["data"]]
