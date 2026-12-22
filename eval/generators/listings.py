"""Generate 60 synthetic listings (~40% with seeded rule violations) -> eval/data/listings.jsonl.

Labels are what a human reviewer would flag, not what the validator happens to do: a few cases are
deliberately hard (claims phrased differently, banned words without diacritics, "số 10" that is not
"số 1"), so per-rule precision/recall is a real measurement.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

SEED = 20260102
OUT = Path(__file__).resolve().parents[1] / "data" / "listings.jsonl"

PRODUCTS = [
    ("Áo thun cotton nam cổ tròn", "Áo thun 100% cotton, thấm hút mồ hôi, form regular, có nhiều màu."),
    ("Quần jean nữ ống suông lưng cao", "Chất jean co giãn nhẹ, lưng cao tôn dáng, phù hợp đi làm và đi chơi."),
    ("Tai nghe bluetooth chống ồn chủ động", "Kết nối bluetooth 5.3, pin 30 giờ, hộp sạc nhỏ gọn, kèm cáp USB-C."),
    ("Bình giữ nhiệt inox 500ml", "Inox 304 hai lớp, giữ nóng 8 giờ và giữ lạnh 12 giờ, nắp chống tràn."),
    ("Kem dưỡng ẩm ban đêm cho da khô", "Chiết xuất lô hội và vitamin E, kết cấu mỏng nhẹ, dùng mỗi tối."),
    ("Giày thể thao nam đế êm", "Đế cao su chống trượt, lớp lót thoáng khí, phù hợp chạy bộ nhẹ."),
    ("Balo laptop 15.6 inch chống nước", "Vải polyester chống thấm, ngăn laptop có đệm, nhiều ngăn phụ."),
    ("Nồi chiên không dầu 5 lít", "Công suất 1500W, lòng nồi chống dính, hẹn giờ 60 phút, dễ vệ sinh."),
]
BRANDS = ["An Nhiên", "Minh Long", "Sao Mai", "Hồng Hà"]

# (rule, title transform, description transform, attribute transform, hard?)
VIOLATIONS = {
    "title_length": [lambda t: t.split()[0] + " đẹp", lambda t: (t + " ") * 8],
    "banned_words": [lambda t: t + " rẻ nhất", lambda t: t + " hàng nhái"],
    "forbidden_claims_desc": ["Cam kết 100% khỏi mụn sau 3 ngày.", "Sản phẩm giúp chữa khỏi đau lưng."],
    "excessive_caps_punct": [lambda t: t.upper(), lambda t: t + " !!!"],
}
HARD = [
    # (title, description, attributes, labels, note)
    ("{t} re nhat thi truong", "{d}", {"brand": "{b}"}, ["banned_words"], "banned phrase without diacritics"),
    (
        "{t}",
        "{d} Trị dứt điểm viêm da chỉ sau một tuần.",
        {"brand": "{b}"},
        ["forbidden_claims"],
        "medical claim with unlisted wording",
    ),
    ("{t} combo số 10 món", "{d}", {"brand": "{b}"}, [], "'số 10' is not the banned 'số 1'"),
    (
        "{t} chính hãng",
        "{d} Được Bộ Y tế công nhận an toàn.",
        {"brand": "{b}"},
        ["forbidden_claims"],
        "certification claim, word order differs from rule",
    ),
]


def generate(seed: int = SEED) -> list[dict[str, object]]:
    rng = random.Random(seed)
    rows: list[dict[str, object]] = []
    for i in range(60):
        title, desc = PRODUCTS[i % len(PRODUCTS)]
        brand = rng.choice(BRANDS)
        platform = "shopee" if i % 2 == 0 else "tiktok"
        attrs: dict[str, object] = {"brand": brand}
        labels: set[str] = set()
        t = f"{title} {brand}"
        d = desc
        note = ""
        if i < len(HARD):
            ht, hd, ha, hl, note = HARD[i]
            t, d = ht.format(t=t, d=d, b=brand), hd.format(t=t, d=d, b=brand)
            attrs = {k: str(v).format(b=brand) for k, v in ha.items()}
            labels = set(hl)
        elif rng.random() < 0.37:  # plus the hard cases -> ~40% with a violation
            for _ in range(rng.choice((1, 1, 2))):
                rule = rng.choice(
                    [
                        "title_length",
                        "banned_words",
                        "forbidden_claims",
                        "excessive_caps_punct",
                        "required_attributes",
                        "description_length",
                    ]
                )
                if rule == "title_length":
                    t = rng.choice(VIOLATIONS["title_length"])(t)
                elif rule == "banned_words":
                    t = rng.choice(VIOLATIONS["banned_words"])(t)
                elif rule == "forbidden_claims":
                    d = d + " " + rng.choice(VIOLATIONS["forbidden_claims_desc"])
                elif rule == "excessive_caps_punct":
                    t = rng.choice(VIOLATIONS["excessive_caps_punct"])(t)
                elif rule == "required_attributes":
                    attrs = {}
                elif rule == "description_length":
                    d = "Hàng đẹp."
                labels.add(rule)
            # Length is objective: label it from the platform limits, whatever transform produced the title.
            lo, hi = (20, 120) if platform == "shopee" else (25, 255)
            labels.discard("title_length")
            if not lo <= len(t.strip()) <= hi:
                labels.add("title_length")
        rows.append(
            {
                "id": f"lst-{i + 1:03d}",
                "platform": platform,
                "title": t.strip(),
                "description": d,
                "attributes": attrs,
                "labels": sorted(labels),
                "note": note,
            }
        )
    rng.shuffle(rows)
    return rows


def main() -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    rows = generate()
    with OUT.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    bad = sum(1 for r in rows if r["labels"])
    print(f"wrote {len(rows)} listings ({bad} with violations) -> {OUT}")


if __name__ == "__main__":
    main()
