"""Local sentence-transformers embeddings (optional extra: `uv sync --extra embeddings`)."""

from __future__ import annotations

import asyncio
from typing import Any


class SentenceTransformerEmbedding:
    name = "sentence_transformers"
    is_local = True

    def __init__(self, model_name: str = "BAAI/bge-m3") -> None:
        from sentence_transformers import SentenceTransformer  # vendor import allowed only in providers/

        self._model: Any = SentenceTransformer(model_name)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = await asyncio.to_thread(self._model.encode, texts, normalize_embeddings=True)
        return [list(map(float, v)) for v in vectors]
