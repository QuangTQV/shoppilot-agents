"""Structured JSON logging (S8: no message bodies, tokens or personal data in logs).

Only whitelisted context fields are emitted. Free-form ``extra`` keys are dropped, and the
message itself passes through a redactor that masks token-like strings, emails and phone numbers.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
shop_id_var: ContextVar[str | None] = ContextVar("shop_id", default=None)

ALLOWED_FIELDS = (
    "request_id",
    "shop_id",
    "connection_id",
    "platform",
    "event_id",
    "latency_ms",
    "status_code",
    "route",
    "method",
    "task",
    "result",
    "attempt",
    "kind",
)

_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[EMAIL]"),
    (re.compile(r"(?:\+?84|0)(?:[\s.-]?\d){8,10}"), "[PHONE]"),
    (re.compile(r"(?i)(bearer|token|secret|password|key)([=:\s]+)\S+"), r"\1\2[REDACTED]"),
    (re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"), "[REDACTED]"),
)


def redact(text: str) -> str:
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    return text


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": redact(record.getMessage()),
        }
        rid = request_id_var.get()
        if rid:
            payload["request_id"] = rid
        sid = shop_id_var.get()
        if sid:
            payload["shop_id"] = sid
        for field in ALLOWED_FIELDS:
            value = record.__dict__.get(field)
            if value is not None:
                payload[field] = value if isinstance(value, int | float) else redact(str(value))
        if record.exc_info and record.exc_info[0] is not None:
            payload["exc_type"] = record.exc_info[0].__name__
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    for noisy in ("uvicorn.access",):
        logging.getLogger(noisy).handlers[:] = []
        logging.getLogger(noisy).propagate = False


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
