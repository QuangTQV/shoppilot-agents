"""Number post-check for LLM narratives (spec 8.3): every number in the text must be in the computed set."""

from __future__ import annotations

import re
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from typing import Any

# Matches 1.234.567 / 1,234,567 / 12.5 / 12,5 / -3 / 45%
_NUM_RE = re.compile(r"(?<![\w.])[-+]?\d{1,3}(?:[.,]\d{3})+(?:[.,]\d+)?(?![\w])|(?<![\w.])[-+]?\d+(?:[.,]\d+)?(?![\w])")


def _parse(token: str) -> Decimal | None:
    t = token.strip().lstrip("+")
    if re.fullmatch(r"-?\d{1,3}([.,])\d{3}(\1\d{3})*", t):
        t = re.sub(r"[.,]", "", t)  # thousands separators only
    elif re.fullmatch(r"-?\d{1,3}([.,]\d{3})+[.,]\d+", t):
        # Thousands groups followed by a decimal part: the last separator is the decimal point.
        cut = max(t.rfind("."), t.rfind(","))
        t = re.sub(r"[.,]", "", t[:cut]) + "." + t[cut + 1 :]
    else:
        t = t.replace(",", ".")
    try:
        return Decimal(t)
    except InvalidOperation:
        return None


def extract_numbers(text: str) -> list[Decimal]:
    out = []
    for m in _NUM_RE.finditer(text):
        v = _parse(m.group(0))
        if v is not None:
            out.append(v)
    return out


def _flatten(obj: Any) -> Iterable[Decimal]:
    if isinstance(obj, bool):
        return
    if isinstance(obj, int | float | Decimal):
        yield Decimal(str(obj))
    elif isinstance(obj, str):
        try:
            yield Decimal(obj)
        except InvalidOperation:
            return
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _flatten(v)
    elif isinstance(obj, list | tuple):
        for v in obj:
            yield from _flatten(v)


def allowed_numbers(metrics: dict[str, Any]) -> set[Decimal]:
    return set(_flatten(metrics))


def postcheck(narrative: str, metrics: dict[str, Any], tolerance: Decimal = Decimal("0.05")) -> tuple[bool, list[str]]:
    """Returns (ok, unknown_numbers). A number passes if it equals a computed value within rounding."""
    allowed = allowed_numbers(metrics)
    bad: list[str] = []
    for n in extract_numbers(narrative):
        if n in allowed:
            continue
        if any(abs(n - a) <= tolerance or (a != 0 and abs(n - a) / abs(a) <= Decimal("0.005")) for a in allowed):
            continue
        bad.append(str(n))
    return (not bad, bad)
