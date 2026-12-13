"""Amazon Bedrock Titan Text Embeddings v2 (dims 256/512/1024). Uses the ambient AWS credentials."""

from __future__ import annotations

import asyncio
import json

from devtwin.embeddings.base import Embedder


class BedrockEmbedder(Embedder):
    dims = 1024

    def __init__(self, options):
        super().__init__(options)
        import boto3  # optional dependency

        self.client = boto3.client("bedrock-runtime", region_name=options.get("region", "us-east-1"))
        self.model = options.get("model", "amazon.titan-embed-text-v2:0")

    def _one(self, text: str) -> list[float]:
        body = json.dumps({"inputText": text[:8000], "dimensions": self.dims, "normalize": True})
        res = self.client.invoke_model(modelId=self.model, body=body)
        return json.loads(res["body"].read())["embedding"]

    async def embed(self, texts):
        return await asyncio.gather(*(asyncio.to_thread(self._one, t) for t in texts))
