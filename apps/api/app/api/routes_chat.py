"""Operator chat (shop-scoped). `/confirm CODE` confirms the caller's own pending draft with that code."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sse_starlette.sse import EventSourceResponse

from app.agent.runtime import draft_summaries, run_agent
from app.api.deps import ShopScope, require
from app.core.crypto import code_fingerprint
from app.core.errors import NotFound
from app.db.models import AgentAction
from app.llm.gateway import get_gateway
from app.rbac.permissions import Permission as P
from app.tools.base import ToolContext
from app.tools.drafts import confirm_and_execute
from app.tools.runner import ToolRunner

router = APIRouter(prefix="/shops/{shop_id}", tags=["chat"])
CONFIRM_RE = re.compile(r"^\s*/confirm\s+([A-Za-z0-9]{8})\s*$")


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)


async def _confirm_by_code(scope: ShopScope, code: str) -> dict[str, Any]:
    action_id = (
        await scope.db.execute(
            select(AgentAction.id).where(
                AgentAction.shop_id == scope.shop_id,
                AgentAction.created_by == scope.user_id,
                AgentAction.status == "pending",
                AgentAction.code_hash == code_fingerprint(code),
            )
        )
    ).scalar()
    if action_id is None:
        raise NotFound("no pending draft of yours matches this code")
    out = await confirm_and_execute(
        scope.db, action_id=action_id, shop_id=scope.shop_id, user=scope.principal, code=code
    )
    return {"reply": f"Đã xác nhận và thực thi: {out.status}", "action_id": str(action_id), "status": out.status}


async def _chat(scope: ShopScope, message: str) -> dict[str, Any]:
    m = CONFIRM_RE.match(message)
    if m:
        return await _confirm_by_code(scope, m.group(1).upper())
    ctx = ToolContext(principal=scope.principal, shop_id=scope.shop_id, db=scope.db)
    outcome = await run_agent(gateway=get_gateway(), runner=ToolRunner(), ctx=ctx, user_message=message)
    return {
        "reply": outcome.text,
        "status": outcome.status,
        "steps": outcome.steps,
        "tool_calls": outcome.tool_calls,
        "drafts": draft_summaries(outcome),
        "run_id": str(outcome.run_id),
    }


@router.post("/chat")
async def chat(body: ChatIn, scope: ShopScope = Depends(require(P.AGENT_RUN))) -> dict[str, Any]:
    return await _chat(scope, body.message)


@router.get("/chat/stream")
async def chat_stream(
    message: str = Query(min_length=1, max_length=4000), scope: ShopScope = Depends(require(P.AGENT_RUN))
) -> EventSourceResponse:
    async def events() -> AsyncIterator[dict[str, str]]:
        yield {"event": "status", "data": json.dumps({"status": "thinking"})}
        result = await _chat(scope, message)
        for i in range(0, len(result.get("reply", "")), 80):
            yield {"event": "token", "data": json.dumps({"text": result["reply"][i : i + 80]}, ensure_ascii=False)}
        yield {
            "event": "done",
            "data": json.dumps({k: v for k, v in result.items() if k != "reply"}, ensure_ascii=False, default=str),
        }

    return EventSourceResponse(events())


__all__ = ["router", "uuid"]
