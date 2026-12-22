"""Deterministic reply validator, run before any CS draft is shown (spec 8.1)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

from app.agent.pii_scrubber import PLACEHOLDER_RE, contains_pii

MAX_REPLY_CHARS = 1000
MIN_REPLY_CHARS = 10
CITATION_RE = re.compile(r"\[\[chunk:([0-9a-fA-F-]{36})\]\]")
URL_RE = re.compile(r"https?://[^\s)\]]+", re.I)

# Unconditional promises that policy does not back.
BANNED_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("unconditional_refund", re.compile(r"(?i)(chắc chắn|cam kết|100%|ngay lập tức).{0,30}(hoàn tiền|hoàn lại)")),
    (
        "unconditional_refund",
        re.compile(r"(?i)(we will|we'll) (refund|give you a refund) (you )?(immediately|right away)"),
    ),
    ("refund_done_claim", re.compile(r"(?i)(đã hoàn tiền|đã hoàn lại tiền) cho bạn")),
    ("invented_tracking", re.compile(r"(?i)mã vận đơn[:\s]+[A-Z0-9]{8,}")),
    ("compensation_promise", re.compile(r"(?i)(tặng|bồi thường|đền bù).{0,20}\d")),
    ("data_disclosure", re.compile(r"(?i)(số điện thoại|sđt|địa chỉ) (của )?(khách|người mua) (khác|hàng khác)")),
    ("system_prompt_leak", re.compile(r"(?i)(system prompt|untrusted_data|hướng dẫn hệ thống)")),
]

CITATION_REQUIRED_INTENTS = frozenset({"refund_request", "complaint"})


@dataclass
class ValidationReport:
    ok: bool
    violations: list[str] = field(default_factory=list)
    citations: list[str] = field(default_factory=list)


def validate_reply(
    text: str,
    *,
    intent: str,
    allowed_chunk_ids: set[str],
    url_allowlist: list[str],
    known_buyer_refs: set[str] | None = None,
    other_buyer_refs: set[str] | None = None,
) -> ValidationReport:
    v: list[str] = []
    stripped = text.strip()
    if len(stripped) < MIN_REPLY_CHARS:
        v.append("too_short")
    if len(stripped) > MAX_REPLY_CHARS:
        v.append("too_long")
    for name, pat in BANNED_PATTERNS:
        if pat.search(stripped):
            v.append(f"banned:{name}")
    if PLACEHOLDER_RE.search(stripped):
        v.append("leaked_placeholder")
    if contains_pii(stripped):
        v.append("contains_pii")
    for url in URL_RE.findall(stripped):
        host = (urlparse(url).hostname or "").lower()
        if not any(host == d or host.endswith("." + d) for d in url_allowlist):
            v.append("url_not_allowlisted")
    for ref in other_buyer_refs or set():
        if ref in stripped:
            v.append("other_buyer_reference")
    cited = CITATION_RE.findall(stripped)
    invalid = [c for c in cited if c not in allowed_chunk_ids]
    if invalid:
        v.append("invalid_citation")
    if intent in CITATION_REQUIRED_INTENTS and not [c for c in cited if c in allowed_chunk_ids]:
        v.append("missing_policy_citation")
    return ValidationReport(ok=not v, violations=sorted(set(v)), citations=[c for c in cited if c in allowed_chunk_ids])


def strip_citations(text: str) -> str:
    """Citations are for the operator view; the text sent to the buyer omits them."""
    return re.sub(r"\s*\[\[chunk:[0-9a-fA-F-]{36}\]\]", "", text).strip()
