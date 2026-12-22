"""PII minimisation before any LLM call (S7).

Replaces phone numbers, emails, street addresses and personal names with placeholders ([PHONE_1], …).
The mapping stays server-side; ``restore`` is used only for the dashboard view, never for the LLM.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Vietnamese phone numbers: 0xxxxxxxxx or +84xxxxxxxxx (9 digits after the prefix), with optional
# spaces / dots / dashes between groups.
_PHONE = re.compile(r"(?<![\w+])(?:\+\s?84|0084|84(?=[\s.-]?[35789])|0)(?:[\s.-]?\d){9}(?!\d)")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_ADDRESS = re.compile(
    r"\b\d{1,4}[A-Za-z]?(?:/\d{1,4})?\s+(?:đường\s+|đ\.\s*|phố\s+)?"
    r"[A-ZÀ-Ỹ][\wÀ-ỹ]*(?:\s+[A-ZÀ-Ỹ0-9][\wÀ-ỹ]*){0,4}"
    r"(?:,\s*[\wÀ-ỹ.\s]+?){0,3}(?=$|[.!?\n]|\s(?:giúp|nhé|nha|ạ)\b)",
    re.UNICODE,
)
_VN_SURNAMES = "Nguyễn|Trần|Lê|Phạm|Hoàng|Huỳnh|Phan|Vũ|Võ|Đặng|Bùi|Đỗ|Hồ|Ngô|Dương|Lý|Đinh|Trương|Đoàn|Lâm|Mai|Tô|Châu"
_NAME = re.compile(rf"\b(?:{_VN_SURNAMES})(?:\s+[A-ZÀ-Ỹ][a-zà-ỹ]+){{1,3}}\b", re.UNICODE)
_NAME_INTRO = re.compile(
    r"(\b(?:[Tt]ên(?: là)?|[Tt]ôi là|[Mm]ình là|[Ee]m là)\s+)([A-ZÀ-Ỹ][\wÀ-ỹ]+(?:\s+[A-ZÀ-Ỹ][\wÀ-ỹ]+){0,3})"
)


@dataclass
class ScrubResult:
    text: str
    mapping: dict[str, str] = field(default_factory=dict)

    @property
    def found(self) -> bool:
        return bool(self.mapping)


class PiiScrubber:
    def __init__(self) -> None:
        self._counters: dict[str, int] = {}
        self.mapping: dict[str, str] = {}
        self._reverse: dict[str, str] = {}

    def _placeholder(self, kind: str, value: str) -> str:
        if value in self._reverse:
            return self._reverse[value]
        n = self._counters.get(kind, 0) + 1
        self._counters[kind] = n
        ph = f"[{kind}_{n}]"
        self.mapping[ph] = value
        self._reverse[value] = ph
        return ph

    def scrub(self, text: str) -> str:
        text = _EMAIL.sub(lambda m: self._placeholder("EMAIL", m.group(0)), text)
        text = _PHONE.sub(lambda m: self._placeholder("PHONE", m.group(0)), text)
        text = _ADDRESS.sub(lambda m: self._placeholder("ADDRESS", m.group(0).rstrip(" ,")), text)
        text = _NAME.sub(lambda m: self._placeholder("NAME", m.group(0)), text)
        text = _NAME_INTRO.sub(lambda m: m.group(1) + self._placeholder("NAME", m.group(2)), text)
        return text

    def restore(self, text: str) -> str:
        for ph, value in self.mapping.items():
            text = text.replace(ph, value)
        return text


def scrub(text: str) -> ScrubResult:
    s = PiiScrubber()
    out = s.scrub(text)
    return ScrubResult(out, dict(s.mapping))


PLACEHOLDER_RE = re.compile(r"\[(?:PHONE|EMAIL|ADDRESS|NAME)_\d+\]")


def contains_pii(text: str) -> bool:
    return bool(_EMAIL.search(text) or _PHONE.search(text))
