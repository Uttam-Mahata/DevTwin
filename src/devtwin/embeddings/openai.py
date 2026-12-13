"""OpenAI embeddings (text-embedding-3-small = 1536d, matching the design doc). Needs OPENAI_API_KEY."""

from __future__ import annotations

from devtwin.embeddings.base import Embedder


class OpenAIEmbedder(Embedder):
    def __init__(self, options):
        super().__init__(options)
        from openai import AsyncOpenAI  # optional dependency

        self.client = AsyncOpenAI()
        self.model = options.get("model", "text-embedding-3-small")

    async def embed(self, texts):
        res = await self.client.embeddings.create(model=self.model, input=texts, dimensions=self.dims)
        return [d.embedding for d in res.data]
