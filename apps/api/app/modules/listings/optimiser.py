"""Listing optimiser: LLM proposes a better title/description, the validator must pass, then a draft."""

from __future__ import annotations

import json
from dataclasses import dataclass

from pydantic import BaseModel, Field

from app.llm.gateway import LLMGateway
from app.llm.types import ChatMessage, ChatRequest
from app.modules.listings.validator import BANNED_WORDS, PLATFORM_RULES, platform_key, validate_listing
from app.tools.base import ToolContext, ToolResult
from app.tools.builtin import listing_in_shop
from app.tools.runner import ToolRunner


class Rewrite(BaseModel):
    title: str = Field(max_length=300)
    description: str = Field(max_length=5000)


@dataclass
class OptimiseOutcome:
    ok: bool
    before: dict[str, object]
    after: dict[str, object] | None
    violations_before: list[str]
    violations_after: list[str]
    draft: ToolResult | None


async def optimise_listing(
    ctx: ToolContext, *, sku: str, platform: str | None, gateway: LLMGateway, runner: ToolRunner
) -> OptimiseOutcome:
    found = await listing_in_shop(ctx, sku, None, platform)
    if found is None:
        raise LookupError("listing not found")
    li, conn, prod = found
    attrs = prod.attributes if prod else {}
    before = validate_listing(li.title, li.description, attrs, conn.platform)
    rules = PLATFORM_RULES[platform_key(conn.platform)]
    payload = {
        "title": li.title,
        "description": li.description,
        "attributes": attrs,
        "banned_words": list(BANNED_WORDS),
        "max_title_length": rules.max_title,
    }
    rewrite, _ = await gateway.structured(
        ChatRequest(
            task="listing_rewrite",
            messages=[
                ChatMessage(
                    role="system",
                    content="Viết lại tiêu đề và mô tả sản phẩm tuân thủ quy tắc sàn. Trả về JSON "
                    '{"title", "description"}. Không thêm tuyên bố y tế, không dùng từ cấm.',
                ),
                ChatMessage(role="user", content=f"<listing>{json.dumps(payload, ensure_ascii=False)}</listing>"),
            ],
        ),
        Rewrite,
    )
    after = validate_listing(rewrite.title, rewrite.description, attrs, conn.platform)
    draft = None
    if after.ok:
        draft = await runner.execute(
            ctx,
            "propose_listing_update",
            {
                "platform_listing_id": li.platform_listing_id,
                "platform": conn.platform,
                "title": rewrite.title,
                "description": rewrite.description,
            },
        )
    return OptimiseOutcome(
        ok=after.ok and bool(draft and draft.ok),
        before={"title": li.title, "description": li.description},
        after={"title": rewrite.title, "description": rewrite.description},
        violations_before=before.violations,
        violations_after=after.violations,
        draft=draft,
    )
