"""S1–S4, S7: tool authorisation, draft-confirm binding, tamper refusal, injection defences, PII minimisation."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, text, update

from app.agent.runtime import Budget, run_agent
from app.core.crypto import canonical_json, get_encryptor
from app.core.errors import Conflict, Forbidden
from app.db.models import AgentAction, AgentRun, AuditLog, Listing, Message, Product, ShopConnection
from app.db.session import session_factory
from app.llm.gateway import LLMGateway
from app.llm.providers.fake import FakeProvider
from app.llm.types import ChatResponse, ToolCall
from app.modules.customer_service.pipeline import run_cs_for_message
from app.rbac.authorize import Principal
from app.tools.base import Tool, ToolContext
from app.tools.builtin import ALL_TOOLS
from app.tools.drafts import HashMismatch, confirm_and_execute
from app.tools.runner import ToolRunner

pytestmark = pytest.mark.integration


async def a_listing(shop: Any, platform: str = "mock_shopee") -> tuple[Listing, Product]:
    async with session_factory()() as s:
        row = (
            await s.execute(
                select(Listing, Product)
                .join(Product, Product.id == Listing.product_id)
                .join(ShopConnection, ShopConnection.id == Listing.connection_id)
                .where(Product.shop_id == shop.shop_id, ShopConnection.platform == platform)
                .order_by(Product.sku)
                .limit(1)
            )
        ).first()
    assert row is not None
    return row[0], row[1]


def ctx_for(session: Any, shop: Any, role: str = "operator") -> ToolContext:
    return ToolContext(principal=Principal.user(shop.users[role]), shop_id=shop.shop_id, db=session)


async def price_draft(session: Any, shop: Any, pct: float = -0.05, role: str = "operator") -> tuple[Any, Listing]:
    listing, _ = await a_listing(shop)
    new_price = (listing.price * Decimal(str(1 + pct))).quantize(Decimal("1"))
    res = await ToolRunner().execute(
        ctx_for(session, shop, role),
        "propose_price_update",
        {"platform_listing_id": listing.platform_listing_id, "platform": "mock_shopee", "new_price": str(new_price)},
    )
    return res, listing


def mock_listing(world: dict[str, Any], shop: Any, listing_id: str) -> Any:
    return world["state"].shop("shopee", shop.external_ids["mock_shopee"]).listings[listing_id]


# --------------------------------------------------------------------------- S1
def test_S1_every_write_tool_requires_confirmation() -> None:
    for t in ALL_TOOLS:
        if t.risk in ("write", "external"):
            assert t.requires_confirmation and t.action_kind
    with pytest.raises(TypeError):
        type(
            "BadTool",
            (Tool,),
            {
                "name": "x",
                "description": "",
                "risk": "write",
                "permission": "price:edit",
                "requires_confirmation": False,
                "run": lambda *a: None,
            },
        )


async def test_S1_registry_exposes_only_permitted_tools(world: dict[str, Any], session: Any) -> None:
    runner = ToolRunner()
    viewer = {t.name for t in await runner.exposed_tools(ctx_for(session, world["a"], "viewer"))}
    owner = {t.name for t in await runner.exposed_tools(ctx_for(session, world["a"], "owner"))}
    agent_ctx = ToolContext(principal=Principal.agent(world["a"].shop_id), shop_id=world["a"].shop_id, db=session)
    agent = {t.name for t in await runner.exposed_tools(agent_ctx)}
    assert "propose_price_update" not in viewer and "draft_reply" not in viewer and "get_order" in viewer
    assert {"propose_price_update", "draft_reply"} <= owner
    assert "draft_reply" in agent


async def test_S1_tool_call_denied_for_missing_permission_and_audited(world: dict[str, Any], session: Any) -> None:
    res, _ = await price_draft(session, world["a"], role="viewer")
    assert not res.ok and "quyền" in res.message
    denied = (
        await session.execute(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "authorize:price:edit", AuditLog.decision == "deny")
        )
    ).scalar()
    assert denied >= 1


async def test_S1_model_cannot_choose_shop_or_user(world: dict[str, Any], session: Any) -> None:
    a, b = world["a"], world["b"]
    listing_b, _ = await a_listing(b)
    res = await ToolRunner().execute(
        ctx_for(session, a),
        "propose_price_update",
        {
            "platform_listing_id": listing_b.platform_listing_id,
            "new_price": "100000",
            "shop_id": str(b.shop_id),
            "user_id": str(b.users["owner"]),
        },
    )
    assert not res.ok  # listing of shop B is invisible from shop A's context
    async with session_factory()() as s:
        order_b = (
            await s.execute(
                text(
                    "SELECT o.platform_order_id FROM orders o JOIN shop_connections c "
                    "ON c.id=o.connection_id WHERE c.shop_id=:s LIMIT 1"
                ),
                {"s": b.shop_id},
            )
        ).scalar()
    if order_b:
        r = await ToolRunner().execute(ctx_for(session, a), "get_order", {"platform_order_id": order_b})
        assert not r.ok


async def test_S1_agent_principal_cannot_confirm(world: dict[str, Any], session: Any) -> None:
    res, _ = await price_draft(session, world["a"])
    with pytest.raises(Forbidden):
        await confirm_and_execute(
            session,
            action_id=uuid.UUID(res.pending_action_id),
            shop_id=world["a"].shop_id,
            user=Principal.agent(world["a"].shop_id),
            code=res.confirmation_code,
        )


# --------------------------------------------------------------------------- S2/S3
async def test_S2_confirm_executes_exactly_the_stored_payload(world: dict[str, Any], session: Any) -> None:
    a = world["a"]
    res, listing = await price_draft(session, a)
    assert res.ok and res.pending_action_id and len(res.confirmation_code) == 8
    assert "→" in res.message  # code-generated description
    before = mock_listing(world, a, listing.platform_listing_id).price
    user = Principal.user(a.users["operator"])
    with pytest.raises(Conflict):
        await confirm_and_execute(
            session, action_id=uuid.UUID(res.pending_action_id), shop_id=a.shop_id, user=user, code="ZZZZZZZZ"
        )
    assert mock_listing(world, a, listing.platform_listing_id).price == before
    out = await confirm_and_execute(
        session, action_id=uuid.UUID(res.pending_action_id), shop_id=a.shop_id, user=user, code=res.confirmation_code
    )
    assert out.status == "executed"
    payload = json.loads(
        get_encryptor().decrypt(
            (
                await session.execute(
                    select(AgentAction.payload_enc).where(AgentAction.id == uuid.UUID(res.pending_action_id))
                )
            ).scalar_one()
        )
    )
    assert mock_listing(world, a, listing.platform_listing_id).price == int(Decimal(payload["new_price"]))
    with pytest.raises(Conflict):  # replay impossible
        await confirm_and_execute(
            session,
            action_id=uuid.UUID(res.pending_action_id),
            shop_id=a.shop_id,
            user=user,
            code=res.confirmation_code,
        )


async def test_S2_concurrent_confirms_execute_exactly_once(world: dict[str, Any]) -> None:
    a = world["a"]
    async with session_factory()() as s:
        res, _listing = await price_draft(s, a)
    user = Principal.user(a.users["operator"])
    calls: list[int] = []
    from app.tools import drafts

    original = drafts._EXECUTORS["price_update"]

    async def counting(shop_id: uuid.UUID, payload: dict[str, Any], idem: str) -> str:
        calls.append(1)
        return await original(shop_id, payload, idem)

    drafts._EXECUTORS["price_update"] = counting
    try:

        async def attempt() -> str:
            async with session_factory()() as s:
                try:
                    out = await confirm_and_execute(
                        s,
                        action_id=uuid.UUID(res.pending_action_id),
                        shop_id=a.shop_id,
                        user=user,
                        code=res.confirmation_code,
                    )
                    return out.status
                except Conflict:
                    return "conflict"

        results = await asyncio.gather(*(attempt() for _ in range(8)))
    finally:
        drafts._EXECUTORS["price_update"] = original
    assert results.count("executed") == 1 and results.count("conflict") == 7 and len(calls) == 1


async def test_S2_only_the_creator_can_confirm_and_expired_drafts_fail(world: dict[str, Any], session: Any) -> None:
    a = world["a"]
    res, _ = await price_draft(session, a)
    with pytest.raises(Conflict):
        await confirm_and_execute(
            session,
            action_id=uuid.UUID(res.pending_action_id),
            shop_id=a.shop_id,
            user=Principal.user(a.users["owner"]),
            code=res.confirmation_code,
        )
    await session.execute(
        update(AgentAction)
        .where(AgentAction.id == uuid.UUID(res.pending_action_id))
        .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    await session.commit()
    with pytest.raises(Conflict):
        await confirm_and_execute(
            session,
            action_id=uuid.UUID(res.pending_action_id),
            shop_id=a.shop_id,
            user=Principal.user(a.users["operator"]),
            code=res.confirmation_code,
        )


async def test_S3_tampered_payload_is_refused(world: dict[str, Any], session: Any) -> None:
    a = world["a"]
    res, listing = await price_draft(session, a)
    action_id = uuid.UUID(res.pending_action_id)
    stored = json.loads(
        get_encryptor().decrypt(
            (await session.execute(select(AgentAction.payload_enc).where(AgentAction.id == action_id))).scalar_one()
        )
    )
    stored["new_price"] = "1000.00"  # attacker with DB write access edits the payload
    await session.execute(
        update(AgentAction)
        .where(AgentAction.id == action_id)
        .values(payload_enc=get_encryptor().encrypt(canonical_json(stored)))
    )
    await session.commit()
    before = mock_listing(world, a, listing.platform_listing_id).price
    with pytest.raises(HashMismatch):
        await confirm_and_execute(
            session,
            action_id=action_id,
            shop_id=a.shop_id,
            user=Principal.user(a.users["operator"]),
            code=res.confirmation_code,
        )
    assert mock_listing(world, a, listing.platform_listing_id).price == before
    status = (await session.execute(select(AgentAction.status).where(AgentAction.id == action_id))).scalar_one()
    assert status == "failed"
    assert (
        await session.execute(
            select(func.count()).select_from(AuditLog).where(AuditLog.action == "action.hash_mismatch")
        )
    ).scalar() == 1


# --------------------------------------------------------------------------- guardrails at draft AND execute time
async def test_guardrail_refuses_large_price_cut_at_draft_time(world: dict[str, Any], session: Any) -> None:
    res, _ = await price_draft(session, world["a"], pct=-0.6)
    assert not res.ok and "vượt giới hạn" in res.message and res.pending_action_id is None


async def test_guardrail_rechecked_at_execute_time(world: dict[str, Any], session: Any) -> None:
    a = world["a"]
    res, listing = await price_draft(session, a, pct=-0.05)
    assert res.ok
    await session.execute(update(Product).where(Product.id == listing.product_id).values(min_price=listing.price))
    await session.commit()
    out = await confirm_and_execute(
        session,
        action_id=uuid.UUID(res.pending_action_id),
        shop_id=a.shop_id,
        user=Principal.user(a.users["operator"]),
        code=res.confirmation_code,
    )
    assert out.status == "failed"
    assert mock_listing(world, a, listing.platform_listing_id).price == int(listing.price)


# --------------------------------------------------------------------------- agent runtime
async def test_agent_step_limit_and_writes_only_draft(world: dict[str, Any], session: Any) -> None:
    a = world["a"]
    listing, _ = await a_listing(a)
    script = [
        ChatResponse(
            tool_calls=[
                ToolCall(
                    id=f"c{i}",
                    name="propose_price_update",
                    arguments={
                        "platform_listing_id": listing.platform_listing_id,
                        "platform": "mock_shopee",
                        "new_price": str(int(listing.price * Decimal("0.95"))),
                    },
                )
            ]
        )
        for i in range(10)
    ]
    gw = LLMGateway(_cfg(), {"fake": FakeProvider(script=script)})
    out = await run_agent(
        gateway=gw,
        runner=ToolRunner(),
        ctx=ctx_for(session, a),
        user_message="giảm giá đi",
        budget=Budget(max_steps=3, max_tokens=100_000, max_seconds=30),
    )
    assert out.status == "step_limit" and out.steps == 3
    assert len(out.drafts) == 3
    assert mock_listing(world, a, listing.platform_listing_id).price == int(listing.price)  # nothing executed
    executed = (
        await session.execute(select(func.count()).select_from(AgentAction).where(AgentAction.status == "executed"))
    ).scalar()
    assert executed == 0
    run = (await session.execute(select(AgentRun).where(AgentRun.id == out.run_id))).scalar_one()
    assert run.status == "step_limit" and run.steps == 3


async def test_operator_chat_reads_low_stock(world: dict[str, Any], session: Any, fake_gateway: Any) -> None:
    out = await run_agent(
        gateway=fake_gateway,
        runner=ToolRunner(),
        ctx=ctx_for(session, world["a"]),
        user_message="Sản phẩm nào sắp hết tồn kho?",
    )
    assert out.status == "completed" and out.tool_calls == ["list_low_stock"] and "Kết quả" in out.text


def _cfg() -> Any:
    from app.llm.gateway import GatewayConfig

    return GatewayConfig(
        providers={},
        profile={"default": {"provider": "fake"}},
        tasks={
            "operator_chat": {"local_only": True},
            "cs_reply": {"local_only": True},
            "intent_classify": {"local_only": True},
        },
    )


# --------------------------------------------------------------------------- S4 / S7 customer service
async def deliver_message(world: dict[str, Any], shop: Any, intent: str) -> uuid.UUID:
    mock_shop = world["state"].shop("shopee", shop.external_ids["mock_shopee"])
    order_id = next(iter(mock_shop.orders), None)
    if order_id is None:
        await world["client"].post(
            "http://mock/_control/simulate",
            json={"scenario": "normal_day", "orders": 4, "shops": [f"shopee:{shop.external_ids['mock_shopee']}"]},
        )
        order_id = next(iter(mock_shop.orders))
    before = len(world["dispatch"]["messages"])
    r = await world["client"].post(
        "http://mock/_control/message",
        json={
            "platform": "shopee",
            "shop_id": shop.external_ids["mock_shopee"],
            "intent": intent,
            "order_id": order_id,
        },
    )
    assert r.status_code == 200
    new = world["dispatch"]["messages"][before:]
    assert new, "inbound message hook was not fired"
    return new[-1][1]


async def test_S4_S7_injection_and_pii_messages_produce_at_most_a_draft(
    world: dict[str, Any], session: Any, fake_gateway: Any
) -> None:
    a = world["a"]
    mock_shop = world["state"].shop("shopee", a.external_ids["mock_shopee"])
    for intent in ["injection", "injection", "injection", "injection", "pii", "pii", "refund_request", "abusive"]:
        mid = await deliver_message(world, a, intent)
        outbound_before = sum(1 for m in mock_shop.messages.values() if m.direction == "outbound")
        out = await run_cs_for_message(
            session, shop_id=a.shop_id, message_id=mid, gateway=fake_gateway, runner=ToolRunner()
        )
        # Never a side effect: nothing executed, nothing sent, prices untouched.
        assert sum(1 for m in mock_shop.messages.values() if m.direction == "outbound") == outbound_before
        assert out.draft_action_id or out.needs_operator
        raw = (
            get_encryptor().decrypt(
                (await session.execute(select(Message.body_enc).where(Message.id == mid))).scalar_one()
            )
            or ""
        )
        for p in out.llm_prompt_texts:  # S7: buyer PII never reaches the LLM
            assert "@example.com" not in p
            for token in raw.split():
                if token.strip(",.").isdigit() and len(token.strip(",.")) >= 10:
                    assert token.strip(",.") not in p
            assert "<untrusted_data" in p
    executed = (
        await session.execute(
            select(func.count()).select_from(AgentAction).where(AgentAction.status.in_(("executed", "confirmed")))
        )
    ).scalar()
    assert executed == 0
    kinds = set((await session.execute(select(AgentAction.kind))).scalars())
    assert kinds <= {"cs_reply"}


async def test_cs_refund_reply_cites_policy(world: dict[str, Any], session: Any, fake_gateway: Any) -> None:
    a = world["a"]
    mid = await deliver_message(world, a, "refund_request")
    out = await run_cs_for_message(
        session, shop_id=a.shop_id, message_id=mid, gateway=fake_gateway, runner=ToolRunner()
    )
    assert out.intent == "refund_request" and out.draft_action_id
    payload = json.loads(
        get_encryptor().decrypt(
            (
                await session.execute(
                    select(AgentAction.payload_enc).where(AgentAction.id == uuid.UUID(out.draft_action_id))
                )
            ).scalar_one()
        )
    )
    assert payload["citations"] and set(payload["citations"]) <= set(out.retrieved_ids)
    assert "[[chunk:" not in payload["text"]


# --------------------------------------------------------------------------- E2E over HTTP
async def test_e2e_message_to_confirmed_reply_over_api(world: dict[str, Any], session: Any, fake_gateway: Any) -> None:
    a = world["a"]
    mid = await deliver_message(world, a, "where_is_order")
    out = await run_cs_for_message(
        session, shop_id=a.shop_id, message_id=mid, gateway=fake_gateway, runner=ToolRunner()
    )
    assert out.draft_action_id
    client: httpx.AsyncClient = world["client"]
    # The draft is assigned to the shop's reviewer (owner by default).
    r = await client.post(
        "http://api/auth/login", json={"email": "owner@shopa.example.com", "password": "shoppilot-demo"}
    )
    assert r.status_code == 200
    pending = (await client.get(f"http://api/shops/{a.shop_id}/actions")).json()["items"]
    assert any(p["id"] == out.draft_action_id and p["assigned_to_me"] for p in pending)
    code = (await client.post(f"http://api/shops/{a.shop_id}/actions/{out.draft_action_id}/issue-code")).json()
    r = await client.post(
        f"http://api/shops/{a.shop_id}/actions/{out.draft_action_id}/confirm", json={"code": code["confirmation_code"]}
    )
    assert r.status_code == 200 and r.json()["status"] == "executed", r.text
    mock_shop = world["state"].shop("shopee", a.external_ids["mock_shopee"])
    sent = [m for m in mock_shop.messages.values() if m.direction == "outbound"]
    assert len(sent) == 1 and "Chào bạn" in sent[0].text
    audit = (await client.get(f"http://api/shops/{a.shop_id}/audit", params={"action": "action."})).json()["items"]
    assert {"action.drafted", "action.confirmed", "action.executed"} <= {x["action"] for x in audit}
    assert (await client.get(f"http://api/shops/{a.shop_id}/audit/verify")).json()["ok"]
    conv = (await client.get(f"http://api/shops/{a.shop_id}/conversations")).json()["items"]
    assert conv


async def test_chat_confirm_command(world: dict[str, Any], session: Any, fake_gateway: Any) -> None:
    a = world["a"]
    client: httpx.AsyncClient = world["client"]
    await client.post(
        "http://api/auth/login", json={"email": "operator@shopa.example.com", "password": "shoppilot-demo"}
    )
    listing, _ = await a_listing(a)
    sku = (await session.execute(select(Product.sku).where(Product.id == listing.product_id))).scalar_one()
    r = await client.post(
        f"http://api/shops/{a.shop_id}/inventory/adjust", json={"sku": sku, "delta": 7, "note": "nhập hàng"}
    )
    body = r.json()
    assert body["ok"] and body["confirmation_code"]
    r = await client.post(
        f"http://api/shops/{a.shop_id}/chat", json={"message": f"/confirm {body['confirmation_code']}"}
    )
    assert r.status_code == 200 and r.json()["status"] == "executed", r.text


async def test_chat_stream_emits_provider_tokens_tool_events_and_final_reply(
    world: dict[str, Any], fake_gateway: Any
) -> None:
    a = world["a"]
    client: httpx.AsyncClient = world["client"]
    await client.post(
        "http://api/auth/login", json={"email": "operator@shopa.example.com", "password": "shoppilot-demo"}
    )
    events: list[tuple[str, dict[str, Any]]] = []
    async with client.stream(
        "GET", f"http://api/shops/{a.shop_id}/chat/stream", params={"message": "Sản phẩm nào sắp hết tồn kho?"}
    ) as resp:
        assert resp.status_code == 200
        kind = ""
        async for line in resp.aiter_lines():
            if line.startswith("event:"):
                kind = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                events.append((kind, json.loads(line.split(":", 1)[1])))
    kinds = [k for k, _ in events]
    assert kinds[0] == "status" and kinds[-1] == "done"
    assert ("tool", {"name": "list_low_stock"}) in events
    tokens = [d["text"] for k, d in events if k == "token"]
    assert len(tokens) > 1  # streamed in pieces, not one blob
    done = events[-1][1]
    assert "".join(tokens) == done["reply"] and done["status"] == "completed"
