"""Agent runtime loop (spec 4.7). Writes only ever produce drafts; budgets are enforced and logged."""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import update

from app.agent.pii_scrubber import PiiScrubber
from app.agent.untrusted import UNTRUSTED_POLICY
from app.core.config import get_settings
from app.core.logging import get_logger
from app.db.models import AgentRun
from app.llm.gateway import LLMGateway
from app.llm.types import ChatMessage, ChatRequest, ToolSchema
from app.observability import metrics
from app.tools.base import ToolContext, ToolResult
from app.tools.runner import ToolRunner, result_for_model

log = get_logger(__name__)


class StepLimitExceeded(Exception):
    pass


class BudgetExceeded(Exception):
    pass


@dataclass
class Budget:
    max_steps: int
    max_tokens: int
    max_seconds: float


@dataclass
class AgentOutcome:
    run_id: uuid.UUID
    text: str
    status: str
    steps: int
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    tool_calls: list[str] = field(default_factory=list)
    drafts: list[ToolResult] = field(default_factory=list)


SYSTEM_PROMPT = (
    "Bạn là trợ lý back-office cho người bán trên sàn TMĐT. Trả lời ngắn gọn bằng tiếng Việt. "
    "Chỉ dùng công cụ được cung cấp. Mọi thay đổi (gửi tin, đổi giá, tồn kho, listing) chỉ được tạo dưới dạng "
    "bản nháp để con người xác nhận. Không bịa số liệu, mã vận đơn hay chính sách. " + UNTRUSTED_POLICY
)


async def start_run(ctx: ToolContext, trigger: str) -> uuid.UUID:
    run = AgentRun(
        shop_id=ctx.shop_id,
        trigger=trigger,
        user_id=uuid.UUID(ctx.principal.id) if ctx.principal.kind == "user" else None,
    )
    ctx.db.add(run)
    await ctx.db.flush()
    await ctx.db.commit()
    return run.id


async def finish_run(ctx: ToolContext, run_id: uuid.UUID, outcome: AgentOutcome, trigger: str) -> None:
    await ctx.db.execute(
        update(AgentRun)
        .where(AgentRun.id == run_id)
        .values(
            status=outcome.status,
            steps=outcome.steps,
            tokens_in=outcome.tokens_in,
            tokens_out=outcome.tokens_out,
            cost_usd=Decimal(str(round(outcome.cost_usd, 6))),
            finished_at=datetime.now(UTC),
        )
    )
    await ctx.db.commit()
    metrics.AGENT_RUNS.labels(trigger, outcome.status).inc()
    metrics.AGENT_STEPS.observe(outcome.steps)


EventCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


async def run_agent(
    *,
    gateway: LLMGateway,
    runner: ToolRunner,
    ctx: ToolContext,
    user_message: str,
    trigger: str = "user",
    task: str = "operator_chat",
    history: list[ChatMessage] | None = None,
    budget: Budget | None = None,
    on_event: EventCallback | None = None,
) -> AgentOutcome:
    """on_event (optional) receives ("token", {"text"}) while the model writes, ("discard", {}) when the text of
    that step turned out to precede tool calls, and ("tool", {"name"}) for each tool the agent runs."""
    s = get_settings()
    budget = budget or Budget(s.agent_max_steps, s.agent_max_tokens, s.agent_max_seconds)
    run_id = await start_run(ctx, trigger)
    ctx.agent_run_id = run_id
    scrubber = PiiScrubber()
    tools = await runner.exposed_tools(ctx)
    schemas = [ToolSchema(**t.schema()) for t in tools]
    messages = [
        ChatMessage(role="system", content=SYSTEM_PROMPT),
        *(history or []),
        ChatMessage(role="user", content=scrubber.scrub(user_message)),
    ]
    outcome = AgentOutcome(run_id=run_id, text="", status="running", steps=0)
    started = time.monotonic()
    try:
        for step in range(budget.max_steps):
            outcome.steps = step + 1
            if time.monotonic() - started > budget.max_seconds:
                raise BudgetExceeded("wall-clock budget exceeded")
            streamed = False

            async def forward(text: str) -> None:
                nonlocal streamed
                streamed = True
                if on_event is not None:
                    await on_event("token", {"text": text})

            resp = await gateway.chat(
                ChatRequest(task=task, messages=messages, tools=schemas), on_delta=forward if on_event else None
            )
            if resp.tool_calls and streamed and on_event is not None:
                await on_event("discard", {})
            outcome.tokens_in += resp.usage.tokens_in
            outcome.tokens_out += resp.usage.tokens_out
            outcome.cost_usd += resp.cost_usd
            if outcome.tokens_in + outcome.tokens_out > budget.max_tokens:
                raise BudgetExceeded("token budget exceeded")
            if not resp.tool_calls:
                outcome.text = resp.text
                outcome.status = "completed"
                return outcome
            messages.append(ChatMessage(role="assistant", content=resp.text or "", tool_calls=resp.tool_calls))
            for call in resp.tool_calls:
                outcome.tool_calls.append(call.name)
                if on_event is not None:
                    await on_event("tool", {"name": call.name})
                result = await runner.execute(ctx, call.name, call.arguments)
                if result.pending_action_id:
                    outcome.drafts.append(result)
                messages.append(
                    ChatMessage(
                        role="tool", tool_call_id=call.id, name=call.name, content=result_for_model(call.name, result)
                    )
                )
        raise StepLimitExceeded(f"no answer within {budget.max_steps} steps")
    except StepLimitExceeded:
        outcome.status = "step_limit"
        outcome.text = "Yêu cầu quá phức tạp, vui lòng chia nhỏ câu hỏi."
        return outcome
    except BudgetExceeded as exc:
        outcome.status = "budget_exceeded"
        outcome.text = "Đã vượt giới hạn xử lý cho yêu cầu này."
        log.info("agent budget exceeded", extra={"result": str(exc)})
        return outcome
    finally:
        await finish_run(ctx, run_id, outcome, trigger)


def draft_summaries(outcome: AgentOutcome) -> list[dict[str, Any]]:
    """For the requesting human only (includes the one-time code)."""
    return [
        {
            "action_id": d.pending_action_id,
            "description": (d.data or {}).get("description"),
            "confirmation_code": d.confirmation_code,
        }
        for d in outcome.drafts
    ]
