"""Provider-neutral LLM request/response types."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal

from pydantic import BaseModel, Field


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    tool_call_id: str | None = None
    name: str | None = None
    tool_calls: list[ToolCall] | None = None


class ToolSchema(BaseModel):
    name: str
    description: str
    parameters: dict[str, Any]


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ChatRequest(BaseModel):
    task: str
    messages: list[ChatMessage]
    tools: list[ToolSchema] = Field(default_factory=list)
    model: str | None = None
    temperature: float = 0.0
    max_tokens: int = 800
    response_schema: dict[str, Any] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class Usage(BaseModel):
    tokens_in: int = 0
    tokens_out: int = 0


class ChatResponse(BaseModel):
    text: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    provider: str = ""
    model: str = ""
    cost_usd: float = 0.0
    cached: bool = False


class LLMError(Exception):
    pass


class LLMUnavailable(LLMError):
    pass


ChatMessage.model_rebuild()


# Receives text deltas while a streaming provider generates (operator chat SSE).
DeltaCallback = Callable[[str], Awaitable[None]]
