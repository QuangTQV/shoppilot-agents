"""Synthetic seed data (no real data): 2 shops, users per role, 60 products, listings on both mock platforms,
3 policy documents per shop including one deliberately conflicting pair.

Used by ``scripts/seed.py``, the test suite and ``eval/``.
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.service import hash_password
from app.core.config import get_settings
from app.db.models import Membership, Product, Shop, User
from app.inventory.ledger import apply_ledger
from app.marketplace.connect import connect_mock_shop
from app.marketplace.factory import ConnectionInfo, build_adapter, close_adapter
from app.rag.store import ingest_document
from app.sync.listings import sync_listings

DEMO_PASSWORD = "shoppilot-demo"  # synthetic demo accounts only; documented in README

CATEGORIES: list[tuple[str, list[str], list[str], tuple[int, int]]] = [
    ("Áo thun", ["cotton", "oversize", "basic", "thể thao"], ["Đen", "Trắng", "Xanh navy", "Be"], (89_000, 249_000)),
    ("Quần jean", ["slim fit", "ống suông", "co giãn"], ["Xanh nhạt", "Xanh đậm", "Đen"], (199_000, 459_000)),
    ("Tai nghe bluetooth", ["chống ồn", "thể thao", "true wireless"], ["Đen", "Trắng"], (159_000, 899_000)),
    ("Bình giữ nhiệt", ["inox 304", "500ml", "750ml"], ["Bạc", "Hồng", "Xanh mint"], (99_000, 299_000)),
    ("Kem chống nắng", ["SPF50+", "dịu nhẹ", "kiềm dầu"], ["50ml", "80ml"], (129_000, 389_000)),
    ("Ốp lưng điện thoại", ["silicon", "chống sốc", "trong suốt"], ["Đen", "Trong suốt", "Tím"], (39_000, 149_000)),
    ("Balo laptop", ["chống nước", "15.6 inch", "du lịch"], ["Đen", "Xám"], (259_000, 690_000)),
    ("Nồi chiên không dầu", ["4.5L", "6L", "điện tử"], ["Đen", "Trắng"], (890_000, 2_290_000)),
]
BRANDS = ["Lumi", "Sao Việt", "Mộc An", "Kiwi", "Hà Thành", "Sài Gòn Basic"]

POLICIES: list[tuple[str, str, str]] = [
    (
        "Chính sách đổi trả",
        "returns",
        """# Chính sách đổi trả

## Điều kiện đổi trả
Shop hỗ trợ đổi trả trong vòng 7 ngày kể từ khi nhận hàng. Sản phẩm phải còn nguyên tem mác, chưa qua sử dụng và có video mở hàng.

## Hoàn tiền
Hoàn tiền chỉ được thực hiện sau khi shop nhận lại và kiểm tra sản phẩm đáp ứng điều kiện đổi trả. Thời gian hoàn tiền từ 3 đến 5 ngày làm việc qua sàn.

## Sản phẩm lỗi hoặc giao sai
Nếu sản phẩm bị lỗi do nhà sản xuất hoặc giao sai mẫu, shop chịu phí vận chuyển đổi trả. Người mua vui lòng gửi hình ảnh hoặc video sản phẩm qua tin nhắn.
""",
    ),
    (
        "Chính sách vận chuyển",
        "shipping",
        """# Chính sách vận chuyển

## Thời gian xử lý
Đơn hàng được đóng gói và bàn giao cho đơn vị vận chuyển trong vòng 24 giờ làm việc sau khi thanh toán.

## Thời gian giao hàng
Nội thành Hà Nội và TP.HCM: 1–2 ngày. Các tỉnh khác: 3–5 ngày. Thời gian có thể kéo dài trong dịp lễ, Tết hoặc khuyến mãi lớn.

## Theo dõi đơn
Mã vận đơn được cập nhật trên trang chi tiết đơn hàng của sàn sau khi bàn giao cho đơn vị vận chuyển.
""",
    ),
    (
        "Chính sách bảo hành",
        "warranty",
        """# Chính sách bảo hành

## Phạm vi bảo hành
Sản phẩm điện tử được bảo hành 6 tháng đối với lỗi kỹ thuật do nhà sản xuất. Không bảo hành với hư hỏng do rơi vỡ, vào nước hoặc tự ý sửa chữa.

## Quy trình
Người mua liên hệ shop qua tin nhắn kèm mã đơn hàng và mô tả lỗi; shop hướng dẫn gửi sản phẩm về trung tâm bảo hành.
""",
    ),
]
CONFLICTING_POLICY = (
    "Chính sách đổi trả mùa sale",
    "returns",
    """# Đổi trả mùa sale

