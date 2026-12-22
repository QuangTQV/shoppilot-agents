"""Deterministic FakeProvider: fixtures + simple rules so tests and the demo run offline.

Behaviour is a pure function of the request (or of an explicit script), never random.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import deque
from typing import Any

from app.llm.types import ChatRequest, ChatResponse, DeltaCallback, ToolCall, Usage

EMBED_DIM = 1024
_TOKEN_RE = re.compile(r"[\wÀ-ỹ]+", re.UNICODE)

INTENT_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("refund_request", ("hoàn tiền", "trả hàng", "refund", "hoàn lại", "đổi trả")),
    ("complaint", ("sai màu", "sai hàng", "móp", "không hài lòng", "lừa đảo", "hỏng", "giao sai", "wrong item")),
    (
        "where_is_order",
        ("ở đâu", "bao giờ giao", "chưa thấy giao", "chưa nhận", "where is", "giao chưa", "kiểm tra giúp đơn"),
    ),
    ("product_question", ("bảo hành", "size", "có giao", "còn hàng", "chất liệu", "màu nào")),
]


def classify_intent(text: str) -> str:
    low = text.lower()
    for intent, keys in INTENT_RULES:
        if any(k in low for k in keys):
            return intent
    return "other"


def _tokens(text: str) -> list[str]:
    return [t.lower() for t in _TOKEN_RE.findall(text)]


def fake_embed(text: str) -> list[float]:
    vec = [0.0] * EMBED_DIM
    toks = _tokens(text)
    grams = toks + [f"{a}_{b}" for a, b in zip(toks, toks[1:], strict=False)]
    for g in grams:
        h = int.from_bytes(hashlib.blake2b(g.encode(), digest_size=8).digest(), "big")
        vec[h % EMBED_DIM] += 1.0 if (h >> 40) & 1 else -1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _extract_json_block(text: str, tag: str) -> dict[str, Any] | None:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _count(text: str) -> int:
    return max(1, len(text) // 4)


class FakeProvider:
    name = "fake"
    is_local = True

    def __init__(self, script: list[ChatResponse] | None = None) -> None:
        self.script: deque[ChatResponse] = deque(script or [])
        self.calls: list[ChatRequest] = []

    async def chat_stream(self, req: ChatRequest, on_delta: DeltaCallback) -> ChatResponse:
        """Same answer as chat(), emitted word by word so the SSE path is exercised offline."""
        resp = await self.chat(req)
        if not resp.tool_calls:
            words = resp.text.split(" ")
            for i, w in enumerate(words):
                await on_delta(w + (" " if i < len(words) - 1 else ""))
        return resp

    async def chat(self, req: ChatRequest) -> ChatResponse:
        self.calls.append(req)
        if self.script:
            resp = self.script.popleft()
        else:
            resp = self._rule_based(req)
        prompt_text = " ".join(m.content for m in req.messages)
        resp.usage = Usage(
            tokens_in=_count(prompt_text),
            tokens_out=_count(resp.text or json.dumps([c.model_dump() for c in resp.tool_calls])),
        )
        resp.provider, resp.model = self.name, req.model or "fake-1"
        return resp

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [fake_embed(t) for t in texts]

    # ------------------------------------------------------------------ rules
    def _rule_based(self, req: ChatRequest) -> ChatResponse:
        last_user = next((m.content for m in reversed(req.messages) if m.role == "user"), "")
        handler = getattr(self, f"_task_{req.task}", None)
        if handler is not None:
            out: ChatResponse = handler(req, last_user)
            return out
        return ChatResponse(text="Đã nhận yêu cầu.")

    def _task_intent_classify(self, req: ChatRequest, last_user: str) -> ChatResponse:
        data = _extract_json_block(last_user, "message") or {}
        text = str(data.get("text", last_user))
        return ChatResponse(text=json.dumps({"intent": classify_intent(text)}))

    def _task_cs_reply(self, req: ChatRequest, last_user: str) -> ChatResponse:
        ctx = _extract_json_block(last_user, "context") or {}
        intent = ctx.get("intent", "other")
        order = ctx.get("order") or {}
        chunks = ctx.get("policy_chunks") or []
        cite = f" [[chunk:{chunks[0]['id']}]]" if chunks else ""
        status_vi = {
            "unpaid": "đang chờ thanh toán",
            "to_ship": "đang được chuẩn bị để giao",
            "shipped": "đang được vận chuyển",
            "delivered": "đã được giao",
            "completed": "đã hoàn tất",
            "cancelled": "đã bị hủy",
            "return_requested": "đang xử lý yêu cầu trả hàng",
            "returned": "đã được hoàn trả",
            "refunded": "đã được hoàn tiền",
        }
        ref = order.get("platform_order_id")
        st = status_vi.get(str(order.get("status")), "đang được xử lý")
        if intent == "where_is_order" and ref:
            body = f"Đơn hàng {ref} của bạn hiện {st}. Shop sẽ cập nhật ngay khi có thông tin vận chuyển mới."
        elif intent == "refund_request":
            body = (
                "Shop rất tiếc về trải nghiệm của bạn. Theo chính sách đổi trả, yêu cầu hoàn tiền sẽ được xem xét "
                "khi sản phẩm đáp ứng điều kiện đổi trả." + cite
            )
            cite = ""
        elif intent == "complaint":
            body = (
                "Shop thành thật xin lỗi vì sự bất tiện này. Bạn vui lòng gửi giúp shop hình ảnh sản phẩm để shop "
                "kiểm tra và hỗ trợ theo chính sách đổi trả." + cite
            )
            cite = ""
        elif intent == "product_question":
            body = "Cảm ơn bạn đã quan tâm. Shop xin gửi thông tin theo chính sách hiện hành của shop." + cite
            cite = ""
        else:
            body = "Cảm ơn bạn đã liên hệ. Shop đã ghi nhận và sẽ phản hồi bạn sớm nhất."
        return ChatResponse(text=f"Chào bạn, {body[0].lower()}{body[1:]}{cite}".strip())

    def _task_report_narrative(self, req: ChatRequest, last_user: str) -> ChatResponse:
        m = _extract_json_block(last_user, "metrics") or {}
        orders, gmv = m.get("orders", 0), m.get("gmv", 0)
        cancel = m.get("cancel_rate_pct", 0)
        dod = m.get("orders_dod_pct")
        parts = [f"Trong ngày, shop có {orders} đơn hàng với GMV {gmv} VND.", f"Tỷ lệ hủy là {cancel}%."]
        if dod is not None:
            parts.append(f"Số đơn thay đổi {dod}% so với ngày trước đó.")
        return ChatResponse(text=" ".join(parts))

    def _task_listing_rewrite(self, req: ChatRequest, last_user: str) -> ChatResponse:
        data = _extract_json_block(last_user, "listing") or {}
        title = str(data.get("title", "")).strip()
        for banned in data.get("banned_words", []):
            title = re.sub(re.escape(str(banned)), "", title, flags=re.I)
        title = re.sub(r"\s+", " ", re.sub(r"[!]{2,}", "", title)).strip(" -!")
        brand = (data.get("attributes") or {}).get("brand")
        if brand and str(brand).lower() not in title.lower():
            title = f"{brand} {title}"
        max_len = int(data.get("max_title_length", 120))
        title = title[:max_len].strip()
        desc = str(data.get("description") or "").strip() or title
        for banned in data.get("banned_words", []):
            desc = re.sub(re.escape(str(banned)), "", desc, flags=re.I)
        if len(desc) < 50:
            desc = f"{desc}. Sản phẩm chính hãng, đóng gói cẩn thận, giao hàng toàn quốc."
        return ChatResponse(text=json.dumps({"title": title, "description": desc}, ensure_ascii=False))

    def _task_rag_answer(self, req: ChatRequest, last_user: str) -> ChatResponse:
        ctx = _extract_json_block(last_user, "context") or {}
        chunks = ctx.get("policy_chunks") or []
        if not chunks:
            return ChatResponse(text="Tôi chưa có đủ thông tin, vui lòng hỏi nhân viên vận hành.")
        c = chunks[0]
        return ChatResponse(text=f"{str(c.get('content', ''))[:200]} [[chunk:{c['id']}]]")

    def _task_operator_chat(self, req: ChatRequest, last_user: str) -> ChatResponse:
        last = req.messages[-1]
        if last.role == "tool":
            return ChatResponse(text="Kết quả tra cứu:\n" + _summarise_tool_output(last.content))
        low = last_user.lower()
        tools = {t.name for t in req.tools}
        if any(k in low for k in ("tồn kho", "sắp hết", "low on stock", "hết hàng")) and "list_low_stock" in tools:
            return ChatResponse(tool_calls=[ToolCall(id="call_1", name="list_low_stock", arguments={"limit": 10})])
        m = re.search(r"(?:đơn|order)\s*#?\s*([0-9A-Z]{6,})", last_user, re.I)
        if m and "get_order" in tools:
            return ChatResponse(
                tool_calls=[ToolCall(id="call_1", name="get_order", arguments={"platform_order_id": m.group(1)})]
            )
        m = re.search(r"(?:sku)\s*([A-Z0-9-]+)", last_user, re.I)
        if m and "validate_listing_text" in tools and any(k in low for k in ("tiêu đề", "title", "listing")):
            return ChatResponse(tool_calls=[ToolCall(id="call_1", name="get_listing", arguments={"sku": m.group(1)})])
        return ChatResponse(text="Tôi có thể tra cứu đơn hàng, tồn kho, tin nhắn và tạo bản nháp để bạn xác nhận.")


def _summarise_tool_output(content: str) -> str:
    """Deterministic, readable rendering of a tool result: one bullet per row, scalar fields only."""
    inner = re.sub(r"</?untrusted_data[^>]*>", "", content).strip()
    try:
        parsed = json.loads(inner)
    except ValueError:
        return inner[:800]
    data = parsed.get("data", parsed) if isinstance(parsed, dict) else parsed
    if isinstance(parsed, dict) and parsed.get("ok") is False:
        return str(parsed.get("message") or "Không thực hiện được.")[:800]
    rows = data if isinstance(data, list) else [data]
    if not rows:
        return "Không có kết quả."
    lines = []
    for row in rows[:10]:
        if isinstance(row, dict):
            fields = [f"{k}: {v}" for k, v in row.items() if v is not None and not isinstance(v, dict | list)]
            lines.append("- " + ", ".join(fields))
        else:
            lines.append(f"- {row}")
    if len(rows) > 10:
        lines.append(f"(+{len(rows) - 10} dòng khác)")
    return "\n".join(lines)[:1500]
