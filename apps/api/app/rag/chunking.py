"""Structure-aware chunking: split on headings, pack paragraphs into ~300–500 token chunks with small overlap."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

TARGET_TOKENS = 400
MAX_TOKENS = 500
OVERLAP_SENTENCES = 1


def approx_tokens(text: str) -> int:
    return int(len(text.split()) * 1.3) + 1


@dataclass
class Chunk:
    content: str
    heading: str
    index: int
    meta: dict[str, str] = field(default_factory=dict)


def _sections(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    heading: str = ""
    buf: list[str] = []
    for line in text.splitlines():
        m = re.match(r"^\s{0,3}#{1,6}\s+(.*)$", line)
        if m:
            if "".join(buf).strip():
                out.append((heading, "\n".join(buf).strip()))
            heading, buf = m.group(1).strip(), []
        else:
            buf.append(line)
    if "".join(buf).strip():
        out.append((heading, "\n".join(buf).strip()))
    return out


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]


def chunk_document(text: str, *, title: str, topic: str) -> list[Chunk]:
    chunks: list[Chunk] = []
    for heading, body in _sections(text):
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
        current: list[str] = []
        for para in paragraphs:
            candidate = "\n\n".join([*current, para])
            if current and approx_tokens(candidate) > MAX_TOKENS:
                chunks.append(Chunk("\n\n".join(current), heading, len(chunks)))
                tail = _sentences(current[-1])[-OVERLAP_SENTENCES:]
                current = [*tail, para]
            else:
                current.append(para)
            if approx_tokens("\n\n".join(current)) >= TARGET_TOKENS:
                chunks.append(Chunk("\n\n".join(current), heading, len(chunks)))
                current = _sentences(current[-1])[-OVERLAP_SENTENCES:]
        if current and (not chunks or "\n\n".join(current) not in chunks[-1].content):
            chunks.append(Chunk("\n\n".join(current), heading, len(chunks)))
    for c in chunks:
        prefix = f"{title} — {c.heading}" if c.heading else title
        c.meta = {"title": title, "topic": topic, "heading": c.heading, "prefix": prefix}
    return chunks
