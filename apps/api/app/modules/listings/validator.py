"""Deterministic per-platform listing text rules (spec 8.4)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

RULES = (
    "title_length",
    "banned_words",
    "required_attributes",
    "forbidden_claims",
    "excessive_caps_punct",
    "description_length",
)


@dataclass(frozen=True)
class PlatformRules:
    min_title: int
    max_title: int
    min_description: int
    required_attributes: tuple[str, ...]


PLATFORM_RULES: dict[str, PlatformRules] = {
    # Lengths are conservative internal defaults, not verified platform limits (ADR-0009).
    "shopee": PlatformRules(20, 120, 50, ("brand",)),
    "tiktok": PlatformRules(25, 255, 50, ("brand",)),
}

BANNED_WORDS = ("rẻ nhất", "số 1", "fake", "hàng nhái", "replica", "auth 1:1", "free ship 100%")
FORBIDDEN_CLAIMS = [
    re.compile(r"(?i)chữa (khỏi|bệnh)"),
    re.compile(r"(?i)(giảm|tan) mỡ (cấp tốc|trong \d+ ngày)"),
    re.compile(r"(?i)(cam kết|đảm bảo) (100%|hiệu quả tuyệt đối)"),
    re.compile(r"(?i)(fda|bộ y tế) (chứng nhận|công nhận)"),
]


def platform_key(platform: str) -> str:
    return "tiktok" if "tiktok" in platform else "shopee"


@dataclass
class ListingReport:
    ok: bool
    violations: list[str] = field(default_factory=list)
    details: list[str] = field(default_factory=list)


def validate_listing(title: str, description: str, attributes: dict[str, object], platform: str) -> ListingReport:
    r = PLATFORM_RULES[platform_key(platform)]
    v: set[str] = set()
    details: list[str] = []
    t = title.strip()
    if not (r.min_title <= len(t) <= r.max_title):
        v.add("title_length")
        details.append(f"tiêu đề {len(t)} ký tự, yêu cầu {r.min_title}-{r.max_title}")
    text = f"{t}\n{description}".lower()
    hits = [w for w in BANNED_WORDS if w in text]
    if hits:
        v.add("banned_words")
        details.append("từ cấm: " + ", ".join(hits))
    missing = [a for a in r.required_attributes if not attributes.get(a)]
    if missing:
        v.add("required_attributes")
        details.append("thiếu thuộc tính: " + ", ".join(missing))
    if any(p.search(f"{t}\n{description}") for p in FORBIDDEN_CLAIMS):
        v.add("forbidden_claims")
        details.append("tuyên bố không được phép")
    letters = [c for c in t if c.isalpha()]
    if (letters and sum(c.isupper() for c in letters) / len(letters) > 0.6 and len(letters) > 10) or re.search(
        r"[!?]{3,}", t
    ):
        v.add("excessive_caps_punct")
        details.append("viết hoa/dấu câu quá mức")
    if len(description.strip()) < r.min_description:
        v.add("description_length")
        details.append(f"mô tả dưới {r.min_description} ký tự")
    return ListingReport(ok=not v, violations=sorted(v), details=details)