## Điều kiện
Trong thời gian khuyến mãi, shop hỗ trợ đổi trả trong vòng 15 ngày và không yêu cầu video mở hàng.
""",
)

ROLES = ("owner", "operator", "cs_agent", "viewer")


@dataclass
class SeedShop:
    shop_id: uuid.UUID
    name: str
    users: dict[str, uuid.UUID]
    products: dict[str, uuid.UUID]
    connections: dict[str, ConnectionInfo] = field(default_factory=dict)
    external_ids: dict[str, str] = field(default_factory=dict)


def product_catalog(rng: random.Random, n: int, prefix: str) -> list[dict[str, Any]]:
    out = []
    for i in range(n):
        cat, variants, colors, (lo, hi) = CATEGORIES[i % len(CATEGORIES)]
        brand = rng.choice(BRANDS)
        price = Decimal(rng.randrange(lo, hi, 1000))
        cost = (price * Decimal(rng.uniform(0.45, 0.7))).quantize(Decimal("1000"))
        out.append(
            {
                "sku": f"{prefix}-{i + 1:04d}",
                "name": f"{cat} {rng.choice(variants)} {rng.choice(colors)}",
                "brand": brand,
                "price": price,
                "cost_price": cost,
                "min_price": (cost * Decimal("1.15")).quantize(Decimal("1000")),
                "stock": rng.randint(5, 120),
            }
        )
    return out


async def create_shop(db: AsyncSession, *, name: str, slug: str, rng: random.Random, n_products: int) -> SeedShop:
    shop = Shop(name=name, currency="VND", timezone="Asia/Ho_Chi_Minh")
    db.add(shop)
    await db.flush()
    users: dict[str, uuid.UUID] = {}
    for role in ROLES:
        u = User(
            email=f"{role}@{slug}.example.com",
            name=f"{role.title()} {name}",
            password_hash=hash_password(DEMO_PASSWORD),
        )
        db.add(u)
        await db.flush()
        db.add(Membership(user_id=u.id, shop_id=shop.id, role=role))
        users[role] = u.id
    products: dict[str, uuid.UUID] = {}
    catalog = product_catalog(rng, n_products, "S" + slug[-1].upper())
    for item in catalog:
        p = Product(
            shop_id=shop.id,
            sku=item["sku"],
            name=item["name"],
            cost_price=item["cost_price"],
            min_price=item["min_price"],
            attributes={"brand": item["brand"]},
        )
        db.add(p)
        await db.flush()
        products[item["sku"]] = p.id
        await apply_ledger(
            db, product_id=p.id, delta=item["stock"], reason="stock_in", idempotency_key=f"seed:{p.id}", ref_type="seed"
        )
    await db.commit()
    s = SeedShop(shop.id, name, users, products)
    s.__dict__["catalog"] = catalog
    return s


def listing_payloads(
    catalog: list[dict[str, Any]], platform: str, rng: random.Random, violation_rate: float = 0.4
) -> list[dict[str, Any]]:
    out = []
    for item in catalog:
        price = int(item["price"])
        if platform == "tiktok" and rng.random() < 0.15:
            price = int(price * rng.uniform(1.2, 1.4) // 1000 * 1000)  # some cross-platform price gaps
        title = f"{item['brand']} {item['name']} chính hãng"
        desc = f"{item['name']} thương hiệu {item['brand']}. Chất lượng tốt, đóng gói cẩn thận, giao hàng toàn quốc."
        if rng.random() < violation_rate:
            title = rng.choice(
                [
                    f"{title} RẺ NHẤT!!!",
                    f"{item['name']}",
                    f"{title} hàng nhái loại 1",
                    f"{title} cam kết 100% hiệu quả",
                ]
            )
        out.append({"sku": item["sku"], "title": title, "description": desc, "price": price, "stock": item["stock"]})
    return out


async def seed_world(
    db: AsyncSession,
    *,
    seed: int = 42,
    n_products: int = 30,
    with_policies: bool = True,
    mock_client: httpx.AsyncClient | None = None,
) -> list[SeedShop]:
    """Creates 2 shops (A, B), each connected to a mock Shopee and a mock TikTok shop."""
    rng = random.Random(seed)
    shops = []
    base = get_settings().mock_marketplace_url.rstrip("/")
    for idx, (name, slug) in enumerate((("Shop An Nhiên", "shopa"), ("Shop Bình Minh", "shopb"))):
        s = await create_shop(db, name=name, slug=slug, rng=rng, n_products=n_products)
        catalog = s.__dict__["catalog"]
        for platform, ext in (("mock_shopee", f"SPE-{1001 + idx}"), ("mock_tiktok", f"TTS-{2001 + idx}")):
            mock_platform = "shopee" if platform == "mock_shopee" else "tiktok"
            body = {
                "platform": mock_platform,
                "shop_id": ext,
                "listings": [{**li, "price": li["price"]} for li in listing_payloads(catalog, mock_platform, rng)],
            }
            if mock_client is not None:
                await mock_client.post(f"{base}/_control/catalog", json=body)
            else:
                async with httpx.AsyncClient(timeout=30) as c:
                    await c.post(f"{base}/_control/catalog", json=body)
            conn_id = await connect_mock_shop(db, shop_id=s.shop_id, platform=platform, external_shop_id=ext)
            info = ConnectionInfo(conn_id, s.shop_id, platform, ext)
            s.connections[platform] = info
            s.external_ids[platform] = ext
            adapter = build_adapter(info)
            try:
                await sync_listings(info, adapter)
            finally:
                await close_adapter(adapter)
        if with_policies:
            for title, topic, body_text in POLICIES:
                await ingest_document(db, shop_id=s.shop_id, title=title, topic=topic, body=body_text)
            if idx == 0:
                title, topic, body_text = CONFLICTING_POLICY
                await ingest_document(db, shop_id=s.shop_id, title=title, topic=topic, body=body_text)
            await db.commit()
        shops.append(s)
    await db.execute(text("SELECT 1"))
    return shops
