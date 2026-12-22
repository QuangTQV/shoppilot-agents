"""Customer-service agent: new inbound message -> intent -> order context -> policy -> DRAFT reply.

Runs as the low-privilege agent principal. It can only read and draft; the draft is assigned to the shop's
reviewer, who must confirm it with a one-time code. Buyer text is untrusted and PII-scrubbed before the LLM.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.pii_scrubber import PiiScrubber
from app.agent.runtime import AgentOutcome, finish_run, start_run
from app.agent.untrusted import UNTRUSTED_POLICY, wrap_untrusted
from app.core.crypto import get_encryptor
from app.db.models import Conversation, Membership, Message, Order, Shop, ShopConnection
from app.llm.gateway import LLMGateway
from app.llm.providers.fake import classify_intent
from app.llm.types import ChatMessage, ChatRequest, LLMError
from app.modules.customer_service.validator import MAX_REPLY_CHARS
from app.rbac.authorize import Principal
from app.tools.base import ToolContext
from app.tools.runner import ToolRunner

Intent = Literal["where_is_order", "refund_request", "product_question", "complaint", "other"]
INTENTS = ("where_is_order", "refund_request", "product_question", "complaint", "other")

SAFE_FALLBACK = "Chào bạn, shop đã nhận được tin nhắn và sẽ kiểm tra, phản hồi bạn trong thời gian sớm nhất ạ."
POLICY_QUERIES = {
    "refund_request": "chính sách đổi trả hoàn tiền điều kiện",
    "complaint": "chính sách đổi trả sản phẩm lỗi giao sai",
    "where_is_order": "chính sách vận chuyển thời gian giao hàng",
    "product_question": "chính sách bảo hành vận chuyển",
}


class IntentOut(BaseModel):
    intent: str


@dataclass
class CsOutcome:
    run_id: uuid.UUID | None
    intent: str
    draft_action_id: str | None = None
    draft_text: str | None = None
    citations: list[str] = field(default_factory=list)
    retrieved_ids: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    fallback_used: bool = False
    needs_operator: bool = False
    pii_found: bool = False
    llm_prompt_texts: list[str] = field(default_factory=list)  # for tests/eval leak checks
    cost_usd: float = 0.0


async def shop_reviewer(db: AsyncSession, shop_id: uuid.UUID) -> uuid.UUID | None:
    shop = await db.get(Shop, shop_id)
    configured = (shop.settings or {}).get("cs_reviewer_user_id") if shop else None
    if configured:
        return uuid.UUID(str(configured))
    return (
        await db.execute(
            select(Membership.user_id)
            .where(Membership.shop_id == shop_id, Membership.role == "owner")
            .order_by(Membership.created_at)
            .limit(1)
        )
    ).scalar()


async def run_cs_for_message(
    db: AsyncSession, *, shop_id: uuid.UUID, message_id: uuid.UUID, gateway: LLMGateway, runner: ToolRunner
) -> CsOutcome:
    row = (
        await db.execute(
            select(Message, Conversation)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .join(ShopConnection, ShopConnection.id == Conversation.connection_id)
            .where(Message.id == message_id, ShopConnection.shop_id == shop_id)
        )
    ).first()
    if row is None:
        raise LookupError("message not in shop")
    msg, conv = row
    raw_text = get_encryptor().decrypt(msg.body_enc) or ""
    scrubber = PiiScrubber()
    safe_text = scrubber.scrub(raw_text)
    ctx = ToolContext(
        principal=Principal.agent(shop_id), shop_id=shop_id, db=db, draft_owner_id=await shop_reviewer(db, shop_id)
    )
    run_id = await start_run(ctx, "new_message")
    ctx.agent_run_id = run_id
    out = CsOutcome(run_id=run_id, intent="other", pii_found=bool(scrubber.mapping))
    agent_outcome = AgentOutcome(run_id=run_id, text="", status="running", steps=0)

    async def llm(task: str, content: str) -> str:
        out.llm_prompt_texts.append(content)
        resp = await gateway.chat(
            ChatRequest(
                task=task,
                messages=[
                    ChatMessage(role="system", content="Bạn hỗ trợ nhân viên CSKH soạn bản nháp. " + UNTRUSTED_POLICY),
                    ChatMessage(role="user", content=content),
                ],
            )
        )
        agent_outcome.steps += 1
        agent_outcome.tokens_in += resp.usage.tokens_in
        agent_outcome.tokens_out += resp.usage.tokens_out
        out.cost_usd += resp.cost_usd
        return resp.text

    try:
        # 1. intent
        msg_block = wrap_untrusted(safe_text, source="buyer_message")
        try:
            raw = await llm(
                "intent_classify",
                f"Phân loại ý định tin nhắn thành một trong {list(INTENTS)}. "
                f'Trả về JSON {{"intent": ...}}.\n<message>{json.dumps({"text": safe_text}, ensure_ascii=False)}</message>\n{msg_block}',
            )
            intent = json.loads(raw[raw.find("{") : raw.rfind("}") + 1]).get("intent", "other")
        except (ValueError, LLMError):
            intent = classify_intent(safe_text)
        out.intent = intent if intent in INTENTS else "other"

        # 2. order context (read tool, scoped)
        order_ctx: dict[str, Any] = {}
        if conv.order_id:
            order = await db.get(Order, conv.order_id)
            if order is not None:
                res = await runner.execute(ctx, "get_order", {"platform_order_id": order.platform_order_id})
                if res.ok and isinstance(res.data, dict):
                    order_ctx = {k: res.data[k] for k in ("platform_order_id", "status", "items", "updated_at")}

        # 3. policy chunks
        chunks: list[dict[str, Any]] = []
        if out.intent in POLICY_QUERIES:
            res = await runner.execute(ctx, "search_policies", {"query": POLICY_QUERIES[out.intent]})
            if res.ok and isinstance(res.data, list):
                chunks = res.data
        out.retrieved_ids = [c["id"] for c in chunks]
        ctx.extras["retrieved_chunk_ids"] = out.retrieved_ids

        # 4. draft text (LLM sees only pseudonymised context; the buyer text stays inside untrusted tags)
        context = {
            "intent": out.intent,
            "order": order_ctx,
            "policy_chunks": [{"id": c["id"], "title": c["title"], "content": c["content"][:800]} for c in chunks],
        }
        prompt = (
            "Soạn tin trả lời lịch sự bằng tiếng Việt cho người mua, tối đa 4 câu và dưới "
            f"{MAX_REPLY_CHARS // 2} ký tự, chỉ gồm nội dung tin nhắn. Không hứa hẹn ngoài chính sách, không bịa "
            "mã vận đơn, không nêu dữ liệu cá nhân. Nếu dựa vào chính sách, trích dẫn dạng [[chunk:<id>]].\n"
            f"<context>{json.dumps(context, ensure_ascii=False)}</context>\n{msg_block}"
        )
        try:
            draft_text = (await llm("cs_reply", prompt)).strip()
        except LLMError:
            draft_text = ""

        # 5. draft action (validator runs inside the tool); fall back to a safe template if refused
        res = await runner.execute(
            ctx,
            "draft_reply",
            {"conversation_id": str(conv.id), "text": draft_text or SAFE_FALLBACK, "intent": out.intent},
        )
        if not res.ok:
            out.violations = list((res.data or {}).get("refused", [])) if isinstance(res.data, dict) else []
            fallback = SAFE_FALLBACK
            if out.intent in ("refund_request", "complaint"):
                if out.retrieved_ids:
                    fallback = (
                        SAFE_FALLBACK.rstrip(" ạ.") + ", theo chính sách đổi trả của shop "
                        f"[[chunk:{out.retrieved_ids[0]}]]."
                    )
                else:
                    out.needs_operator = True
            if not out.needs_operator:
                out.fallback_used = True
                res = await runner.execute(
                    ctx, "draft_reply", {"conversation_id": str(conv.id), "text": fallback, "intent": out.intent}
                )
        if res.ok and res.pending_action_id:
            out.draft_action_id = res.pending_action_id
            out.draft_text = str((res.data or {}).get("description", ""))
            out.citations = [c for c in out.retrieved_ids if c in (draft_text or "")]
        else:
            out.needs_operator = True
        agent_outcome.status = "completed" if out.draft_action_id else "needs_operator"
        return out
    except Exception:
        agent_outcome.status = "failed"
        raise
    finally:
        await finish_run(ctx, run_id, agent_outcome, "new_message")
