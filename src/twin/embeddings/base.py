from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class Embedder(ABC):
    """Embedding plugin. ``dims`` must match the pgvector column (HNSW supports <= 2000)."""

    dims: int = 1536

    def __init__(self, options: dict[str, Any]):
        self.options = options
        self.dims = int(options.get("dims", self.dims))

    @abstractmethod
    async def embed(self, texts: list[str]) -> list[list[float]]: ...
