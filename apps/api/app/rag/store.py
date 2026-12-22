"""Policy document ingestion and hybrid retrieval (pgvector + tsvector, merged by RRF k=60)."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFound
from app.db.models import KbChunk, KbDocument
from app.llm.gateway import get_embedder
from app.rag.chunking import chunk_document

RRF_K = 60


@dataclass
class RetrievedChunk:
    id: str
    document_id: str
    title: str
    topic: str
    content: str
    score: float


@dataclass
class IngestResult:
    document_id: uuid.UUID
    status: str
    chunks: int
    conflicts_with: list[uuid.UUID]


async def ingest_document(db: AsyncSession, *, shop_id: uuid.UUID, title: str, topic: str, body: str) -> IngestResult:
    """Same title -> new version (old archived). Different active document on the same topic -> conflict_review."""
    prev_versions = (
        (await db.execute(select(KbDocument).where(KbDocument.shop_id == shop_id, KbDocument.title == title)))
        .scalars()
        .all()
    )
    version = max((d.version for d in prev_versions), default=0) + 1
    for d in prev_versions:
        d.status = "archived"
    others = (
        (
            await db.execute(
                select(KbDocument.id).where(
                    KbDocument.shop_id == shop_id,
                    KbDocument.topic == topic,
                    KbDocument.title != title,
                    KbDocument.status == "active",
                )
            )
        )
        .scalars()
        .all()
    )
    status = "conflict_review" if others else "active"
    doc = KbDocument(shop_id=shop_id, title=title, topic=topic, version=version, status=status)
    db.add(doc)
    await db.flush()
    chunks = chunk_document(body, title=title, topic=topic)
    vectors = await get_embedder().embed([f"{c.meta['prefix']}\n{c.content}" for c in chunks])
    for c, vec in zip(chunks, vectors, strict=True):
        row = KbChunk(document_id=doc.id, shop_id=shop_id, content=c.content, embedding=vec, meta=c.meta)
        db.add(row)
        await db.flush()
        await db.execute(
            text("UPDATE kb_chunks SET tsv = to_tsvector('simple', :t) WHERE id = :id"),
            {"t": f"{c.meta['prefix']} {c.content}", "id": row.id},
        )
    return IngestResult(doc.id, status, len(chunks), list(others))


async def resolve_conflict(db: AsyncSession, *, shop_id: uuid.UUID, keep_document_id: uuid.UUID) -> None:
    """Operator decision: keep one document active for its topic; archive the others."""
    doc = (
        await db.execute(select(KbDocument).where(KbDocument.id == keep_document_id, KbDocument.shop_id == shop_id))
    ).scalar_one_or_none()
    if doc is None:
        raise NotFound("document not found")
    await db.execute(
        text(
            "UPDATE kb_documents SET status='archived' WHERE shop_id=:s AND topic=:t AND id<>:id "
            "AND status IN ('active','conflict_review')"
        ),
        {"s": shop_id, "t": doc.topic, "id": doc.id},
    )
    doc.status = "active"


def _or_query(q: str) -> str:
    toks = [t for t in re.findall(r"[\wÀ-ỹ]+", q.lower()) if len(t) > 1][:24]
    return " | ".join(dict.fromkeys(toks))


def rrf_merge(*ranked_lists: list[str], k: int = RRF_K) -> list[tuple[str, float]]:
    scores: dict[str, float] = {}
    for lst in ranked_lists:
        for rank, cid in enumerate(lst, start=1):
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))


async def retrieve(
    db: AsyncSession, *, shop_id: uuid.UUID, query: str, k: int = 4, candidates: int = 20, topic: str | None = None
) -> list[RetrievedChunk]:
    """Filters (shop_id, document status=active, optional topic) are applied inside the SQL query."""
    [qvec] = await get_embedder().embed([query])
    filters = "c.shop_id = :s AND d.status = 'active'" + (" AND d.topic = :topic" if topic else "")
    params: dict[str, object] = {"s": shop_id, "n": candidates, "topic": topic}
    vec_ids = [
        str(r[0])
        for r in (
            await db.execute(
                text(
                    f"SELECT c.id FROM kb_chunks c JOIN kb_documents d ON d.id = c.document_id WHERE {filters} "  # noqa: S608
                    "ORDER BY c.embedding <=> CAST(:q AS vector) LIMIT :n"
                ),
                {**params, "q": str(qvec)},
            )
        ).all()
    ]
    tsq = _or_query(query)
    kw_ids: list[str] = []
    if tsq:
        kw_ids = [
            str(r[0])
            for r in (
                await db.execute(
                    text(
                        f"SELECT c.id FROM kb_chunks c JOIN kb_documents d ON d.id = c.document_id WHERE {filters} "  # noqa: S608
                        "AND c.tsv @@ to_tsquery('simple', :tq) "
                        "ORDER BY ts_rank(c.tsv, to_tsquery('simple', :tq)) DESC LIMIT :n"
                    ),
                    {**params, "tq": tsq},
                )
            ).all()
        ]
    merged = rrf_merge(vec_ids, kw_ids)[:k]
    if not merged:
        return []
    ids = [uuid.UUID(cid) for cid, _ in merged]
    rows = (
        await db.execute(
            select(KbChunk.id, KbChunk.document_id, KbChunk.content, KbDocument.title, KbDocument.topic)
            .join(KbDocument, KbDocument.id == KbChunk.document_id)
            .where(KbChunk.id.in_(ids), KbChunk.shop_id == shop_id)
        )
    ).all()
    by_id = {str(r.id): r for r in rows}
    return [
        RetrievedChunk(cid, str(by_id[cid].document_id), by_id[cid].title, by_id[cid].topic, by_id[cid].content, score)
        for cid, score in merged
        if cid in by_id
    ]


def validate_citations(cited: list[str], retrieved: list[RetrievedChunk]) -> list[str]:
    allowed = {c.id for c in retrieved}
    return [c for c in cited if c in allowed]
